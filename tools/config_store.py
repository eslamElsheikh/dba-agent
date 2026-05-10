import os
import sqlite3
from datetime import datetime
from tools.config_crypto import encrypt_secret, decrypt_secret
from tools.backup_manager import backup_config_store

DB_PATH = os.getenv("DB_CONFIG_STORE_FILE", "data/config_store.db")


def _conn():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    c = sqlite3.connect(DB_PATH)
    c.row_factory = sqlite3.Row
    return c


def init_store():
    c = _conn()
    cur = c.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS app_db_config_versions (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          environment TEXT NOT NULL,
          connection_type TEXT NOT NULL,
          host TEXT NOT NULL,
          port INTEGER NOT NULL,
          database_name TEXT NOT NULL,
          username TEXT NOT NULL,
          password_encrypted TEXT NOT NULL,
          driver TEXT,
          is_active INTEGER NOT NULL DEFAULT 0,
          version_no INTEGER NOT NULL,
          created_at TEXT NOT NULL,
          created_by TEXT,
          change_reason TEXT
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS app_db_config_audit (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          environment TEXT,
          action TEXT,
          config_version_id INTEGER,
          status TEXT,
          message TEXT,
          created_at TEXT NOT NULL,
          created_by TEXT
        )
        """
    )
    c.commit()
    c.close()


def _audit(environment, action, version_id, status, message, created_by="admin"):
    c = _conn()
    c.execute(
        "INSERT INTO app_db_config_audit(environment, action, config_version_id, status, message, created_at, created_by) VALUES(?,?,?,?,?,?,?)",
        (environment, action, version_id, status, message, datetime.utcnow().isoformat(), created_by),
    )
    c.commit()
    c.close()


def get_active_config(environment: str):
    init_store()
    c = _conn()
    row = c.execute(
        "SELECT * FROM app_db_config_versions WHERE environment=? AND is_active=1 ORDER BY version_no DESC LIMIT 1",
        (environment,),
    ).fetchone()
    c.close()
    if not row:
        return None
    d = dict(row)
    d["password"] = decrypt_secret(d.get("password_encrypted", ""))
    return d


def get_history(environment: str, limit: int = 20):
    init_store()
    c = _conn()
    rows = c.execute(
        "SELECT id, environment, connection_type, host, port, database_name, username, driver, is_active, version_no, created_at, created_by, change_reason FROM app_db_config_versions WHERE environment=? ORDER BY version_no DESC LIMIT ?",
        (environment, limit),
    ).fetchall()
    c.close()
    return [dict(r) for r in rows]


def save_new_version(payload: dict):
    init_store()
    env = payload["environment"]
    # ── Backup before write ──────────────────────────────────────────────────
    backup_config_store(reason=f"save_version_{payload.get('environment', 'unknown')}")

    c = _conn()
    cur = c.cursor()
    row = cur.execute("SELECT COALESCE(MAX(version_no),0) AS v FROM app_db_config_versions WHERE environment=?", (env,)).fetchone()
    version_no = int(row["v"]) + 1

    pwd = payload.get("password", "")
    if pwd is None or pwd == "":
        active = get_active_config(env)
        if active:
            pwd = active.get("password", "")

    pwd_enc = encrypt_secret(pwd)

    cur.execute(
        """
        INSERT INTO app_db_config_versions(environment, connection_type, host, port, database_name, username, password_encrypted, driver, is_active, version_no, created_at, created_by, change_reason)
        VALUES(?,?,?,?,?,?,?,?,0,?,?,?,?)
        """,
        (
            env,
            payload["connection_type"],
            payload["host"],
            payload["port"],
            payload["database_name"],
            payload["username"],
            pwd_enc,
            payload.get("driver", ""),
            version_no,
            datetime.utcnow().isoformat(),
            payload.get("updated_by", "admin"),
            payload.get("change_reason", ""),
        ),
    )
    version_id = cur.lastrowid
    c.commit()
    c.close()
    _audit(env, "save", version_id, "success", f"saved version {version_no}", payload.get("updated_by", "admin"))
    return {"id": version_id, "version_no": version_no}


def activate_version(environment: str, version_no: int, updated_by: str = "admin"):
    init_store()
    backup_config_store(reason=f"activate_version_{environment}_v{version_no}")
    c = _conn()
    cur = c.cursor()
    row = cur.execute("SELECT id FROM app_db_config_versions WHERE environment=? AND version_no=?", (environment, version_no)).fetchone()
    if not row:
        c.close()
        raise ValueError("target version not found")
    version_id = row["id"]
    cur.execute("UPDATE app_db_config_versions SET is_active=0 WHERE environment=?", (environment,))
    cur.execute("UPDATE app_db_config_versions SET is_active=1 WHERE environment=? AND version_no=?", (environment, version_no))
    c.commit()
    c.close()
    _audit(environment, "activate", version_id, "success", f"activated version {version_no}", updated_by)
    return version_id


def rollback(environment: str, target_version: int, updated_by: str = "admin", reason: str = ""):
    vid = activate_version(environment, target_version, updated_by)
    _audit(environment, "rollback", vid, "success", reason or f"rollback to {target_version}", updated_by)
    return {"version_no": target_version, "id": vid}


def log_test(environment: str, status: str, message: str, created_by: str = "admin"):
    _audit(environment, "test", None, status, message, created_by)


def get_all_environments() -> list:
    """Return all environment keys that have at least one saved config,
    plus any env keys found in .env (DB*_SERVER)."""
    init_store()
    c = _conn()
    rows = c.execute(
        "SELECT DISTINCT environment FROM app_db_config_versions ORDER BY environment"
    ).fetchall()
    c.close()

    found = set(r["environment"] for r in rows)

    # Also check .env for any DB*_SERVER entries (db1, db2, db3, ...)
    import os, re
    env_file = os.path.join(os.path.dirname(os.path.dirname(__file__)), ".env")
    if os.path.exists(env_file):
        with open(env_file) as f:
            for line in f:
                m = re.match(r"^(DB\d+)_SERVER\s*=", line.strip())
                if m:
                    found.add(m.group(1).lower())  # "DB1" -> "db1"

    return sorted(found)
