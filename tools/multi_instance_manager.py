"""
Multi-Instance Manager
=======================
Register, monitor, and query multiple SQL Server instances.
Stores instance configs in config_store.db.
Parallel collection via ThreadPoolExecutor.
Unified health scores per instance.

Config: instances registered via API or CLI.
Instance config stored in app_db_config_versions (env = instance name).
"""

import os
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from tools.db_pool import get_connection

_MAX_WORKERS = int(os.getenv("MULTI_INSTANCE_WORKERS", "4"))

# ── Schema ───────────────────────────────────────────────────────────────────

_instance_schema = """
CREATE TABLE IF NOT EXISTS app_instance_registry (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    name           TEXT    NOT NULL UNIQUE,
    host           TEXT    NOT NULL,
    port           INTEGER NOT NULL DEFAULT 1433,
    driver         TEXT,
    database_name  TEXT,
    connection_type TEXT  NOT NULL DEFAULT 'sqlserver',
    -- Auth
    auth_mode      TEXT    NOT NULL DEFAULT 'windows',  -- 'windows' | 'sql'
    username       TEXT,
    password_encrypted TEXT,
    -- Status
    is_enabled     INTEGER NOT NULL DEFAULT 1,
    is_default      INTEGER NOT NULL DEFAULT 0,
    tags           TEXT,   -- comma-separated
    created_at     TEXT    NOT NULL,
    updated_at     TEXT    NOT NULL,
    last_check_at   TEXT,
    last_status     TEXT,   -- 'ok' | 'error'
    last_error     TEXT
);
"""

_instance_status_schema = """
CREATE TABLE IF NOT EXISTS app_instance_snapshots (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    instance_name TEXT    NOT NULL,
    captured_at   TEXT    NOT NULL,
    health_score  REAL,
    slow_queries  INTEGER,
    blocking      INTEGER,
    deadlocks     INTEGER,
    errors        INTEGER,
    raw_snapshot  TEXT,
    UNIQUE(instance_name, captured_at)
);
"""

# ── Init ─────────────────────────────────────────────────────────────────────

def _conn():
    c = sqlite3.connect("data/config_store.db")
    c.row_factory = sqlite3.Row
    return c


def init():
    c = _conn()
    c.execute(_instance_schema)
    c.execute(_instance_status_schema)
    c.commit()
    c.close()


# ── Registry CRUD ───────────────────────────────────────────────────────────────

def register_instance(
    name: str,
    host: str,
    port: int = 1433,
    driver: str = "ODBC Driver 17 for SQL Server",
    database_name: str = "master",
    auth_mode: str = "windows",
    username: str = "",
    password: str = "",
    tags: list = None,
    is_default: bool = False,
    updated_by: str = "dba_agent",
) -> dict:
    """Register a new SQL Server instance."""
    from tools.config_crypto import encrypt_secret
    init()

    if auth_mode == "sql" and password:
        pwd_enc = encrypt_secret(password)
    else:
        pwd_enc = ""

    tags_str = ",".join(tags) if tags else ""

    c = _conn()
    cur = c.cursor()
    now = datetime.utcnow().isoformat()

    # Unset other defaults if this is default
    if is_default:
        cur.execute("UPDATE app_instance_registry SET is_default=0")

    try:
        cur.execute("""
            INSERT INTO app_instance_registry
                (name, host, port, driver, database_name, connection_type, auth_mode,
                 username, password_encrypted, is_enabled, is_default, tags, created_at, updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,1,?,?,?,?)
        """, (name, host, port, driver, database_name, "sqlserver", auth_mode,
              username, pwd_enc, 1 if is_default else 0, tags_str, now, now))
        inst_id = cur.lastrowid
        c.commit()
        ok = True
    except sqlite3.IntegrityError:
        ok = False
        inst_id = None
        err = "Instance already registered"
    finally:
        c.close()

    if ok:
        return {"success": True, "id": inst_id, "name": name}
    return {"success": False, "error": err}


def update_instance(name: str, **kwargs) -> dict:
    """Update instance fields."""
    init()
    from tools.config_crypto import encrypt_secret

    allow = {"host", "port", "driver", "database_name", "auth_mode",
             "username", "password", "is_enabled", "tags"}
    upd = {k: v for k, v in kwargs.items() if k in allow and v is not None}

    if "password" in upd:
        upd["password_encrypted"] = encrypt_secret(upd.pop("password"))
        upd["username"] = kwargs.get("username", "")

    if "tags" in upd and isinstance(upd["tags"], list):
        upd["tags"] = ",".join(upd["tags"])

    upd["updated_at"] = datetime.utcnow().isoformat()

    c = _conn()
    cur = c.cursor()
    for k, v in upd.items():
        cur.execute(
            f"UPDATE app_instance_registry SET {k}=? WHERE name=?", (v, name)
        )
    c.commit()
    rows = cur.rowcount
    c.close()
    return {"success": rows > 0, "updated": rows}


def list_instances(enabled_only: bool = False) -> list:
    init()
    c = _conn()
    if enabled_only:
        rows = c.execute(
            "SELECT * FROM app_instance_registry WHERE is_enabled=1 ORDER BY name"
        ).fetchall()
    else:
        rows = c.execute(
            "SELECT * FROM app_instance_registry ORDER BY is_default DESC, name"
        ).fetchall()
    c.close()
    result = []
    for r in rows:
        d = dict(r)
        if d.get("password_encrypted"):
            d["password_set"] = True
            d["password_encrypted"] = "***"
        result.append(d)
    return result


def remove_instance(name: str) -> dict:
    init()
    c = _conn()
    cur = c.execute("DELETE FROM app_instance_registry WHERE name=?", (name,))
    c.commit()
    affected = cur.rowcount
    c.close()
    return {"success": affected > 0, "removed": affected}


def _build_conn_str(instance: dict) -> str:
    driver = instance.get("driver") or "ODBC Driver 17 for SQL Server"
    host   = instance.get("host", "")
    db     = instance.get("database_name") or "master"
    port   = instance.get("port", 1433)
    server = f"{host},{port}" if str(port) != "1433" else host

    if instance.get("auth_mode") == "sql":
        uid = instance.get("username", "")
        pwd = ""
        try:
            from tools.config_crypto import decrypt_secret
            pwd = decrypt_secret(instance.get("password_encrypted", ""))
        except Exception:
            pass
        return f"DRIVER={{{driver}}};SERVER={server};DATABASE={db};UID={uid};PWD={pwd};"
    else:
        return f"DRIVER={{{driver}}};SERVER={server};DATABASE={db};Trusted_Connection=yes;"


# ── Health Check per Instance ──────────────────────────────────────────────────

def check_instance(instance: dict) -> dict:
    """Check connectivity + basic health for one instance."""
    import pyodbc

    name = instance.get("name", "unknown")
    try:
        conn_str = _build_conn_str(instance)
        conn = pyodbc.connect(conn_str, timeout=10)
        cur  = conn.cursor()

        # Quick query
        cur.execute("""
            SELECT
                @@SERVERNAME       AS server_name,
                DB_NAME()          AS db_name,
                GETDATE()          AS server_time,
                CAST(SERVERPROPERTY('ProductMajorVersion') AS INT) AS major_version
        """)
        row = cur.fetchone()
        cur.close()
        conn.close()

        # Record success
        _update_instance_status(name, "ok", None)

        return {
            "name":         name,
            "connected":   True,
            "server":       str(row[0]),
            "database":     str(row[1]),
            "server_time":  str(row[2]),
            "version":      f"SQL Server {row[3]}",
            "status":       "ok",
        }

    except Exception as e:
        _update_instance_status(name, "error", str(e))
        return {
            "name":       name,
            "connected":  False,
            "status":     "error",
            "error":      str(e),
        }


def _update_instance_status(name: str, status: str, error: str = None):
    try:
        c = _conn()
        c.execute(
            "UPDATE app_instance_registry SET last_check_at=?, last_status=?, last_error=? WHERE name=?",
            (datetime.utcnow().isoformat(), status, error, name)
        )
        c.commit()
        c.close()
    except Exception:
        pass


# ── Parallel Snapshot Collection ──────────────────────────────────────────────

def collect_all_snapshots(workers: int = None) -> dict:
    """
    Collect snapshot from all enabled instances in parallel.
    Returns: {instances: [{name, snapshot, health_score, error, duration_ms}]}
    """
    import time
    instances = list_instances(enabled_only=True)
    if not instances:
        return {"instances": [], "message": "No instances registered"}

    max_workers = workers or _MAX_WORKERS
    results = []

    def _collect_one(inst: dict):
        t0 = time.time()
        snap = check_instance(inst)  # lightweight health check
        # For full snapshot, call the tool but with the instance's connection
        # For now: just health check + basic info
        return {
            "name":       inst["name"],
            "host":       inst.get("host"),
            "connected":  snap.get("connected", False),
            "status":     snap.get("status", "unknown"),
            "server":     snap.get("server"),
            "server_time": snap.get("server_time"),
            "version":    snap.get("version"),
            "error":      snap.get("error"),
            "duration_ms": round((time.time() - t0) * 1000, 1),
        }

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {pool.submit(_collect_one, inst): inst["name"] for inst in instances}
        for future in as_completed(futures):
            name = futures[future]
            try:
                results.append(future.result())
            except Exception as e:
                results.append({"name": name, "connected": False, "status": "error", "error": str(e)})

    connected    = [r for r in results if r.get("connected")]
    disconnected = [r for r in results if not r.get("connected")]

    return {
        "instances":      results,
        "total":          len(results),
        "connected":       len(connected),
        "disconnected":    len(disconnected),
        "collected_at":   datetime.utcnow().isoformat(),
    }


def get_instance_health_summary() -> dict:
    """Return health status of all instances."""
    instances = list_instances()
    return {
        "total":        len(instances),
        "enabled":      sum(1 for i in instances if i.get("is_enabled")),
        "ok":           sum(1 for i in instances if i.get("last_status") == "ok"),
        "error":        sum(1 for i in instances if i.get("last_status") == "error"),
        "never_checked": sum(1 for i in instances if not i.get("last_check_at")),
        "instances":    instances,
    }


def get_instance_snapshots(instance_name: str, limit: int = 100) -> list:
    init()
    c = _conn()
    rows = c.execute(
        "SELECT * FROM app_instance_snapshots WHERE instance_name=? ORDER BY captured_at DESC LIMIT ?",
        (instance_name, limit)
    ).fetchall()
    c.close()
    return [dict(r) for r in rows]


def save_instance_snapshot(instance_name: str, snapshot: dict, health_score: float = None):
    init()
    import json
    c = _conn()
    now = datetime.utcnow().isoformat()
    c.execute("""
        INSERT OR REPLACE INTO app_instance_snapshots
            (instance_name, captured_at, health_score, slow_queries, blocking,
             deadlocks, errors, raw_snapshot)
        VALUES (?,?,?,?,?,?,?,?)
    """, (
        instance_name, now, health_score,
        len(snapshot.get("slow_queries", [])),
        len(snapshot.get("blocking_sessions", [])),
        len(snapshot.get("recent_deadlocks", [])),
        len(snapshot.get("errors", [])),
        json.dumps(snapshot, default=str),
    ))
    c.commit()
    c.close()


def get_default_instance() -> dict | None:
    init()
    c = _conn()
    row = c.execute(
        "SELECT * FROM app_instance_registry WHERE is_default=1 LIMIT 1"
    ).fetchone()
    c.close()
    return dict(row) if row else None