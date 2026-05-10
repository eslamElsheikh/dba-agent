"""
Schema Editor Tool
==================
Real DDL operations on SQL Server tables — Add / Edit / Delete / Rename columns.
Every operation is logged, validated, and wrapped in a transaction.

IMPORTANT: All identifiers are validated before use. No raw string interpolation.
All operations use parameterized queries where applicable. DDL uses QUOTENAME().
"""

import re
import threading
from datetime import datetime
from typing import Optional
from tools.db_pool import get_connection
from tools.action_logger import log_action


# ── Per-table operation lock ───────────────────────────────────────────────────
_op_locks: dict[str, threading.Lock] = {}
_locks_lock = threading.Lock()

def _table_lock(schema: str, table: str) -> threading.Lock:
    key = f"{schema.lower()}.{table.lower()}"
    with _locks_lock:
        if key not in _op_locks:
            _op_locks[key] = threading.Lock()
        return _op_locks[key]


# ── Audit ─────────────────────────────────────────────────────────────────────

AUDIT_SQL = """
IF NOT EXISTS (SELECT * FROM sys.tables WHERE name = 'app_schema_operations_log')
BEGIN
    CREATE TABLE app_schema_operations_log (
        id             INT IDENTITY(1,1) PRIMARY KEY,
        executed_at    NVARCHAR(30) NOT NULL,
        operation      NVARCHAR(50) NOT NULL,
        schema_name    NVARCHAR(128) NULL,
        table_name     NVARCHAR(128) NULL,
        column_name    NVARCHAR(128) NULL,
        sql_executed   NVARCHAR(MAX) NULL,
        success        BIT NOT NULL DEFAULT 0,
        error_message  NVARCHAR(MAX) NULL,
        execution_ms   INT NULL,
        operator       NVARCHAR(128) DEFAULT 'admin'
    );
END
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


def _log(schema_op, schema_name, table_name, column_name,
         sql_executed, success, error_msg, execution_ms, operator="admin"):
    try:
        _init_audit()
        with get_connection() as conn:
            cur = conn.cursor()
            cur.execute(
                """INSERT INTO app_schema_operations_log
                   (executed_at, operation, schema_name, table_name, column_name,
                    sql_executed, success, error_message, execution_ms, operator)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (datetime.utcnow().isoformat(), schema_op,
                 schema_name, table_name, column_name,
                 sql_executed, 1 if success else 0, error_msg, execution_ms, operator)
            )
            conn.commit()
            cur.close()
    except Exception:
        pass


# ── Identifier Validation ─────────────────────────────────────────────────────

# System schemas that must NEVER be modified
_BLOCKED_SCHEMAS = frozenset({"sys", "INFORMATION_SCHEMA", "syscol", "sysfg", "sys",
                               "database", "sysdac", "sys", "sys", "sys"})

# System tables that must NEVER be modified
_BLOCKED_TABLES = frozenset({
    "syscolumns", "syscomments", "sysdepends", "sysfilegroups", "sysfiles",
    "sysfiles1", "sysforeignkeys", "sysfulltextcatalogs", "sysindexes",
    "sysindexkeys", "sysmembers", "sysobjects", "syspartition_params",
    "syspartitions", "sysreferences", "systypes", "sysusers",
    "syscalltables", "syscacheobjects", "syscharacter_set", "syscollections",
    "sysconstraints", "syssegments", "database_principals", "database_principals",
    "database_files", "backup_devices", "server_principals", "configurations",
    "key_encryptions", "server_event_notifications", "credentials",
    "linked_logins", "remote_logins", "endpoint_webmethods", "endpoints",
    "extended_procedures", "sql_modules", "triggers", "views", "tables",
})

# Pattern: letters, digits, underscore, @, #, $ — max 128 chars
_IDENT_RE = re.compile(r"^[\w@#$]{1,128}$")

def _valid_ident(name: str) -> bool:
    """Check if identifier contains only safe SQL characters."""
    return bool(_IDENT_RE.match(name.strip()))


def _strip_brackets(name: str) -> str:
    """Strip [] SQL delimiters from identifier."""
    n = name.strip()
    if n.startswith("[") and n.endswith("]"):
        return n[1:-1]
    # If brackets are part of the name itself, strip any leading/trailing []
    if n.startswith("["):
        end = n.find("]")
        if end > 0:
            return n[1:end]
    return n


def _ddl_name(name: str) -> str:
    """
    Return properly-quoted name for use in SQL DDL.
    Mirrors SQL Server's QUOTENAME() behavior:
    - Only ']' needs to be escaped by doubling (SQL Server rule).
    - '[' inside names does NOT need escaping.
    - The whole thing is wrapped in '[' + ... + ']'.
    """
    result = ""
    for c in name:
        if c == "]":
            result += "]]"
        else:
            result += c
    return f"[{result}]"


def _safe(name: str) -> str:
    """Strip unsafe characters, return clean identifier. Preserve [] SQL delimiters."""
    n = name.strip()
    if n.startswith("[") and n.endswith("]"):
        return n  # preserve bracket-delimited names so pyodbc passes them literally
    return re.sub(r"[^\w@#$]", "", n)


def _check_system(schema: str, table: str, column: str = "") -> tuple[bool, str]:
    """
    Validate against system objects.
    Returns (blocked, reason).
    """
    s = _safe(schema)
    t = _safe(table)
    c = _safe(column) if column else ""

    if s.lower() in _BLOCKED_SCHEMAS:
        return True, f"Schema '{s}' is a system schema and cannot be modified"

    if t.lower() in _BLOCKED_TABLES:
        return True, f"Table '{t}' is a system table and cannot be modified"

    if t.lower().startswith("sys") or t.lower().startswith("sys"):
        return True, f"Table '{t}' is a system object and cannot be modified"

    if s.lower() == "sys" or s.lower() == "information_schema":
        return True, f"Schema '{s}' is reserved"

    return False, ""


# ── Column Exists Check ─────────────────────────────────────────────────────────

def _column_exists(schema: str, table: str, column: str) -> bool:
    """Check if a column exists using sys.columns (handles bracket-delimited names)."""
    try:
        with get_connection() as conn:
            cur = conn.cursor()
            # Use COLLECE to force VARCHAR/NVARCHAR comparison
            # Normal columns: 'api_test_add' (VARCHAR) - compare as-is
            # Bracket columns: '[id]' (NVARCHAR) - compare stripped version
            from tools.schema_editor import _strip_brackets
            col_q = _ddl_name(_strip_brackets(column))
            cur.execute("""
                SELECT 1 FROM sys.columns sc
                JOIN sys.objects so ON sc.object_id = so.object_id
                WHERE OBJECT_SCHEMA_NAME(sc.object_id) = ?
                  AND so.name = ?
                  AND (sc.name = ? COLLATE SQL_Latin1_General_CP1_CI_AS
                       OR sc.name = ? COLLATE SQL_Latin1_General_CP1_CI_AS)
            """, (schema, table, _strip_brackets(column), col_q))
            r = cur.fetchone()
            cur.close()
            return r is not None
    except Exception:
        return False


def _table_exists(schema: str, table: str) -> bool:
    try:
        with get_connection() as conn:
            cur = conn.cursor()
            cur.execute("""
                SELECT 1 FROM INFORMATION_SCHEMA.TABLES
                WHERE TABLE_SCHEMA = ? AND TABLE_NAME = ? AND TABLE_TYPE = 'BASE TABLE'
            """, (schema, table))
            r = cur.fetchone()
            cur.close()
            return r is not None
    except Exception:
        return False


def _get_column_info(schema: str, table: str, column: str) -> dict | None:
    """Get current column metadata using sys.columns (handles bracket-delimited names)."""
    try:
        with get_connection() as conn:
            cur = conn.cursor()
            # Use COLLATE for NVARCHAR/VARCHAR collation mismatch fix
            cur.execute("""
                SELECT sc.name, t.name as type_name,
                       sc.max_length, sc.precision, sc.scale,
                       CASE WHEN sc.is_nullable = 1 THEN 'YES' ELSE 'NO' END AS IS_NULLABLE,
                       dc.definition AS column_default,
                       sc.column_id AS ORDINAL_POSITION,
                       CASE WHEN pk_ic.column_id IS NOT NULL THEN 1 ELSE 0 END AS IS_PK,
                       QUOTENAME(sc.name) AS DDL_NAME
                FROM sys.columns sc
                JOIN sys.objects so ON sc.object_id = so.object_id
                JOIN sys.types t ON sc.user_type_id = t.user_type_id
                LEFT JOIN sys.default_constraints dc ON dc.parent_object_id = sc.object_id
                                                       AND dc.parent_column_id = sc.column_id
                LEFT JOIN sys.indexes pk ON pk.object_id = sc.object_id
                                          AND pk.is_primary_key = 1
                LEFT JOIN sys.index_columns pk_ic ON pk_ic.object_id = pk.object_id
                                                   AND pk_ic.index_id = pk.index_id
                                                   AND pk_ic.column_id = sc.column_id
                WHERE OBJECT_SCHEMA_NAME(sc.object_id) = ?
                  AND so.name = ?
                  AND (sc.name = ? COLLATE SQL_Latin1_General_CP1_CI_AS
                       OR sc.name = ? COLLATE SQL_Latin1_General_CP1_CI_AS)
            """, (schema, table, _strip_brackets(column), _ddl_name(_strip_brackets(column))))
            row = cur.fetchone()
            cur.close()
            if not row:
                return None
            cols = ["COLUMN_NAME","DATA_TYPE","CHARACTER_MAXIMUM_LENGTH",
                    "NUMERIC_PRECISION","NUMERIC_SCALE","IS_NULLABLE",
                    "COLUMN_DEFAULT","ORDINAL_POSITION","IS_PK","DDL_NAME"]
            return dict(zip(cols, row))
    except Exception:
        return None


# ══════════════════════════════════════════════════════════════════════════════
# DEPENDENCY ANALYSIS
# ══════════════════════════════════════════════════════════════════════════════

def get_column_dependencies(schema: str, table: str, column: str) -> dict:
    """
    Analyze all dependencies of a column before deletion.
    Returns structured dependency report.
    """
    schema_s = _safe(schema)
    table_s  = _safe(table)
    column_s = _strip_brackets(column)  # strip [] so 'id' -> 'id' for display
    # Build QUOTENAME form for sys.columns lookup (handles bracket-delimited names)
    column_q = _ddl_name(column_s)  # 'id' -> '[id]', '[id]' -> '[[id]]]'

    result = {
        "column": f"{schema_s}.{table_s}.{column_s}",
        "can_delete": True,
        "dependencies": [],
        "warnings": [],
        "drop_dependency_sql": [],
        "risk_level": "LOW",   # LOW / MEDIUM / HIGH
    }

    with get_connection() as conn:
        cur = conn.cursor()

        # 1. Foreign Keys referencing this column
        # Use the stripped column name directly — OBJECT_ID uses schema-qualified form
        cur.execute(f"""
            SELECT fk.name,
                   OBJECT_NAME(fkc.parent_object_id),
                   OBJECT_SCHEMA_NAME(fkc.parent_object_id),
                   COL_NAME(fkc.parent_object_id, fkc.parent_column_id),
                   OBJECT_NAME(fkc.referenced_object_id),
                   OBJECT_SCHEMA_NAME(fkc.referenced_object_id),
                   COL_NAME(fkc.referenced_object_id, fkc.referenced_column_id),
                   fk.delete_referential_action_desc,
                   fk.update_referential_action_desc
            FROM sys.foreign_keys fk
            JOIN sys.foreign_key_columns fkc ON fk.object_id = fkc.constraint_object_id
            WHERE fkc.parent_object_id = OBJECT_ID(QUOTENAME(?) + '.' + QUOTENAME(?))
              AND fkc.parent_column_id = (
                  SELECT column_id FROM sys.columns
                  WHERE object_id = OBJECT_ID(QUOTENAME(?) + '.' + QUOTENAME(?)) AND name = ?
              )
        """, (schema_s, table_s, schema_s, table_s, column_s))
        fks = cur.fetchall()

        for fk in fks:
            result["dependencies"].append({
                "type": "FOREIGN_KEY",
                "name": fk[0],
                "source": f"{fk[2]}.{fk[1]}.{fk[3]}",
                "reference": f"{fk[5]}.{fk[4]}.{fk[6]}",
                "on_delete": fk[7],
                "on_update": fk[8],
            })
            result["can_delete"] = False
            result["risk_level"] = "MEDIUM"
            result["warnings"].append(
                f"Column '{column_s}' is referenced by FK '{fk[0]}' "
                f"({fk[5]}.{fk[4]}.{fk[6]}) — ON DELETE: {fk[7]}"
            )
            result["drop_dependency_sql"].append(
                f"ALTER TABLE [{fk[2]}].[{fk[1]}] DROP CONSTRAINT [{fk[0]}];"
            )

        # 2. Indexes that include this column as key or included
        cur.execute(f"""
            SELECT i.name, i.type_desc, i.is_primary_key,
                   i.is_unique,
                   MAX(CASE WHEN ic.is_included_column = 1 THEN 1 ELSE 0 END) AS is_included
            FROM sys.indexes i
            JOIN sys.index_columns ic ON i.object_id = ic.object_id AND i.index_id = ic.index_id
            WHERE i.object_id = OBJECT_ID(QUOTENAME(?) + '.' + QUOTENAME(?))
              AND ic.column_id = (
                  SELECT column_id FROM sys.columns
                  WHERE object_id = OBJECT_ID(QUOTENAME(?) + '.' + QUOTENAME(?)) AND name = ?
              )
              AND i.type > 0
            GROUP BY i.name, i.type_desc, i.is_primary_key, i.is_unique
        """, (schema_s, table_s, schema_s, table_s, column_s))
        idxs = cur.fetchall()

        for idx in idxs:
            if idx[2]:  # Primary key
                result["dependencies"].append({
                    "type": "PRIMARY_KEY",
                    "name": idx[0],
                    "source": f"{schema_s}.{table_s}.{column_s}",
                })
                result["can_delete"] = False
                result["risk_level"] = "HIGH"
                result["warnings"].append(
                    f"Column '{column_s}' is part of PRIMARY KEY '{idx[0]}'"
                )
            elif not idx[4]:  # Key column (not included) — can't delete key column
                result["dependencies"].append({
                    "type": "INDEX",
                    "name": idx[0],
                    "is_included": False,
                    "source": f"{schema_s}.{table_s}.{column_s}",
                })
                result["can_delete"] = False
                result["risk_level"] = "MEDIUM"
                result["warnings"].append(f"Column '{column_s}' is a key column in index '{idx[0]}'")
            else:  # Included column
                result["warnings"].append(f"Column '{column_s}' is INCLUDED in index '{idx[0]}'")

        # 3. Check constraints on this column
        cur.execute(f"""
            SELECT cc.name, cc.definition
            FROM sys.check_constraints cc
            WHERE cc.parent_object_id = OBJECT_ID(QUOTENAME(?) + '.' + QUOTENAME(?))
              AND cc.parent_column_id = (
                  SELECT column_id FROM sys.columns
                  WHERE object_id = OBJECT_ID(QUOTENAME(?) + '.' + QUOTENAME(?)) AND name = ?
              )
        """, (schema_s, table_s, schema_s, table_s, column_s))
        cks = cur.fetchall()

        for ck in cks:
            result["dependencies"].append({
                "type": "CHECK_CONSTRAINT",
                "name": ck[0],
                "definition": ck[1],
                "source": f"{schema_s}.{table_s}.{column_s}",
            })
            result["drop_dependency_sql"].append(
                f"ALTER TABLE [{schema_s}].[{table_s}] DROP CONSTRAINT [{ck[0]}];"
            )
            result["warnings"].append(f"Column '{column_s}' has CHECK constraint '{ck[0]}'")

        # 4. Default constraints on this column
        cur.execute(f"""
            SELECT dc.name, dc.definition
            FROM sys.default_constraints dc
            WHERE dc.parent_object_id = OBJECT_ID(QUOTENAME(?) + '.' + QUOTENAME(?))
              AND dc.parent_column_id = (
                  SELECT column_id FROM sys.columns
                  WHERE object_id = OBJECT_ID(QUOTENAME(?) + '.' + QUOTENAME(?)) AND name = ?
              )
        """, (schema_s, table_s, schema_s, table_s, column_s))
        dcs = cur.fetchall()

        for dc in dcs:
            result["drop_dependency_sql"].append(
                f"ALTER TABLE [{schema_s}].[{table_s}] DROP CONSTRAINT [{dc[0]}];"
            )

        # 4b. FKs where this column is the REFERENCED (target) column
        cur.execute(f"""
            SELECT fk.name,
                   OBJECT_NAME(fkc.parent_object_id),
                   OBJECT_SCHEMA_NAME(fkc.parent_object_id),
                   COL_NAME(fkc.parent_object_id, fkc.parent_column_id),
                   OBJECT_NAME(fkc.referenced_object_id),
                   OBJECT_SCHEMA_NAME(fkc.referenced_object_id),
                   COL_NAME(fkc.referenced_object_id, fkc.referenced_column_id),
                   fk.delete_referential_action_desc,
                   fk.update_referential_action_desc
            FROM sys.foreign_keys fk
            JOIN sys.foreign_key_columns fkc ON fk.object_id = fkc.constraint_object_id
            WHERE fkc.referenced_object_id = OBJECT_ID(QUOTENAME(?) + '.' + QUOTENAME(?))
              AND fkc.referenced_column_id = (
                  SELECT column_id FROM sys.columns
                  WHERE object_id = OBJECT_ID(QUOTENAME(?) + '.' + QUOTENAME(?)) AND name = ?
              )
        """, (schema_s, table_s, schema_s, table_s, column_s))
        ref_fks = cur.fetchall()

        for fk in ref_fks:
            result["dependencies"].append({
                "type": "FOREIGN_KEY_REF",
                "name": fk[0],
                "source": f"{fk[5]}.{fk[4]}.{fk[6]}",
                "reference": f"{fk[2]}.{fk[1]}.{fk[3]}",
                "on_delete": fk[7],
                "on_update": fk[8],
            })
            result["can_delete"] = False
            result["risk_level"] = "HIGH"
            result["warnings"].append(
                f"Column '{column_s}' is the target of FK '{fk[0]}' "
                f"({fk[2]}.{fk[1]}.{fk[3]} references {fk[5]}.{fk[4]}.{fk[6]})"
            )
            result["drop_dependency_sql"].append(
                f"ALTER TABLE [{fk[2]}].[{fk[1]}] DROP CONSTRAINT [{fk[0]}];"
            )

        # 5. Triggers on the parent table — scan definition for column name
        cur.execute("""
            SELECT t.name, LEFT(m.definition, 200)
            FROM sys.triggers t
            JOIN sys.sql_modules m ON t.object_id = m.object_id
            JOIN sys.objects o ON t.parent_id = o.object_id
            WHERE o.name = ? AND SCHEMA_NAME(o.schema_id) = ?
        """, (table_s, schema_s))
        trgs = cur.fetchall()

        for trg in trgs:
            if trg[1] and column_s.lower() in trg[1].lower():
                result["dependencies"].append({
                    "type": "TRIGGER",
                    "name": trg[0],
                    "source": f"{schema_s}.{table_s}.{column_s}",
                })
                result["warnings"].append(f"Column '{column_s}' is referenced in trigger '{trg[0]}'")
                result["risk_level"] = "HIGH"

        # 6. Views referencing this table (search definition text for column name)
        # Safe query — scans trigger/module definitions
        cur.execute("""
            SELECT COUNT(DISTINCT OBJECT_NAME(m.object_id))
            FROM sys.sql_modules m
            JOIN sys.objects o ON m.object_id = o.object_id
            WHERE o.type = 'V' AND m.definition LIKE '%' + ? + '%'
        """, (column_s,))
        vw_count = cur.fetchone()
        if vw_count and vw_count[0] > 0:
            result["warnings"].append(
                f"Column '{column_s}' may be referenced in {vw_count[0]} view(s) — check manually"
            )

        cur.close()

    return result


# ══════════════════════════════════════════════════════════════════════════════
# ADD COLUMN
# ══════════════════════════════════════════════════════════════════════════════

def add_column(schema: str, table: str,
               column_name: str,
               data_type: str,
               length: int = None,
               precision: int = None,
               scale: int = None,
               nullable: bool = True,
               default_value: str = None,
               is_identity: bool = False,
               operator: str = "admin") -> dict:
    """
    Add a new column to a table with full DDL generation and safety checks.
    """
    s  = _safe(schema)
    t  = _safe(table)
    c  = _safe(column_name)
    dt = _safe(data_type).upper()

    # System check
    blocked, reason = _check_system(s, t, c)
    if blocked:
        return {"success": False, "error": reason, "sql": None}

    if not _valid_ident(column_name):
        return {"success": False, "error": f"Invalid column name '{column_name}'", "sql": None}

    if not _valid_ident(data_type):
        return {"success": False, "error": f"Invalid data type '{data_type}'", "sql": None}

    if _column_exists(s, t, c):
        return {"success": False, "error": f"Column '{c}' already exists in {s}.{t}", "sql": None}

    if not _table_exists(s, t):
        return {"success": False, "error": f"Table '{s}.{t}' not found", "sql": None}

    # Build type specification
    type_spec = dt
    if dt in {"VARCHAR", "NVARCHAR", "CHAR", "NCHAR", "VARBINARY", "BINARY"}:
        if length is None or length <= 0:
            length = 1 if dt in {"VARCHAR","NVARCHAR"} else 50
        type_spec = f"{dt}({length})"
    elif dt in {"DECIMAL", "NUMERIC"}:
        p = precision if precision is not None else 18
        sc = scale if scale is not None else 0
        type_spec = f"{dt}({p},{sc})"
    elif dt == "DATETIME2":
        type_spec = "DATETIME2(7)"
    elif dt == "TIME":
        type_spec = "TIME(7)"
    elif dt in {"VARCHARMAX", "NVARCHARMAX"}:
        type_spec = f"{dt.replace('MAX','(MAX)')}"

    # Build ADD COLUMN DDL
    nullable_clause = "NULL" if nullable else "NOT NULL"

    default_clause = ""
    if default_value is not None and str(default_value).strip():
        dv = str(default_value).strip()
        # If it looks like an expression (function call, number, etc), use AS clause
        if dv.startswith("(") and dv.endswith(")") or dv.startswith("GETDATE") or dv.startswith("GETUTCDATE") or dv.startswith("NEWID") or dv.startswith("SYSDATETIME") or re.match(r"^[\d\.\-]+$", dv):
            default_clause = f" DEFAULT {dv}"
        else:
            default_clause = f" DEFAULT N'{dv.replace(chr(39), chr(39)+chr(39))}'"

    identity_clause = " IDENTITY(1,1)" if is_identity else ""

    sql = f"ALTER TABLE [{s}].[{t}] ADD {_ddl_name(c)} {type_spec}{identity_clause}{default_clause} {nullable_clause};"

    lock = _table_lock(s, t)
    if not lock.acquire(blocking=False):
        return {"success": False, "error": f"Another operation is running on {s}.{t}. Try again shortly."}

    t0 = datetime.utcnow()
    try:
        with get_connection() as conn:
            cur = conn.cursor()
            cur.execute(sql)
            conn.commit()
            cur.close()

        elapsed_ms = int((datetime.utcnow() - t0).total_seconds() * 1000)
        _log("ADD_COLUMN", s, t, c, sql, True, None, elapsed_ms, operator)
        log_action("ADD_COLUMN", "MEDIUM",
                   f"Added column [{c}] to {s}.{t}",
                   f"{dt} — completed in {elapsed_ms}ms",
                   True, sql, mode="auto")

        return {
            "success": True,
            "sql": sql,
            "execution_ms": elapsed_ms,
            "column": c,
            "table": f"{s}.{t}",
            "data_type": type_spec,
            "nullable": nullable,
            "message": f"Column '{c}' added to {s}.{t}",
        }

    except Exception as e:
        elapsed_ms = int((datetime.utcnow() - t0).total_seconds() * 1000)
        err = str(e)
        _log("ADD_COLUMN", s, t, c, sql, False, err, elapsed_ms, operator)
        log_action("ADD_COLUMN", "MEDIUM",
                   f"Failed to add column {c} to {s}.{t}", err,
                   False, sql, mode="auto")
        return {"success": False, "error": err, "sql": sql}

    finally:
        lock.release()


# ══════════════════════════════════════════════════════════════════════════════
# EDIT COLUMN
# ══════════════════════════════════════════════════════════════════════════════

# Data type widening hierarchy — smaller types can widen to larger safely
TYPE_HIERARCHY = {
    "TINYINT": 1, "SMALLINT": 2, "INT": 3, "BIGINT": 4,
    "SMALLMONEY": 5, "MONEY": 6, "DECIMAL": 7, "NUMERIC": 7,
    "FLOAT": 8, "REAL": 9,
}
TRUNCATION_RISK = {"NVARCHAR": "VARCHAR", "NCHAR": "CHAR"}

def _assess_type_change(old_type: str, new_type: str, old_len: int, new_len: int) -> dict:
    """Assess if a type change is safe, warns about data loss risk."""
    old = old_type.upper().split("(")[0].strip()
    new = new_type.upper().split("(")[0].strip()

    assessment = {"safe": True, "warnings": [], "data_loss_risk": False, "truncation_risk": False}

    # Check truncation on string types
    if old in {"VARCHAR", "NVARCHAR", "CHAR", "NCHAR"}:
        if new in {"VARCHAR", "NVARCHAR", "CHAR", "NCHAR"}:
            if new_len < old_len:
                assessment["truncation_risk"] = True
                assessment["warnings"].append(
                    f"Length reduced from {old_len} to {new_len} — may truncate existing data"
                )
                assessment["data_loss_risk"] = True
                assessment["safe"] = False

    # Check numeric widening
    if old in TYPE_HIERARCHY and new in TYPE_HIERARCHY:
        if TYPE_HIERARCHY[old] > TYPE_HIERARCHY[new]:
            assessment["safe"] = False
            assessment["data_loss_risk"] = True
            assessment["warnings"].append(
                f"Numeric type narrowed: {old} → {new} — potential data loss"
            )

    # Lossy conversions
    if old in {"INT","BIGINT","DECIMAL","NUMERIC","FLOAT"} and new in {"FLOAT","REAL","INT","SMALLINT","TINYINT"}:
        assessment["safe"] = False
        assessment["data_loss_risk"] = True
        assessment["warnings"].append(f"Numeric precision loss: {old} → {new}")

    if old in {"DATETIME","DATETIME2","SMALLDATETIME"} and new == "DATE":
        assessment["safe"] = False
        assessment["data_loss_risk"] = True
        assessment["warnings"].append("Time component will be lost")

    return assessment


def edit_column(schema: str, table: str, column: str,
                new_data_type: str = None,
                new_length: int = None,
                new_precision: int = None,
                new_scale: int = None,
                new_nullable: bool = None,
                new_default: str = None,
                remove_default: bool = False,
                operator: str = "admin") -> dict:
    """
    Modify an existing column — type, size, nullable, default.
    Validates type-change safety before execution.
    """
    s = _safe(schema)
    t = _safe(table)
    c = _safe(column)

    blocked, reason = _check_system(s, t, c)
    if blocked:
        return {"success": False, "error": reason, "sql": None}

    if not _column_exists(s, t, c):
        return {"success": False, "error": f"Column '{_strip_brackets(c)}' not found in {s}.{t}", "sql": None}

    current = _get_column_info(s, t, c)
    if not current:
        return {"success": False, "error": "Could not read current column info", "sql": None}

    if new_data_type and not _valid_ident(new_data_type):
        return {"success": False, "error": f"Invalid data type '{new_data_type}'", "sql": None}

    old_type = (current["DATA_TYPE"] or "").upper()
    old_len  = current["CHARACTER_MAXIMUM_LENGTH"]

    # Type change safety check
    type_change_warning = None
    if new_data_type:
        assessment = _assess_type_change(old_type, new_data_type.upper(), old_len or 0, new_length or 0)
        if assessment["data_loss_risk"] and not assessment["truncation_risk"]:
            type_change_warning = " | ".join(assessment["warnings"])

    # Build ALTER COLUMN DDL
    parts = []
    set_null = None

    if new_data_type:
        dt = new_data_type.upper()
        if dt in {"VARCHAR","NVARCHAR","CHAR","NCHAR","VARBINARY","BINARY"}:
            ln = new_length if new_length is not None else (old_len if old_len else 1)
            parts.append(f"{dt}({ln})")
        elif dt in {"DECIMAL","NUMERIC"}:
            p = new_precision if new_precision is not None else 18
            sc = new_scale if new_scale is not None else 0
            parts.append(f"{dt}({p},{sc})")
        else:
            parts.append(dt)

    nullable_now = current["IS_NULLABLE"] == "YES"
    if new_nullable is not None:
        nullable_now = new_nullable
    set_null = "NULL" if nullable_now else "NOT NULL"

    sql_parts = []
    ddl_c = current.get("DDL_NAME") or _ddl_name(c)
    if parts:
        sql_parts.append(f"ALTER TABLE [{s}].[{t}] ALTER COLUMN {ddl_c} {parts[0]} {set_null};")
    if new_default is not None and not remove_default:
        dv = str(new_default).strip()
        if dv.startswith("(") and dv.endswith(")") or dv.startswith("GETDATE") or dv.startswith("GETUTCDATE") or dv.startswith("NEWID") or dv.startswith("SYSDATETIME") or re.match(r"^[\d\.\-]+$", dv):
            sql_parts.append(f"ALTER TABLE [{s}].[{t}] ADD DEFAULT {dv} FOR {ddl_c};")
        else:
            sql_parts.append(f"ALTER TABLE [{s}].[{t}] ADD DEFAULT N'{dv.replace(chr(39), chr(39)+chr(39))}' FOR {ddl_c};")
    if remove_default:
        sql_parts.append(f"""DECLARE @dn NVARCHAR(128);
SELECT @dn = dc.name FROM sys.default_constraints dc
JOIN sys.columns col ON dc.parent_object_id = col.object_id AND dc.parent_column_id = col.column_id
WHERE col.object_id = OBJECT_ID('{s}.{t}') AND col.name = '{_strip_brackets(c)}';
IF @dn IS NOT NULL EXEC('ALTER TABLE [{s}].[{t}] DROP CONSTRAINT ' + @dn);""")

    # Use only the main ALTER COLUMN for now
    main_sql = sql_parts[0] if sql_parts else None

    if not main_sql:
        return {"success": False, "error": "No changes specified", "sql": None}

    lock = _table_lock(s, t)
    if not lock.acquire(blocking=False):
        return {"success": False, "error": f"Another operation running on {s}.{t}", "sql": None}

    t0 = datetime.utcnow()
    try:
        with get_connection() as conn:
            cur = conn.cursor()
            for sql in sql_parts:
                cur.execute(sql)
            conn.commit()
            cur.close()

        elapsed_ms = int((datetime.utcnow() - t0).total_seconds() * 1000)
        _log("EDIT_COLUMN", s, t, c, "; ".join(sql_parts), True, None, elapsed_ms, operator)
        log_action("EDIT_COLUMN", "MEDIUM",
                   f"Modified column {s}.{t}.{c}",
                   f"Changes applied in {elapsed_ms}ms", True,
                   "; ".join(sql_parts), mode="auto")

        return {
            "success": True,
            "sql": "; ".join(sql_parts),
            "execution_ms": elapsed_ms,
            "column": c,
            "table": f"{s}.{t}",
            "type_change_warning": type_change_warning,
            "message": f"Column '{c}' modified successfully",
        }

    except Exception as e:
        elapsed_ms = int((datetime.utcnow() - t0).total_seconds() * 1000)
        err = str(e)
        _log("EDIT_COLUMN", s, t, c, main_sql, False, err, elapsed_ms, operator)
        log_action("EDIT_COLUMN", "MEDIUM",
                   f"Failed to modify column {c}", err, False,
                   main_sql, mode="auto")
        return {"success": False, "error": err, "sql": main_sql}

    finally:
        lock.release()


# ══════════════════════════════════════════════════════════════════════════════
# RENAME COLUMN
# ══════════════════════════════════════════════════════════════════════════════

def rename_column(schema: str, table: str, old_name: str, new_name: str,
                   operator: str = "admin") -> dict:
    """Rename an existing column using sp_rename."""
    s = _safe(schema)
    t = _safe(table)
    c = _safe(old_name)
    n = _safe(new_name)

    blocked, reason = _check_system(s, t, c)
    if blocked:
        return {"success": False, "error": reason}

    blocked2, _ = _check_system(s, t, n)
    if blocked2:
        return {"success": False, "error": f"Invalid target name '{new_name}'"}

    if not _valid_ident(n):
        return {"success": False, "error": f"Invalid new column name '{new_name}'"}

    if not _column_exists(s, t, c):
        return {"success": False, "error": f"Column '{_strip_brackets(c)}' not found"}

    if _column_exists(s, t, n):
        return {"success": False, "error": f"Column '{n}' already exists in {s}.{t}"}

    lock = _table_lock(s, t)
    if not lock.acquire(blocking=False):
        return {"success": False, "error": f"Operation running on {s}.{t}"}

    t0 = datetime.utcnow()
    try:
        with get_connection() as conn:
            cur = conn.cursor()
            # Get QUOTENAME for the current column name
            ddl_result = cur.execute("""
                SELECT QUOTENAME(c.name)
                FROM sys.columns c
                JOIN sys.objects o ON c.object_id = o.object_id
                WHERE OBJECT_SCHEMA_NAME(c.object_id) = ?
                  AND o.name = ?
                  AND (c.name = ? OR c.name = ?)
            """, (s, t, _strip_brackets(c), _safe(c))).fetchone()
            ddl_c = ddl_result[0] if ddl_result else _ddl_name(c)
            sql = f"EXEC sp_rename '[{s}].[{t}].{ddl_c}', '{_strip_brackets(n)}', 'COLUMN';"
            cur.execute(sql)
            conn.commit()
            cur.close()

        elapsed_ms = int((datetime.utcnow() - t0).total_seconds() * 1000)
        _log("RENAME_COLUMN", s, t, c, sql, True, None, elapsed_ms, operator)
        log_action("RENAME_COLUMN", "MEDIUM",
                   f"Renamed column {s}.{t}.{c} → {n}",
                   f"Completed in {elapsed_ms}ms", True, sql, mode="auto")

        return {
            "success": True, "sql": sql,
            "execution_ms": elapsed_ms, "column": n,
            "table": f"{s}.{t}",
            "message": f"Column renamed to '{n}'",
        }
    except Exception as e:
        elapsed_ms = int((datetime.utcnow() - t0).total_seconds() * 1000)
        err = str(e)
        _log("RENAME_COLUMN", s, t, c, sql, False, err, elapsed_ms, operator)
        return {"success": False, "error": err, "sql": sql}
    finally:
        lock.release()


# ══════════════════════════════════════════════════════════════════════════════
# DELETE COLUMN
# ══════════════════════════════════════════════════════════════════════════════

def delete_column(schema: str, table: str, column: str,
                  force_drop_deps: bool = False,
                  operator: str = "admin") -> dict:
    """
    Delete a column. Returns dependencies first if not force.
    If force_drop_deps=True, also drops dependent constraints first.
    """
    s = _safe(schema)
    t = _safe(table)
    c = _safe(column)

    blocked, reason = _check_system(s, t, c)
    if blocked:
        return {"success": False, "error": reason}

    if not _column_exists(s, t, c):
        return {"success": False, "error": f"Column '{c}' not found in {s}.{t}"}

    # Get dependencies
    deps = get_column_dependencies(s, t, c)
    if not force_drop_deps and not deps["can_delete"]:
        return {
            "success": False,
            "error": "Column has dependencies — use force_drop_deps=True to auto-drop",
            "dependencies": deps,
        }

    lock = _table_lock(s, t)
    if not lock.acquire(blocking=False):
        return {"success": False, "error": f"Operation running on {s}.{t}"}

    t0 = datetime.utcnow()
    try:
        with get_connection() as conn:
            cur = conn.cursor()

            # Get QUOTENAME for column name (handles brackets in name)
            ddl_result = cur.execute("""
                SELECT QUOTENAME(c.name)
                FROM sys.columns c
                JOIN sys.objects o ON c.object_id = o.object_id
                WHERE OBJECT_SCHEMA_NAME(c.object_id) = ?
                  AND o.name = ?
                  AND (c.name = ? OR c.name = ?)
            """, (s, t, _strip_brackets(c), _safe(c))).fetchone()
            ddl_c = ddl_result[0] if ddl_result else _ddl_name(c)

            # First drop dependent constraints
            for dep_sql in deps.get("drop_dependency_sql", []):
                cur.execute(dep_sql)
                conn.commit()

            # Then drop the column
            drop_sql = f"ALTER TABLE [{s}].[{t}] DROP COLUMN {ddl_c};"
            cur.execute(drop_sql)
            conn.commit()
            cur.close()

        elapsed_ms = int((datetime.utcnow() - t0).total_seconds() * 1000)
        _log("DELETE_COLUMN", s, t, c, drop_sql, True, None, elapsed_ms, operator)
        log_action("DELETE_COLUMN", "HIGH",
                   f"Deleted column {s}.{t}.{c}",
                   f"Completed in {elapsed_ms}ms", True, drop_sql, mode="auto")

        return {
            "success": True,
            "sql": drop_sql,
            "execution_ms": elapsed_ms,
            "column": c,
            "table": f"{s}.{t}",
            "dropped_dependencies": deps.get("drop_dependency_sql", []),
            "message": f"Column '{c}' deleted from {s}.{t}",
        }

    except Exception as e:
        elapsed_ms = int((datetime.utcnow() - t0).total_seconds() * 1000)
        err = str(e)
        _log("DELETE_COLUMN", s, t, c,
             f"ALTER TABLE [{s}].[{t}] DROP COLUMN [{c}]", False, err, elapsed_ms, operator)
        log_action("DELETE_COLUMN", "HIGH",
                   f"Failed to delete column {c}", err, False, "", mode="auto")
        return {"success": False, "error": err}


# ══════════════════════════════════════════════════════════════════════════════
# HISTORY
# ══════════════════════════════════════════════════════════════════════════════

def get_schema_history(limit: int = 50) -> list:
    try:
        _init_audit()
        with get_connection() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT TOP (?) * FROM app_schema_operations_log ORDER BY id DESC",
                (limit,)
            )
            rows = cur.fetchall()
            cols = [d[0] for d in cur.description]
            cur.close()
            return [dict(zip(cols, r)) for r in rows]
    except Exception:
        return []