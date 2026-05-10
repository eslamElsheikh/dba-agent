"""
Schema Versioning + Drift Detection
=====================================
Tracks schema changes, detects drift vs baseline, generates migration scripts.
Uses SQLite for schema version history, compares current schema against stored baselines.

Tables:
  app_schema_baselines  — stored schema snapshots
  app_schema_versions   — version history with change metadata
  app_schema_migrations — applied migration record
"""

import json
import os
import sqlite3
from datetime import datetime
from tools.db_pool import get_connection

_DB = "data/schema_versions.db"

def _conn():
    os.makedirs("data", exist_ok=True)
    c = sqlite3.connect(_DB)
    c.row_factory = sqlite3.Row
    return c

def init():
    c = _conn()
    c.execute("""
        CREATE TABLE IF NOT EXISTS app_schema_baselines (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            version    TEXT NOT NULL,
            db_name    TEXT NOT NULL,
            captured_at TEXT NOT NULL,
            schema_json TEXT NOT NULL,
            description TEXT,
            created_by  TEXT
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS app_schema_versions (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            version     TEXT NOT NULL,
            db_name     TEXT NOT NULL,
            change_type TEXT NOT NULL,
            object_name TEXT NOT NULL,
            object_type TEXT NOT NULL,
            change_detail TEXT,
            change_sql   TEXT,
            applied_at   TEXT NOT NULL,
            applied_by   TEXT,
            rollback_sql  TEXT
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS app_schema_migrations (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            version     TEXT NOT NULL UNIQUE,
            description TEXT,
            applied_at  TEXT NOT NULL,
            applied_by  TEXT,
            direction   TEXT NOT NULL DEFAULT 'up'
        )
    """)
    c.commit()
    c.close()


# ── Schema Capture ────────────────────────────────────────────────────────────

def capture_current_schema(db_name: str = None) -> dict:
    """Capture full current schema as JSON."""
    capture_db = db_name or "ecommerce_db"

    tables_sql = """
    SELECT TABLE_SCHEMA, TABLE_NAME, TABLE_TYPE
    FROM INFORMATION_SCHEMA.TABLES
    WHERE TABLE_TYPE IN ('BASE TABLE', 'VIEW')
    ORDER BY TABLE_SCHEMA, TABLE_NAME
    """
    cols_sql = """
    SELECT c.TABLE_SCHEMA, c.TABLE_NAME, c.COLUMN_NAME, c.DATA_TYPE,
           c.CHARACTER_MAXIMUM_LENGTH, c.IS_NULLABLE, c.COLUMN_DEFAULT,
           c.ORDINAL_POSITION,
           CASE WHEN pk.COLUMN_NAME IS NOT NULL THEN 1 ELSE 0 END AS is_pk
    FROM INFORMATION_SCHEMA.COLUMNS c
    LEFT JOIN (
        SELECT ku.TABLE_SCHEMA, ku.TABLE_NAME, ku.COLUMN_NAME
        FROM INFORMATION_SCHEMA.KEY_COLUMN_USAGE ku
        JOIN INFORMATION_SCHEMA.TABLE_CONSTRAINTS tc
          ON ku.CONSTRAINT_NAME = tc.CONSTRAINT_NAME
        WHERE tc.CONSTRAINT_TYPE = 'PRIMARY KEY'
    ) pk ON c.TABLE_SCHEMA = pk.TABLE_SCHEMA
        AND c.TABLE_NAME = pk.TABLE_NAME
        AND c.COLUMN_NAME = pk.COLUMN_NAME
    ORDER BY c.TABLE_SCHEMA, c.TABLE_NAME, c.ORDINAL_POSITION
    """
    idx_sql = """
    SELECT OBJECT_SCHEMA_NAME(i.object_id) AS schema_name,
           OBJECT_NAME(i.object_id) AS table_name,
           i.name AS index_name,
           i.type_desc,
           i.is_primary_key,
           i.is_unique,
           STRING_AGG(c.name, ', ') WITHIN GROUP (ORDER BY ic.key_ordinal) AS key_columns
    FROM sys.indexes i
    JOIN sys.index_columns ic ON i.object_id = ic.object_id AND i.index_id = ic.index_id
    JOIN sys.columns c ON ic.object_id = c.object_id AND ic.column_id = c.column_id
    WHERE i.type > 0 AND OBJECTPROPERTY(i.object_id, 'IsUserTable') = 1
      AND ic.is_included_column = 0
    GROUP BY i.object_id, i.name, i.type_desc, i.is_primary_key, i.is_unique
    ORDER BY schema_name, table_name, index_name
    """
    fk_sql = """
    SELECT
        fk.name                              AS fk_name,
        OBJECT_SCHEMA_NAME(fk.parent_object_id) AS parent_schema,
        OBJECT_NAME(fk.parent_object_id)     AS parent_table,
        COL_NAME(fkc.parent_object_id, fkc.parent_column_id) AS parent_col,
        OBJECT_SCHEMA_NAME(fk.referenced_object_id) AS ref_schema,
        OBJECT_NAME(fk.referenced_object_id)   AS ref_table,
        COL_NAME(fkc.referenced_object_id, fkc.referenced_column_id) AS ref_col,
        fk.delete_referential_action_desc,
        fk.update_referential_action_desc
    FROM sys.foreign_keys fk
    JOIN sys.foreign_key_columns fkc ON fk.object_id = fkc.constraint_object_id
    ORDER BY parent_schema, parent_table, fk.name
    """

    result = {}
    try:
        with get_connection() as conn:
            cur = conn.cursor()

            cur.execute(f"USE {capture_db}" if db_name else "SELECT 1")
            cur.execute(tables_sql)
            tables = [dict(zip([d[0] for d in cur.description], r)) for r in cur.fetchall()]

            cur.execute(cols_sql)
            columns = [dict(zip([d[0] for d in cur.description], r)) for r in cur.fetchall()]

            cur.execute(idx_sql)
            indexes = [dict(zip([d[0] for d in cur.description], r)) for r in cur.fetchall()]

            cur.execute(fk_sql)
            fkeys = [dict(zip([d[0] for d in cur.description], r)) for r in cur.fetchall()]

            cur.close()
    except Exception as e:
        return {"error": str(e)}

    # Group columns by table
    by_table = {}
    for c in columns:
        key = (c["TABLE_SCHEMA"], c["TABLE_NAME"])
        by_table.setdefault(key, []).append(c)

    result = {
        "db_name":   capture_db,
        "captured":   datetime.utcnow().isoformat(),
        "tables":     tables,
        "columns":    by_table,
        "indexes":    indexes,
        "foreign_keys": fkeys,
    }
    return result


def save_baseline(schema: dict, version: str, description: str = "", created_by: str = "dba_agent") -> int:
    """Save a schema snapshot as baseline."""
    init()
    c = _conn()
    cur = c.cursor()
    cur.execute("""
        INSERT INTO app_schema_baselines
            (version, db_name, captured_at, schema_json, description, created_by)
        VALUES (?,?,?,?,?,?)
    """, (version, schema.get("db_name","?"), datetime.utcnow().isoformat(),
          json.dumps(schema, default=str), description, created_by))
    bid = cur.lastrowid
    c.commit()
    c.close()
    return bid


def load_baseline(version: str = None, db_name: str = None) -> dict | None:
    """Load a stored baseline."""
    init()
    c = _conn()
    if version:
        row = c.execute(
            "SELECT * FROM app_schema_baselines WHERE version=? AND (db_name=? OR ? IS NULL) LIMIT 1",
            (version, db_name, db_name)
        ).fetchone()
    else:
        row = c.execute(
            "SELECT * FROM app_schema_baselines WHERE (db_name=? OR ? IS NULL) ORDER BY id DESC LIMIT 1",
            (db_name, db_name)
        ).fetchone()
    c.close()
    if not row:
        return None
    d = dict(row)
    d["schema_json"] = json.loads(d["schema_json"])
    return d


def list_baselines() -> list:
    init()
    c = _conn()
    rows = c.execute(
        "SELECT id, version, db_name, captured_at, description, created_by FROM app_schema_baselines ORDER BY id DESC"
    ).fetchall()
    cols = [d[0] for d in c.execute("PRAGMA table_info(app_schema_baselines)").fetchall()]
    c.close()
    return [dict(zip(cols, r)) for r in rows]


# ── Drift Detection ────────────────────────────────────────────────────────────

def detect_drift(current: dict, baseline: dict) -> dict:
    """
    Compare current schema against baseline.
    Returns: added, removed, changed objects with detail.
    """
    cur_s  = {t["TABLE_SCHEMA"]: set() for t in current["tables"]}
    base_s = {t["TABLE_SCHEMA"]: set() for t in baseline["tables"]}

    for t in current["tables"]:
        cur_s[t["TABLE_SCHEMA"]].add(t["TABLE_NAME"])
    for t in baseline["tables"]:
        base_s[t["TABLE_SCHEMA"]].add(t["TABLE_NAME"])

    drift = {
        "tables_added":   [],
        "tables_removed": [],
        "tables_changed": [],
        "columns_added": [],
        "columns_removed":[],
        "indexes_added": [],
        "indexes_removed":[],
        "fkeys_added":   [],
        "fkeys_removed": [],
    }

    # Table-level
    for schema, tables in cur_s.items():
        btables = base_s.get(schema, set())
        for t in tables - btables:
            drift["tables_added"].append({"schema": schema, "table": t})
        for t in btables - tables:
            drift["tables_removed"].append({"schema": schema, "table": t})

    # Column-level
    cur_cols = current.get("columns", {})
    base_cols = baseline.get("columns", {})
    for (s, t), cols in cur_cols.items():
        bcols = {c["COLUMN_NAME"]: c for c in base_cols.get((s, t), [])}
        ccols = {c["COLUMN_NAME"]: c for c in cols}
        for col, info in ccols.items():
            if col not in bcols:
                drift["columns_added"].append({"schema": s, "table": t, "column": col, "type": info.get("DATA_TYPE")})
        for col, info in bcols.items():
            if col not in ccols:
                drift["columns_removed"].append({"schema": s, "table": t, "column": col, "type": info.get("DATA_TYPE")})
        for col in ccols:
            if col in bcols:
                bi = bcols[col]
                ci = ccols[col]
                changes = {}
                for field in ("DATA_TYPE", "CHARACTER_MAXIMUM_LENGTH", "IS_NULLABLE"):
                    if bi.get(field) != ci.get(field):
                        changes[field] = {"from": bi.get(field), "to": ci.get(field)}
                if changes:
                    drift["tables_changed"].append({
                        "schema": s, "table": t, "column": col,
                        "type": "column_modify", "changes": changes
                    })

    # Indexes
    cur_idx  = {(i["schema_name"], i["table_name"], i["index_name"]) for i in current.get("indexes", [])}
    base_idx = {(i["schema_name"], i["table_name"], i["index_name"]) for i in baseline.get("indexes", [])}
    for s, t, n in cur_idx - base_idx:
        drift["indexes_added"].append({"schema": s, "table": t, "index": n})
    for s, t, n in base_idx - cur_idx:
        drift["indexes_removed"].append({"schema": s, "table": t, "index": n})

    # FKs
    cur_fk  = {(f["parent_schema"], f["parent_table"], f["fk_name"]) for f in current.get("foreign_keys", [])}
    base_fk = {(f["parent_schema"], f["parent_table"], f["fk_name"]) for f in baseline.get("foreign_keys", [])}
    for s, t, n in cur_fk - base_fk:
        drift["fkeys_added"].append({"schema": s, "table": t, "fk": n})
    for s, t, n in base_fk - cur_fk:
        drift["fkeys_removed"].append({"schema": s, "table": t, "fk": n})

    total = sum(len(v) for v in drift.values())
    return {
        "has_drift":      total > 0,
        "drift_count":    total,
        "drift":          drift,
        "compared_at":    datetime.utcnow().isoformat(),
    }


def generate_migration_sql(drift: dict, direction: str = "up") -> list:
    """
    Generate T-SQL migration script from drift results.
    direction='up' = apply changes, 'down' = rollback (if rollback_sql stored)
    """
    scripts = []
    d = drift.get("drift", {})

    if direction == "up":
        # Tables removed (drop = dangerous, comment only)
        for t in d.get("tables_removed", []):
            scripts.append({
                "type":     "WARNING_DROP_TABLE",
                "severity": "HIGH",
                "table":    f"{t['schema']}.{t['table']}",
                "sql":      f"-- DROP TABLE {t['schema']}.{t['table']}; -- WARNING: data loss risk",
                "note":     "Manually review before executing",
            })

        # Tables added
        for t in d.get("tables_added", []):
            scripts.append({
                "type":     "CREATE_TABLE",
                "severity": "INFO",
                "table":    f"{t['schema']}.{t['table']}",
                "sql":      f"-- New table: {t['schema']}.{t['table']} — create script not auto-generated (capture CREATE TABLE separately)",
                "note":     "Capture from source or generate from current schema",
            })

        # Columns added
        for c in d.get("columns_added", []):
            scripts.append({
                "type":     "ALTER_TABLE_ADD_COLUMN",
                "severity": "LOW",
                "table":    f"{c['schema']}.{c['table']}",
                "sql":      f"-- ADD: {c['column']} ({c['type']}) — manually generate ALTER TABLE ADD",
                "note":     "Add explicit data type and constraints",
            })

        # Columns removed
        for c in d.get("columns_removed", []):
            scripts.append({
                "type":     "WARNING_DROP_COLUMN",
                "severity": "MEDIUM",
                "table":    f"{c['schema']}.{c['table']}",
                "sql":      f"-- DROP COLUMN: {c['schema']}.{c['table']}.{c['column']} — data loss risk",
                "note":     "Verify no dependencies before executing",
            })

        # Indexes added
        for i in d.get("indexes_added", []):
            scripts.append({
                "type":     "CREATE_INDEX",
                "severity": "LOW",
                "table":    f"{i['schema']}.{i['table']}",
                "sql":      f"-- New index: {i['schema']}.{i['table']}.{i['index']} — generate CREATE INDEX from current schema",
                "note":     "Verify with execution plan before creating in production",
            })

        # FKs added
        for fk in d.get("fkeys_added", []):
            scripts.append({
                "type":     "ADD_FK",
                "severity": "MEDIUM",
                "table":    f"{fk['schema']}.{fk['table']}",
                "sql":      f"-- New FK: {fk['fk']} on {fk['schema']}.{fk['table']} — generate ALTER TABLE ADD CONSTRAINT",
                "note":     "Check referential integrity before adding",
            })

    return scripts


def apply_version(version: str, direction: str = "up", applied_by: str = "dba_agent"):
    """Record a version as applied."""
    init()
    c = _conn()
    c.execute(
        "INSERT OR IGNORE INTO app_schema_migrations (version, applied_at, applied_by, direction) VALUES (?,?,?,?)",
        (version, datetime.utcnow().isoformat(), applied_by, direction)
    )
    c.commit()
    c.close()


def list_versions() -> list:
    init()
    c = _conn()
    rows = c.execute("SELECT * FROM app_schema_migrations ORDER BY id DESC").fetchall()
    c.close()
    return [dict(r) for r in rows]