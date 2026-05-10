"""PROCESS_LIST // LIVE — Real-time active sessions via DMVs."""

import pyodbc
from tools.db_pool import get_connection

PROCESS_LIST_SQL = """
SELECT TOP 60
    s.session_id                          AS session_id,
    s.login_name                          AS login_name,
    s.host_name                           AS host_name,
    s.program_name                        AS program_name,
    s.status                             AS session_status,
    s.cpu_time                            AS cpu_time_ms,
    s.memory_usage * 8 / 1024.0           AS memory_mb,
    s.reads                               AS total_reads,
    s.writes                              AS total_writes,
    s.logical_reads                       AS total_logical_reads,
    s.total_elapsed_time / 1000.0         AS total_elapsed_ms,
    s.total_scheduled_time / 1000.0       AS total_scheduled_ms,
    s.total_elapsed_time / 1000.0
        / NULLIF(s.cpu_time, 0)          AS elapsed_per_cpu_ratio,
    s.row_count                           AS rows_returned,
    s.open_transaction_count              AS open_transactions,
    DB_NAME(r.database_id)               AS db_name,
    r.status                             AS request_status,
    r.command                            AS command,
    r.wait_type                          AS wait_type,
    r.wait_time / 1000.0                  AS wait_sec,
    r.blocking_session_id                AS blocking_session_id,
    r.granted_query_memory_pages * 8 / 1024.0 AS granted_memory_mb,
    r.cpu_time                            AS request_cpu_ms,
    r.logical_reads                       AS request_logical_reads,
    r.row_count                           AS request_rows,
    r.percent_complete                   AS percent_complete,
    r.start_time                         AS start_time,
    r.last_request_start_time            AS last_request_start,
    r.last_request_end_time              AS last_request_end,
    SUBSTRING(
        st.text,
        (r.statement_start_offset / 2) + 1,
        CASE r.statement_end_offset
            WHEN -1 THEN DATALENGTH(st.text)
            ELSE r.statement_end_offset - r.statement_start_offset
        END / 2 + 1
    )                                     AS sql_text,
    st.text                              AS batch_text,
    s.login_time                         AS login_time,
    s.last_request_start_time            AS last_req_start,
    s.is_user_process                    AS is_user_process,
    CASE WHEN r.blocking_session_id > 0 THEN 1 ELSE 0 END AS is_blocked
FROM sys.dm_exec_sessions s
LEFT JOIN sys.dm_exec_requests r
    ON s.session_id = r.session_id
OUTER APPLY sys.dm_exec_sql_text(r.sql_handle) st
WHERE s.is_user_process = 1
  AND s.session_id > 50
ORDER BY
    CASE WHEN r.blocking_session_id > 0 THEN 0 ELSE 1 END,
    r.cpu_time DESC,
    s.cpu_time DESC
"""

MINIMAL_PROCESS_SQL = """
SELECT TOP 60
    s.session_id                          AS session_id,
    s.login_name                          AS login_name,
    s.host_name                           AS host_name,
    s.program_name                        AS program_name,
    s.status                             AS session_status,
    s.cpu_time                            AS cpu_time_ms,
    s.memory_usage * 8 / 1024.0           AS memory_mb,
    s.reads                               AS total_reads,
    s.writes                              AS total_writes,
    s.logical_reads                       AS total_logical_reads,
    s.total_elapsed_time / 1000.0         AS total_elapsed_ms,
    s.row_count                           AS rows_returned,
    s.open_transaction_count              AS open_transactions,
    DB_NAME(r.database_id)               AS db_name,
    r.status                             AS request_status,
    r.command                            AS command,
    r.wait_type                          AS wait_type,
    r.wait_time / 1000.0                 AS wait_sec,
    r.blocking_session_id                AS blocking_session_id,
    r.cpu_time                            AS request_cpu_ms,
    r.logical_reads                       AS request_logical_reads,
    r.row_count                           AS request_rows,
    r.percent_complete                   AS percent_complete,
    r.start_time                         AS start_time,
    SUBSTRING(
        st.text,
        (r.statement_start_offset / 2) + 1,
        CASE r.statement_end_offset
            WHEN -1 THEN DATALENGTH(st.text)
            ELSE r.statement_end_offset - r.statement_start_offset
        END / 2 + 1
    )                                     AS sql_text,
    s.login_time                         AS login_time,
    s.is_user_process                    AS is_user_process,
    CASE WHEN r.blocking_session_id > 0 THEN 1 ELSE 0 END AS is_blocked
FROM sys.dm_exec_sessions s
LEFT JOIN sys.dm_exec_requests r
    ON s.session_id = r.session_id
OUTER APPLY sys.dm_exec_sql_text(r.sql_handle) st
WHERE s.is_user_process = 1
  AND s.session_id > 50
ORDER BY
    CASE WHEN r.blocking_session_id > 0 THEN 0 ELSE 1 END,
    s.cpu_time DESC
"""


def _rows_to_dicts(cursor) -> list:
    cols = [col[0] for col in cursor.description]
    return [dict(zip(cols, row)) for row in cursor.fetchall()]


def _coerce_row(row: dict) -> dict:
    """Normalise pyodbc scalar types for JSON serialisation."""
    for k, v in row.items():
        if hasattr(v, "isoformat"):
            row[k] = v.isoformat()
        elif v is None:
            row[k] = None
        elif hasattr(v, "__str__") and not isinstance(v, (int, float, bool, str)):
            row[k] = str(v)
    return row


def collect_process_list(minimal: bool = False) -> dict:
    """
    Return real-time active session/process list from SQL Server DMVs.

    minimal=True  — faster query, no granted_memory / elapsed_per_cpu_ratio
    minimal=False — richer columns (default)
    """
    sql = MINIMAL_PROCESS_SQL if minimal else PROCESS_LIST_SQL
    result = {
        "processes":    [],
        "summary":      {},
        "errors":        [],
        "collected_at": None,
    }

    import datetime as dt
    from tools.db_pool import get_connection

    try:
        with get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(sql)
            rows = _rows_to_dicts(cursor)
            rows = [_coerce_row(r) for r in rows]

            # Build summary counts
            total        = len(rows)
            blocked      = sum(1 for r in rows if r.get("is_blocked"))
            running      = sum(1 for r in rows if str(r.get("request_status", "")).lower() in {"running", "runnable"})
            sleeping     = sum(1 for r in rows if str(r.get("session_status", "")).lower() == "sleeping")
            active_queries = sum(1 for r in rows if r.get("sql_text"))

            result["processes"]    = rows
            result["summary"] = {
                "total_sessions":     total,
                "blocked_sessions":   blocked,
                "running_requests":   running,
                "sleeping_sessions":  sleeping,
                "active_queries":     active_queries,
            }
            result["collected_at"] = dt.datetime.utcnow().isoformat() + "Z"
            cursor.close()

    except Exception as e:
        result["errors"].append(str(e))

    return result


def collect_process_list_summary() -> dict:
    """Ultra-lightweight summary for high-frequency polling (no SQL text)."""
    SQL = """
SELECT TOP 20
    s.session_id,
    s.login_name,
    s.host_name,
    s.program_name,
    s.status                            AS session_status,
    s.cpu_time                          AS cpu_time_ms,
    s.memory_usage * 8 / 1024.0         AS memory_mb,
    s.reads                             AS total_reads,
    s.writes                            AS total_writes,
    r.status                            AS request_status,
    r.command                           AS command,
    r.wait_type                         AS wait_type,
    r.wait_time / 1000.0               AS wait_sec,
    r.blocking_session_id               AS blocking_session_id,
    r.cpu_time                          AS request_cpu_ms,
    r.logical_reads                     AS request_logical_reads,
    r.row_count                         AS request_rows,
    r.start_time                        AS start_time,
    CASE WHEN r.blocking_session_id > 0 THEN 1 ELSE 0 END AS is_blocked
FROM sys.dm_exec_sessions s
LEFT JOIN sys.dm_exec_requests r ON s.session_id = r.session_id
WHERE s.is_user_process = 1
  AND s.session_id > 50
  AND (r.status IS NOT NULL OR s.status = 'sleeping')
ORDER BY
    CASE WHEN r.blocking_session_id > 0 THEN 0 ELSE 1 END,
    s.cpu_time DESC
"""
    result = {"processes": [], "summary": {}, "errors": [], "collected_at": None}
    import datetime as dt

    try:
        with get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(SQL)
            rows = _rows_to_dicts(cursor)
            rows = [_coerce_row(r) for r in rows]
            result["processes"]    = rows
            result["summary"] = {
                "total_sessions":   len(rows),
                "blocked_sessions": sum(1 for r in rows if r.get("is_blocked")),
            }
            result["collected_at"] = dt.datetime.utcnow().isoformat() + "Z"
            cursor.close()
    except Exception as e:
        result["errors"].append(str(e))

    return result