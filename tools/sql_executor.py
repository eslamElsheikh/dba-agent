"""
SQL Executor Tool
=================
Executes SQL queries with safety checks based on config.AGENT_MODE.
Modes: observe (SELECT only) | suggest (no execution) | auto (restricted DDL)
"""

import re
import pyodbc
from datetime import datetime
import config
from tools.db_pool import get_connection


SAFE_COMMANDS = {"SELECT", "WITH", "EXEC", "EXECUTE", "PRINT"}
DDL_COMMANDS  = {"CREATE", "ALTER", "DROP", "TRUNCATE"}
DML_COMMANDS  = {"INSERT", "UPDATE", "DELETE", "MERGE"}
DANGER_CMDS   = {"DROP DATABASE", "DROP SERVER", "SHUTDOWN", "KILL"}


def _classify(sql: str) -> str:
    sql_upper = sql.strip().upper()
    for d in DANGER_CMDS:
        if sql_upper.startswith(d):
            return "DANGER"
    first_word = sql_upper.split()[0] if sql_upper.split() else ""
    if first_word in SAFE_COMMANDS:
        return "READ"
    if first_word in DDL_COMMANDS:
        return "DDL"
    if first_word in DML_COMMANDS:
        return "DML"
    return "UNKNOWN"


def execute_query(sql: str, params: list = None, max_rows: int = 500, bypass_policy: bool = False) -> dict:
    """
    Execute a SQL query respecting the current config.AGENT_MODE.

    SELECT queries: ALWAYS allowed in all modes (observe / suggest / auto).

    Non-SELECT queries:
      - OBSERVE  → always blocked
      - SUGGEST  → blocked unless bypass_policy=True (used by execute-action endpoint)
      - AUTO     → allowed (caller is responsible for policy check upstream)

    Returns: {success, rows, columns, row_count, execution_ms, blocked_reason, classification}
    """
    classification = _classify(sql)

    # ── DANGER: permanently block in all modes ──────────────────────────────
    if classification == "DANGER":
        return {
            "success":         False,
            "blocked_reason":  "🔴 DANGER: This command is permanently blocked.",
            "sql":             sql,
            "classification":  "DANGER",
        }

    # ── SELECT: always allowed in all modes ───────────────────────────────────
    if classification == "READ":
        pass  # fall through to execution

    # ── OBSERVE: only SELECT allowed ──────────────────────────────────────────
    elif config.AGENT_MODE == "observe":
        return {
            "success":         False,
            "blocked_reason":  f"🔵 OBSERVE mode: Only SELECT allowed. Got: {classification}",
            "sql":             sql,
            "classification":  classification,
        }

    # ── SUGGEST: non-SELECT blocked unless bypass_policy (execute-action) ───
    elif config.AGENT_MODE == "suggest":
        if not bypass_policy:
            return {
                "success":              False,
                "blocked_reason":       "🟡 SUGGEST mode: Query not executed — approval required.",
                "sql":                  sql,
                "classification":       classification,
                "requires_confirmation": True,
            }
        # bypass_policy=True → caller (execute-action endpoint) took responsibility

    # ── AUTO: proceed to execution (caller is responsible for policy check) ──
    t0 = datetime.utcnow()
    try:
        with get_connection() as conn:
            cursor = conn.cursor()

            if params:
                cursor.execute(sql, params)
            else:
                cursor.execute(sql)

            rows    = []
            columns = []

            if cursor.description:
                columns = [d[0] for d in cursor.description]
                fetched = cursor.fetchmany(max_rows)
                for row in fetched:
                    clean = []
                    for v in row:
                        if hasattr(v, 'isoformat'):
                            clean.append(v.isoformat())
                        elif hasattr(v, '__str__') and not isinstance(v, (int, float, bool, str)):
                            clean.append(str(v))
                        else:
                            clean.append(v)
                    rows.append(dict(zip(columns, clean)))
            else:
                conn.commit()

            cursor.close()

        elapsed_ms = (datetime.utcnow() - t0).total_seconds() * 1000
        return {
            "success":      True,
            "rows":         rows,
            "columns":      columns,
            "row_count":    len(rows),
            "execution_ms": round(elapsed_ms, 2),
            "classification": classification,
        }

    except Exception as e:
        elapsed_ms = (datetime.utcnow() - t0).total_seconds() * 1000
        return {
            "success":      False,
            "error":        str(e),
            "execution_ms": round(elapsed_ms, 2),
            "classification": classification,
        }


def explain_query(sql: str) -> dict:
    """Get estimated execution plan for a query."""
    try:
        with get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SET SHOWPLAN_XML ON")
            cursor.execute(sql)
            plan_rows = cursor.fetchall()
            cursor.execute("SET SHOWPLAN_XML OFF")
            plan_xml = "\n".join([str(r[0]) for r in plan_rows if r[0]])
            cursor.close()
            return {"success": True, "plan_xml": plan_xml}
    except Exception as e:
        return {"success": False, "error": str(e)}


def test_connection() -> dict:
    """Quick connectivity check — uses existing pool connection when available."""
    try:
        from tools.db_pool import get_connection, pool_status
        with get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT @@VERSION, @@SERVERNAME, DB_NAME(), GETDATE()")
            row = cursor.fetchone()
            cursor.close()
            ps = pool_status()
            return {
                "connected":   True,
                "version":     str(row[0])[:120],
                "server_name": str(row[1]),
                "database":    str(row[2]),
                "server_time": str(row[3]),
                "pool":        ps,
            }
    except Exception as e:
        return {"connected": False, "error": str(e)}
