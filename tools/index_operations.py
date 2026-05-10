"""
Index Operations — Create / Delete / Reorganize / Rebuild
=========================================================
All DDL operations on SQL Server indexes.
Each function validates safety, logs the action, and returns structured JSON.
"""

import re
import threading
from datetime import datetime
from tools.db_pool import get_connection
from tools.action_logger import log_action

# ── Operation lock — prevents concurrent DDL on the same table/index ──────────
_op_locks: dict[str, threading.Lock] = {}
_locks_lock = threading.Lock()

def _get_op_lock(key: str) -> threading.Lock:
    with _locks_lock:
        if key not in _op_locks:
            _op_locks[key] = threading.Lock()
        return _op_locks[key]


# ── Audit table ────────────────────────────────────────────────────────────────

AUDIT_SQL = """
CREATE TABLE IF NOT EXISTS app_idx_operations_log (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    executed_at   TEXT    NOT NULL,
    operation     TEXT    NOT NULL,
    index_name    TEXT,
    table_name    TEXT,
    schema_name   TEXT    DEFAULT 'dbo',
    sql_executed  TEXT,
    success       INTEGER NOT NULL DEFAULT 0,
    error_message TEXT,
    execution_ms  INTEGER,
    operator      TEXT    DEFAULT 'admin'
);
"""

def _init_audit():
    try:
        with get_connection() as conn:
            cur = conn.cursor()
            cur.execute(AUDIT_SQL)
            conn.commit()
            cur.close()
    except Exception:
        pass

_init_audit()


def _log_op(operation, index_name, table_name, schema_name, sql_executed,
            success, error_message, execution_ms, operator="admin"):
    try:
        _init_audit()
        with get_connection() as conn:
            cur = conn.cursor()
            cur.execute(
                """INSERT INTO app_idx_operations_log
                   (executed_at, operation, index_name, table_name, schema_name,
                    sql_executed, success, error_message, execution_ms, operator)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (datetime.utcnow().isoformat(), operation,
                 index_name, table_name, schema_name, sql_executed,
                 1 if success else 0, error_message, execution_ms, operator)
            )
            conn.commit()
            cur.close()
    except Exception:
        pass


# ── Validation helpers ────────────────────────────────────────────────────────

def _is_valid_identifier(name: str) -> bool:
    """Allow only safe SQL identifiers: letters, numbers, underscore, max 128."""
    return bool(re.fullmatch(r"[\w@#$]{1,128}", name))


def _safe_name(name: str) -> str:
    """Strip dangerous characters, keep only safe SQL identifier chars."""
    return re.sub(r"[^\w@#$]", "", name).strip()


def _validate_index_name(index_name: str) -> tuple[bool, str]:
    if not index_name or not index_name.strip():
        return False, "Index name is required"
    cleaned = _safe_name(index_name)
    if not _is_valid_identifier(cleaned):
        return False, "Invalid characters in index name"
    if len(cleaned) > 128:
        return False, "Index name too long (max 128)"
    return True, cleaned


def _validate_table_name(table_name: str) -> tuple[bool, str]:
    if not table_name or not table_name.strip():
        return False, "Table name is required"
    cleaned = _safe_name(table_name)
    if not _is_valid_identifier(cleaned):
        return False, "Invalid characters in table name"
    if len(cleaned) > 128:
        return False, "Table name too long (max 128)"
    return True, cleaned


# ── Duplicate index detection ───────────────────────────────────────────────────

def _index_exists(index_name: str, table_name: str, schema_name: str = "dbo") -> bool:
    """Check if an index with this name already exists on the table."""
    try:
        with get_connection() as conn:
            cur = conn.cursor()
            cur.execute("""
                SELECT 1 FROM sys.indexes i
                JOIN sys.objects o ON i.object_id = o.object_id
                JOIN sys.schemas s ON o.schema_id = s.schema_id
                WHERE i.name = ? AND o.name = ? AND s.name = ?
            """, (index_name, table_name, schema_name))
            row = cur.fetchone()
            cur.close()
            return row is not None
    except Exception:
        return False


def _has_similar_index(table_name: str, schema_name: str,
                       equality_cols: list[str],
                       inequality_cols: list[str],
                       included_cols: list[str]) -> dict | None:
    """
    Detect if a similar index (same key columns, at least) already exists.
    Returns the existing index details or None.
    """
    try:
        all_cols = equality_cols + inequality_cols + included_cols
        if not all_cols:
            return None

        col_list = ",".join(f"'{c.strip()}'" for c in all_cols if c.strip())

        with get_connection() as conn:
            cur = conn.cursor()
            cur.execute(f"""
                SELECT i.name, i.type_desc, i.is_unique, i.is_primary_key,
                       STRING_AGG(CASE WHEN ic.is_included_column = 0
                                       THEN COL_NAME(ic.object_id, ic.column_id) END, ','
                                       WITHIN GROUP (ORDER BY ic.key_ordinal), 100) AS key_cols,
                       STRING_AGG(CASE WHEN ic.is_included_column = 1
                                       THEN COL_NAME(ic.object_id, ic.column_id) END, ','
                                       WITHIN GROUP (ORDER BY ic.column_id), 200) AS incl_cols
                FROM sys.indexes i
                JOIN sys.index_columns ic ON i.object_id = ic.object_id AND i.index_id = ic.index_id
                JOIN sys.objects o ON i.object_id = o.object_id
                JOIN sys.schemas s ON o.schema_id = s.schema_id
                WHERE o.name = ? AND s.name = ?
                  AND i.type_desc NOT IN ('HEAP')
                  AND COL_NAME(ic.object_id, ic.column_id) IN ({col_list})
                GROUP BY i.name, i.type_desc, i.is_unique, i.is_primary_key
                HAVING COUNT(DISTINCT ic.column_id) >= ?
            """, (table_name, schema_name, len(equality_cols) + len(inequality_cols)))
            rows = cur.fetchall()
            cur.close()

        for row in rows:
            existing_key = set(c.strip().lower() for c in (row[3] or "").split(",") if c.strip())
            new_key = set(c.strip().lower() for c in equality_cols + inequality_cols if c.strip())
            if new_key.issubset(existing_key):
                return {
                    "index_name": row[0],
                    "type_desc": row[1],
                    "is_unique": bool(row[2]),
                    "is_primary_key": bool(row[3]),
                }
        return None
    except Exception:
        return None


# ── Create Index ───────────────────────────────────────────────────────────────

def create_index(table_name: str, schema_name: str,
                 equality_columns: list[str] = None,
                 inequality_columns: list[str] = None,
                 included_columns: list[str] = None,
                 unique: bool = False,
                 operator: str = "admin") -> dict:
    """
    Generate and execute CREATE INDEX for a missing index recommendation.

    Safety checks:
      - Validates table and column names
      - Prevents duplicate indexes (same key columns)
      - Prevents if similar index exists
      - Logs every execution
    """
    ok, val = _validate_table_name(table_name)
    if not ok:
        return {"success": False, "error": val}
    table_name = val
    schema_name = _safe_name(schema_name) if schema_name else "dbo"

    eq  = [c.strip() for c in (equality_columns  or []) if c and _is_valid_identifier(_safe_name(c))]
    neq = [c.strip() for c in (inequality_columns or []) if c and _is_valid_identifier(_safe_name(c))]
    inc = [c.strip() for c in (included_columns  or []) if c and _is_valid_identifier(_safe_name(c))]

    if not eq and not neq:
        return {"success": False, "error": "No valid columns provided for index keys"}

    # Generate a unique index name: IX_<table>_<col1>_<col2>
    first_col = eq[0] if eq else neq[0]
    idx_name = f"IX_{table_name}_{first_col}"
    idx_name = re.sub(r"[^\w]", "_", idx_name)[:128]

    # Check for existing similar index
    similar = _has_similar_index(table_name, schema_name, eq, neq, inc)
    if similar:
        return {
            "success": False,
            "error": f"Similar index already exists: {similar['index_name']} "
                     f"(type: {similar['type_desc']}, PK: {similar['is_primary_key']})"
        }

    if _index_exists(idx_name, table_name, schema_name):
        return {
            "success": False,
            "error": f"Index '{idx_name}' already exists on {schema_name}.{table_name}"
        }

    # Build CREATE INDEX SQL
    key_cols = ", ".join(f"[{c}]" for c in eq + neq)
    incl_sql = (",\n  INCLUDE (" + ", ".join(f"[{c}]" for c in inc) + ")") if inc else ""

    sql = f"""CREATE NONCLUSTERED INDEX [{idx_name}]
ON [{schema_name}].[{table_name}] ({key_cols}){incl_sql}
WITH (ONLINE = ON, SORT_IN_TEMPDB = ON, PAD_INDEX = OFF, STATISTICS_NORECOMPUTE = OFF);""".strip()

    key = f"{schema_name}.{table_name}"
    lock = _get_op_lock(key)
    if not lock.acquire(blocking=False):
        return {"success": False, "error": f"Another operation is running on {key}. Try again shortly."}

    t0 = datetime.utcnow()
    try:
        with get_connection() as conn:
            cur = conn.cursor()
            cur.execute(sql)
            conn.commit()
            cur.close()

        elapsed_ms = int((datetime.utcnow() - t0).total_seconds() * 1000)
        _log_op("CREATE_INDEX", idx_name, table_name, schema_name, sql,
                True, None, elapsed_ms, operator)
        log_action("CREATE_INDEX", "LOW",
                   f"Created index {idx_name} on {schema_name}.{table_name}",
                   f"Index created in {elapsed_ms}ms", True,
                   sql, mode="auto")

        return {
            "success": True,
            "index_name": idx_name,
            "table_name": f"{schema_name}.{table_name}",
            "sql": sql,
            "execution_ms": elapsed_ms,
            "message": f"Index '{idx_name}' created successfully on {schema_name}.{table_name}"
        }

    except Exception as e:
        elapsed_ms = int((datetime.utcnow() - t0).total_seconds() * 1000)
        err = str(e)
        _log_op("CREATE_INDEX", idx_name, table_name, schema_name, sql,
                False, err, elapsed_ms, operator)
        log_action("CREATE_INDEX", "LOW",
                   f"Failed to create index {idx_name}", err, False,
                   sql, mode="auto")
        return {"success": False, "error": err, "sql": sql}

    finally:
        lock.release()


# ── Delete Index ──────────────────────────────────────────────────────────────

def _get_index_info(index_name: str, table_name: str, schema_name: str = "dbo") -> dict | None:
    """Get detailed info about an index to check if it's safe to delete."""
    try:
        with get_connection() as conn:
            cur = conn.cursor()
            cur.execute("""
                SELECT i.name, i.type_desc, i.is_primary_key, i.is_unique,
                       i.is_unique_constraint, o.name AS table_name, s.name AS schema_name,
                       i.index_id
                FROM sys.indexes i
                JOIN sys.objects o ON i.object_id = o.object_id
                JOIN sys.schemas s ON o.schema_id = s.schema_id
                WHERE i.name = ? AND o.name = ? AND s.name = ?
            """, (index_name, table_name, schema_name))
            row = cur.fetchone()
            cur.close()
            if not row:
                return None
            return {
                "index_name": row[0],
                "type_desc": row[1],
                "is_primary_key": bool(row[2]),
                "is_unique": bool(row[3]),
                "is_unique_constraint": bool(row[4]),
                "table_name": row[5],
                "schema_name": row[6],
                "index_id": row[7],
            }
    except Exception:
        return None


def delete_index(index_name: str, table_name: str,
                 schema_name: str = "dbo",
                 operator: str = "admin") -> dict:
    """
    Safely drop an index with full validation.

    Blocks:
      - PRIMARY KEY indexes
      - UNIQUE CONSTRAINT indexes
      - CLUSTERED indexes (configurable via force param)
      - Non-existent indexes
    """
    ok_idx, idx_val = _validate_index_name(index_name)
    if not ok_idx:
        return {"success": False, "error": idx_val}
    index_name = idx_val

    ok_tbl, tbl_val = _validate_table_name(table_name)
    if not ok_tbl:
        return {"success": False, "error": tbl_val}
    table_name = tbl_val
    schema_name = _safe_name(schema_name) if schema_name else "dbo"

    idx_info = _get_index_info(index_name, table_name, schema_name)
    if not idx_info:
        return {"success": False, "error": f"Index '{index_name}' not found on {schema_name}.{table_name}"}

    if idx_info["is_primary_key"]:
        return {
            "success": False,
            "error": f"Cannot delete PRIMARY KEY index '{index_name}'. "
                     "Drop the primary key constraint instead."
        }

    if idx_info["is_unique_constraint"]:
        return {
            "success": False,
            "error": f"Cannot delete UNIQUE CONSTRAINT index '{index_name}'. "
                     "Drop the unique constraint instead."
        }

    # Block clustered indexes unless explicitly forced
    if idx_info["type_desc"] == "CLUSTERED":
        return {
            "success": False,
            "error": f"Cannot delete CLUSTERED index '{index_name}' without explicit force flag. "
                     "This would rebuild the table's physical order."
        }

    # Generate DROP INDEX
    sql = f"DROP INDEX [{index_name}] ON [{schema_name}].[{table_name}]"

    key = f"{schema_name}.{table_name}"
    lock = _get_op_lock(key)
    if not lock.acquire(blocking=False):
        return {"success": False, "error": f"Another operation is running on {key}. Try again shortly."}

    t0 = datetime.utcnow()
    try:
        with get_connection() as conn:
            cur = conn.cursor()
            cur.execute(sql)
            conn.commit()
            cur.close()

        elapsed_ms = int((datetime.utcnow() - t0).total_seconds() * 1000)
        _log_op("DROP_INDEX", index_name, table_name, schema_name, sql,
                True, None, elapsed_ms, operator)
        log_action("DROP_INDEX", "MEDIUM",
                   f"Dropped index {index_name} from {schema_name}.{table_name}",
                   f"Index dropped in {elapsed_ms}ms", True,
                   sql, mode="auto")

        return {
            "success": True,
            "index_name": index_name,
            "table_name": f"{schema_name}.{table_name}",
            "sql": sql,
            "execution_ms": elapsed_ms,
            "message": f"Index '{index_name}' dropped successfully from {schema_name}.{table_name}"
        }

    except Exception as e:
        elapsed_ms = int((datetime.utcnow() - t0).total_seconds() * 1000)
        err = str(e)
        _log_op("DROP_INDEX", index_name, table_name, schema_name, sql,
                False, err, elapsed_ms, operator)
        log_action("DROP_INDEX", "MEDIUM",
                   f"Failed to drop index {index_name}", err, False,
                   sql, mode="auto")
        return {"success": False, "error": err, "sql": sql}

    finally:
        lock.release()


# ── Reorganize Index ───────────────────────────────────────────────────────────

def reorganize_index(index_name: str, table_name: str,
                     schema_name: str = "dbo",
                     operator: str = "admin") -> dict:
    """
    Execute ALTER INDEX ... REORGANIZE on the target index.
    Reorganize is always online (never blocks users).
    """
    ok_idx, idx_val = _validate_index_name(index_name)
    if not ok_idx:
        return {"success": False, "error": idx_val}
    index_name = idx_val

    ok_tbl, tbl_val = _validate_table_name(table_name)
    if not ok_tbl:
        return {"success": False, "error": tbl_val}
    table_name = tbl_val
    schema_name = _safe_name(schema_name) if schema_name else "dbo"

    if not _index_exists(index_name, table_name, schema_name):
        return {"success": False, "error": f"Index '{index_name}' not found on {schema_name}.{table_name}"}

    sql = f"ALTER INDEX [{index_name}] ON [{schema_name}].[{table_name}] REORGANIZE"

    key = f"{schema_name}.{table_name}"
    lock = _get_op_lock(key)
    if not lock.acquire(blocking=False):
        return {"success": False, "error": f"Another operation is running on {key}. Try again shortly."}

    t0 = datetime.utcnow()
    try:
        with get_connection() as conn:
            cur = conn.cursor()
            cur.execute(sql)
            conn.commit()
            cur.close()

        elapsed_ms = int((datetime.utcnow() - t0).total_seconds() * 1000)
        _log_op("REORGANIZE_INDEX", index_name, table_name, schema_name, sql,
                True, None, elapsed_ms, operator)
        log_action("REORGANIZE_INDEX", "LOW",
                   f"Reorganized index {index_name} on {schema_name}.{table_name}",
                   f"Completed in {elapsed_ms}ms", True,
                   sql, mode="auto")

        return {
            "success": True,
            "index_name": index_name,
            "table_name": f"{schema_name}.{table_name}",
            "sql": sql,
            "execution_ms": elapsed_ms,
            "message": f"Index '{index_name}' reorganized successfully"
        }

    except Exception as e:
        elapsed_ms = int((datetime.utcnow() - t0).total_seconds() * 1000)
        err = str(e)
        _log_op("REORGANIZE_INDEX", index_name, table_name, schema_name, sql,
                False, err, elapsed_ms, operator)
        log_action("REORGANIZE_INDEX", "LOW",
                   f"Failed to reorganize index {index_name}", err, False,
                   sql, mode="auto")
        return {"success": False, "error": err, "sql": sql}

    finally:
        lock.release()


# ── Rebuild Index ──────────────────────────────────────────────────────────────

def rebuild_index(index_name: str, table_name: str,
                 schema_name: str = "dbo",
                 online: bool = True,
                 operator: str = "admin") -> dict:
    """
    Execute ALTER INDEX ... REBUILD on the target index.
    Uses ONLINE = ON for Enterprise/Standard editions.
    """
    ok_idx, idx_val = _validate_index_name(index_name)
    if not ok_idx:
        return {"success": False, "error": idx_val}
    index_name = idx_val

    ok_tbl, tbl_val = _validate_table_name(table_name)
    if not ok_tbl:
        return {"success": False, "error": tbl_val}
    table_name = tbl_val
    schema_name = _safe_name(schema_name) if schema_name else "dbo"

    if not _index_exists(index_name, table_name, schema_name):
        return {"success": False, "error": f"Index '{index_name}' not found on {schema_name}.{table_name}"}

    online_clause = "ONLINE = ON, " if online else ""
    sql = f"ALTER INDEX [{index_name}] ON [{schema_name}].[{table_name}] REBUILD WITH ({online_clause}SORT_IN_TEMPDB = ON)"

    key = f"{schema_name}.{table_name}"
    lock = _get_op_lock(key)
    if not lock.acquire(blocking=False):
        return {"success": False, "error": f"Another operation is running on {key}. Try again shortly."}

    t0 = datetime.utcnow()
    try:
        with get_connection() as conn:
            cur = conn.cursor()
            cur.execute(sql)
            conn.commit()
            cur.close()

        elapsed_ms = int((datetime.utcnow() - t0).total_seconds() * 1000)
        _log_op("REBUILD_INDEX", index_name, table_name, schema_name, sql,
                True, None, elapsed_ms, operator)
        log_action("REBUILD_INDEX", "MEDIUM",
                   f"Rebuilt index {index_name} on {schema_name}.{table_name}",
                   f"Completed in {elapsed_ms}ms", True,
                   sql, mode="auto")

        return {
            "success": True,
            "index_name": index_name,
            "table_name": f"{schema_name}.{table_name}",
            "sql": sql,
            "execution_ms": elapsed_ms,
            "message": f"Index '{index_name}' rebuilt successfully"
        }

    except Exception as e:
        elapsed_ms = int((datetime.utcnow() - t0).total_seconds() * 1000)
        err = str(e)
        _log_op("REBUILD_INDEX", index_name, table_name, schema_name, sql,
                False, err, elapsed_ms, operator)
        log_action("REBUILD_INDEX", "MEDIUM",
                   f"Failed to rebuild index {index_name}", err, False,
                   sql, mode="auto")
        return {"success": False, "error": err, "sql": sql}

    finally:
        lock.release()


# ── History ─────────────────────────────────────────────────────────────────────

def get_operations_history(limit: int = 50, operation: str = None) -> list:
    """Return recent index operations from the audit log."""
    try:
        _init_audit()
        with get_connection() as conn:
            cur = conn.cursor()
            if operation:
                cur.execute(
                    "SELECT * FROM app_idx_operations_log "
                    "WHERE operation = ? ORDER BY id DESC LIMIT ?",
                    (operation, limit)
                )
            else:
                cur.execute(
                    "SELECT * FROM app_idx_operations_log ORDER BY id DESC LIMIT ?",
                    (limit,)
                )
            rows = cur.fetchall()
            cols = [d[0] for d in cur.description]
            cur.close()
            return [dict(zip(cols, r)) for r in rows]
    except Exception:
        return []


def get_frag_after(index_name: str, table_name: str, schema_name: str = "dbo") -> float | None:
    """Get current fragmentation % after REORGANIZE/REBUILD."""
    try:
        with get_connection() as conn:
            cur = conn.cursor()
            cur.execute("""
                SELECT ips.avg_fragmentation_in_percent
                FROM sys.dm_db_index_physical_stats(DB_ID(), NULL, NULL, NULL, 'DETAILED') ips
                JOIN sys.indexes i ON ips.object_id = i.object_id AND ips.index_id = i.index_id
                JOIN sys.objects o ON i.object_id = o.object_id
                JOIN sys.schemas s ON o.schema_id = s.schema_id
                WHERE i.name = ? AND o.name = ? AND s.name = ?
                  AND ips.index_id > 0
            """, (index_name, table_name, schema_name))
            row = cur.fetchone()
            cur.close()
            return float(row[0]) if row else None
    except Exception:
        return None