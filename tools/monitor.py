"""
SQL Server Monitor Tool
=======================
Collects: slow queries, missing indexes, blocking, deadlocks,
          wait stats, unused indexes, DB sizes, tempdb pressure,
          data drops (DROP/TRUNCATE via default trace).

Performance: uses parallel query collection (ThreadPoolExecutor) to
run independent queries concurrently instead of sequentially.
"""

import pyodbc
from config import SLOW_QUERY_THRESHOLD_MS
from tools.db_pool import get_connection
from concurrent.futures import ThreadPoolExecutor, as_completed
import time as _time

# Global executor for parallel query collection
_query_executor = None

def _get_executor():
    global _query_executor
    if _query_executor is None:
        import os
        max_workers = int(os.getenv("SNAPSHOT_PARALLEL_QUERIES", "4"))
        _query_executor = ThreadPoolExecutor(max_workers=max_workers)
    return _query_executor


def _connect():
    # Use the shared connection pool -- never create ad-hoc connections
    return get_connection()


# -- Slow Queries -----------------------------------------------------------
SLOW_QUERIES_SQL = """
SELECT TOP 20
    qs.total_elapsed_time / qs.execution_count / 1000.0  AS avg_elapsed_ms,
    qs.total_worker_time  / qs.execution_count / 1000.0  AS avg_cpu_ms,
    qs.total_logical_reads/ qs.execution_count            AS avg_logical_reads,
    qs.execution_count,
    qs.total_elapsed_time / 1000000.0                     AS total_elapsed_sec,
    SUBSTRING(CAST(st.text AS NVARCHAR(MAX)),
        (qs.statement_start_offset/2)+1,
        ((CASE qs.statement_end_offset WHEN -1 THEN DATALENGTH(st.text)
          ELSE qs.statement_end_offset END - qs.statement_start_offset)/2)+1
    ) AS query_text,
    COALESCE(DB_NAME(st.dbid), '—') AS db_name,
    OBJECT_NAME(st.objectid, st.dbid) AS table_name,
    qs.last_execution_time,
    qs.plan_handle
FROM sys.dm_exec_query_stats qs
CROSS APPLY sys.dm_exec_sql_text(qs.sql_handle) st
WHERE qs.total_elapsed_time / qs.execution_count >= ?
ORDER BY qs.total_elapsed_time / qs.execution_count DESC
"""

# -- Missing Indexes --------------------------------------------------------
MISSING_INDEXES_SQL = """
SELECT TOP 20
    migs.avg_user_impact,
    migs.avg_total_user_cost,
    mid.statement          AS table_name,
    mid.equality_columns,
    mid.inequality_columns,
    mid.included_columns,
    migs.user_seeks,
    migs.user_scans,
    CAST(migs.avg_total_user_cost * migs.user_seeks / 1000.0 AS DECIMAL(18,2)) AS improvement_score,
    'CREATE NONCLUSTERED INDEX IX_'
        + REPLACE(REPLACE(REPLACE(mid.statement, '[', ''), ']', ''), '.', '_')
        + '_' + LEFT(REPLACE(NEWID(), '-', ''), 8)
        + ' ON ' + mid.statement
        + ' (' + ISNULL(mid.equality_columns, '')
        + CASE WHEN mid.equality_columns IS NOT NULL
                AND mid.inequality_columns IS NOT NULL THEN ', ' ELSE '' END
        + ISNULL(mid.inequality_columns, '') + ')'
        + CASE WHEN mid.included_columns IS NOT NULL
                THEN ' INCLUDE (' + mid.included_columns + ')' ELSE '' END
        AS create_index_sql
FROM sys.dm_db_missing_index_group_stats migs
JOIN sys.dm_db_missing_index_groups mig ON migs.group_handle = mig.index_group_handle
JOIN sys.dm_db_missing_index_details  mid ON mig.index_handle = mid.index_handle
WHERE mid.database_id = DB_ID()
ORDER BY migs.avg_total_user_cost * migs.user_seeks DESC
"""

# -- Blocking Sessions -------------------------------------------------------
BLOCKING_SQL = """
SELECT TOP 20
    blocked.session_id                  AS blocked_session,
    blocker.session_id                  AS blocking_session,
    blocked.status                      AS blocked_status,
    blocker.status                      AS blocker_status,
    blocked.command                     AS blocked_command,
    blocked.wait_time / 1000.0         AS wait_sec,
    blocked.wait_type                   AS wait_type,
    blocked.last_wait_type             AS last_wait_type,
    blocker.cpu_time                    AS blocker_cpu_ms,
    blocker.reads                       AS blocker_reads,
    blocker.writes                      AS blocker_writes
FROM sys.dm_exec_requests blocked
JOIN sys.dm_exec_requests blocker
    ON blocked.blocking_session_id = blocker.session_id
WHERE blocked.session_id > 50
  AND blocked.blocking_session_id > 0
  AND blocked.blocking_session_id <> blocked.session_id
  AND blocker.session_id IS NOT NULL
ORDER BY blocked.wait_time DESC
"""

# -- Wait Stats -------------------------------------------------------------
WAIT_STATS_SQL = """
WITH wa AS (
    SELECT
        wait_type,
        CAST(waiting_tasks_count AS BIGINT)      AS waiting_task_count,
        CAST(wait_time_ms AS BIGINT)             AS wait_time_ms,
        CAST(max_wait_time_ms AS BIGINT)        AS max_wait_time_ms,
        CAST(signal_wait_time_ms AS BIGINT)     AS signal_wait_time_ms
    FROM sys.dm_os_wait_stats
    WHERE wait_type NOT IN (
    'BROKER_EVENTHANDLER','BROKERInitialization','BROKER_RECEIVE_WAITFOR',
    'BROKER_TASK_STOP','BROKER_TO_FLUSH','BROKER_TRANSMITTER',
    'CHECKPOINT_QUEUE','CHECKPOINT', 'CHKPT', 'DBSTARTUP',
    'DIRTY_PAGE_POLL','DTC','DTC_ABORT_REQUEST','DTC_ABORTING',
    'DTC_BEGIN','DTC_COMMIT','DTC_RESOLVE','DTC_ROLLBACK','DUMPTRANSACTION',
    'EXCHANGE','EXTERNAL_SCAN', 'EXTERNAL_SCAN', 'FETCH',
    'FT_GHOST_CLEANUP','FT_IFTS_SCHEDULER','FT_IFTSHCJOB','FT_RESTART_CRAWL',
    'FT_RESUME_CRAWL','HADR_AG_MUTEX','HADR_FABRIC_CUT',
    'HADR_TASK_RESPONSE','HADR_TIMER_TASK','HADR_WORK_COMMAND',
    'KSOURCE_SHUTDOWN','LAZYWRITER_SLEEP','LOBCOLUMN_SEGMENT',
    'LOGMGR','LOGMGR_FLUSH','LOGMGR_RESERVE_APPEND','LOGMGR_UL_COMMIT',
    'MSSQLSERVER','MSQL_XP','MSSQLSERVER','NETWORKIO',
    'ONDEMAND_TASK_QUEUE','PARALLEL_REDO_WORK','PARALLEL_REDO_WAIT_TIMER',
    'PREEMPTIVE_ABR','PREEMPTIVE_AUDIT_ACCESS_CLOSING','PREEMPTIVE_AUDIT_ACCESS_SECLOG',
    'PREEMPTIVE_COMPLETION','PREEMPTIVE_SET_TRUNCATE_OPT','PREEMPTIVE_STARTRESOURCE',
    'PREEMPTIVE_XETASK','RAIL_ADvisor','REQUEST_DISPATCHER','REQUEST_EXECUTOR',
    'RESOURCE_GOVERNOR_IDLE','RESOURCE_QUEUE','RETRYFAULTTRANS',
    'SLEEP_ALERT','SLEEP_BRANCH','SLEEP_DBSTARTUP','SLEEP_DCOMSTARTUP',
    'SLEEP_MASTERDBREADY','SLEEP_MASTERMDREADY','SLEEP_MASTERUPGRADED',
    'SLEEP_MSDBSTARTUP','SLEEP_SYSTEMTASK','SLEEP_TEMPDBSTARTUP','SNI_HTTP_ACCEPT',
    'SP_SERVER_DIAGNOSTICS_SLEEP','SQLTRACE_BUFFER_FLUSH','SQLTRACE_INCREMENTAL_FLUSH_SLEEP',
    'WAIT_XTP_OFFLINE_CKPT_NEW_LOG','WAITFOR','XE_DISPATCHER_WAIT','XE_TIMER_EVENT',
    'BROKER_EVENTHANDLER','CHECKPOINT_QUEUE','DBMIRROR_EVENTS_QUEUE','SQLTRACE_WAIT_ENTRIES',
    'WAIT_XTP_OFFLINE_CKPT_NEW_LOG','XE_DISPATCHER_JOIN'
)
  AND wait_time_ms > 0
)
SELECT TOP 20
    wa.wait_type,
    wa.waiting_task_count,
    wa.wait_time_ms,
    wa.max_wait_time_ms,
    wa.signal_wait_time_ms,
    CAST(100.0 * wa.wait_time_ms /
        NULLIF(SUM(wa.wait_time_ms) OVER(), 0) AS DECIMAL(5,2)) AS pct_of_total
FROM wa
ORDER BY wa.wait_time_ms DESC
"""

# -- Unused Indexes ---------------------------------------------------------
UNUSED_INDEXES_SQL = """
SELECT TOP 20
    OBJECT_NAME(i.object_id)    AS table_name,
    i.name                     AS index_name,
    i.type_desc,
    ius.user_seeks  + ius.user_scans + ius.user_lookups AS total_reads,
    ius.user_updates                                     AS total_writes,
    ius.last_user_seek,
    ius.last_user_scan,
    'DROP INDEX ' + QUOTENAME(i.name) + ' ON ' + QUOTENAME(OBJECT_NAME(i.object_id)) AS drop_sql
FROM sys.indexes i
LEFT JOIN sys.dm_db_index_usage_stats ius
    ON i.object_id = ius.object_id
    AND i.index_id = ius.index_id
    AND ius.database_id = DB_ID()
WHERE i.type > 0
  AND i.is_primary_key = 0
  AND i.is_unique_constraint = 0
  AND OBJECTPROPERTY(i.object_id, 'IsUserTable') = 1
  AND (ius.user_seeks = 0 AND ius.user_scans = 0 AND ius.user_lookups = 0)
ORDER BY ius.user_updates DESC
"""

# -- Database Size ----------------------------------------------------------
DB_SIZE_SQL = """
SELECT
    DB_NAME()          AS database_name,
    type_desc,
    name               AS file_name,
    physical_name,
    CAST(size * 8.0 / 1024 AS DECIMAL(10,2))        AS size_mb,
    CAST(FILEPROPERTY(name,'SpaceUsed') * 8.0 / 1024 AS DECIMAL(10,2)) AS used_mb,
    CAST((size - FILEPROPERTY(name,'SpaceUsed')) * 8.0 / 1024 AS DECIMAL(10,2)) AS free_mb,
    CAST(100.0 * FILEPROPERTY(name,'SpaceUsed') / NULLIF(size,0) AS DECIMAL(5,2)) AS used_pct
FROM sys.database_files
ORDER BY type_desc, size DESC
"""

# -- Index Fragmentation ---------------------------------------------------
INDEX_FRAG_SQL = """
SELECT TOP 30
    OBJECT_NAME(ips.object_id) AS table_name,
    i.name                      AS index_name,
    i.type_desc                 AS index_type,
    ips.index_type_desc         AS index_type_desc,
    ips.avg_fragmentation_in_percent AS frag_pct,
    ips.page_count               AS page_count,
    ips.avg_page_space_used_in_percent AS page_density,
    CAST(ips.page_count * 8.0 / 1024 AS DECIMAL(10,2)) AS size_mb,
    'ALTER INDEX [' + i.name + '] ON [' + OBJECT_NAME(ips.object_id) + '] REBUILD' AS rebuild_sql,
    'ALTER INDEX [' + i.name + '] ON [' + OBJECT_NAME(ips.object_id) + '] REORGANIZE' AS reorganize_sql
FROM sys.dm_db_index_physical_stats(DB_ID(), NULL, NULL, NULL, 'LIMITED') ips
JOIN sys.indexes i ON ips.object_id = i.object_id AND ips.index_id = i.index_id
WHERE ips.avg_fragmentation_in_percent > 5
  AND ips.page_count > 128
ORDER BY ips.avg_fragmentation_in_percent DESC
"""

# -- Deadlocks --------------------------------------------------------------
DEADLOCKS_SQL = """
SELECT TOP 10
    COALESCE(deadlock.value('(event/@timestamp)[1]', 'datetime2'),
             deadlock.value('(@timestamp)[1]', 'datetime2')) AS event_time,
    deadlock.value('(event/data[@name="dbid"]/value)[1]', 'int') AS database_id,
    DB_NAME(deadlock.value('(event/data[@name="dbid"]/value)[1]', 'int')) AS database_name,
    deadlock.value('(event/data[@name="spid"]/value)[1]', 'int') AS spid,
    deadlock.value('(event/data[@name="lockMode"]/value)[1]', 'nvarchar(10)') AS lock_mode,
    deadlock.value('(event/data[@name="transactionname"]/value)[1]', 'nvarchar(50)') AS transaction_name,
    deadlock.value('(event/data[@name="clientapp"]/value)[1]', 'nvarchar(50)') AS client_app,
    deadlock.value('(event/data[@name="hostname"]/value)[1]', 'nvarchar(50)') AS hostname,
    deadlock.value('(event/data[@name="loginname"]/value)[1]', 'nvarchar(50)') AS login_name,
    CONVERT(xml, deadlock.value('(event/data[@name="xml"]/value)[1]', 'nvarchar(max)')) AS deadlock_graph
FROM (
    SELECT CONVERT(xml, target_data) AS deadlock_xml
    FROM sys.dm_xe_sessions s
    JOIN sys.dm_xe_session_targets t ON s.address = t.event_session_address
    WHERE t.target_name = 'ring_buffer'
      AND s.name = 'system_health'
) AS XEData
CROSS APPLY deadlock_xml.nodes('RingBufferTarget/event') AS XE(deadlock)
WHERE deadlock.value('(event/@name)[1]', 'nvarchar(100)') = 'xml_deadlock_report'
   OR deadlock.value('(@name)[1]', 'nvarchar(100)') = 'xml_deadlock_report'
ORDER BY event_time DESC
"""

# -- DDL Drop / Truncate Detection via Default Trace -----------------------
DROP_TRACE_SQL = """
SELECT TOP 20
    te.StartTime                AS eventtime,
    te.TextData                 AS textdata,
    te.HostName                 AS hostname,
    te.LoginName                AS loginname,
    te.SPID                     AS spid,
    te.EventClass,
    CASE te.EventClass
        WHEN 47  THEN 'OBJECT:DELETE'
        WHEN 164 THEN 'DDL_EVENT'
        WHEN 46  THEN 'OBJECT:RECMARKED_GONE'
        ELSE CAST(te.EventClass AS VARCHAR(10))
    END AS action_type,
    CASE
        WHEN te.TextData LIKE '%DROP DATABASE%'       THEN 'DROP_DATABASE'
        WHEN te.TextData LIKE '%DROP TABLE%'         THEN 'DROP_TABLE'
        WHEN te.TextData LIKE '%DROP PROCEDURE%'    THEN 'DROP_PROCEDURE'
        WHEN te.TextData LIKE '%DROP FUNCTION%'      THEN 'DROP_FUNCTION'
        WHEN te.TextData LIKE '%DROP VIEW%'          THEN 'DROP_VIEW'
        WHEN te.TextData LIKE '%DROP INDEX%'         THEN 'DROP_INDEX'
        WHEN te.TextData LIKE '%TRUNCATE TABLE%'     THEN 'TRUNCATE_TABLE'
        WHEN te.TextData LIKE '%ALTER TABLE%' AND te.TextData LIKE '%DROP%' THEN 'ALTER_TABLE_DROP'
        WHEN te.TextData LIKE '%DROP%'               THEN 'DROP_OTHER'
        ELSE 'DDL_OTHER'
    END AS drop_type,
    te.DatabaseName              AS database_name,
    te.ObjectID                  AS objectid,
    te.Duration / 1000.0        AS duration_ms
FROM fn_trace_gettable(
    CONVERT(VARCHAR(150), SERVERPROPERTY('ErrorLogFileName')), DEFAULT
) AS te
WHERE te.TextData IS NOT NULL
  AND (
    te.TextData LIKE '%DROP TABLE%'
    OR te.TextData LIKE '%TRUNCATE TABLE%'
    OR te.TextData LIKE '%DROP DATABASE%'
    OR te.TextData LIKE '%DROP PROCEDURE%'
    OR te.TextData LIKE '%DROP FUNCTION%'
    OR te.TextData LIKE '%DROP VIEW%'
    OR te.TextData LIKE '%DROP INDEX%'
    OR (te.TextData LIKE '%ALTER TABLE%' AND te.TextData LIKE '%DROP%')
  )
  AND te.StartTime > DATEADD(hour, -24, GETDATE())
ORDER BY te.StartTime DESC
"""


def _rows_to_dicts(cursor) -> list:
    cols = [col[0] for col in cursor.description]
    return [dict(zip(cols, row)) for row in cursor.fetchall()]


def _wait_insight(wt: str) -> dict:
    wt = str(wt or "")
    if wt in {"CXPACKET", "CXCONSUMER"}:
        return {
            "category": "parallelism",
            "root_cause": "Queries waiting for parallel threads to finish — often means skew in data distribution.",
            "action": "Check column statistics, consider OPTION (MAXDOP 1) as test, review index selectivity.",
            "severity": "medium",
            "is_background": False,
        }
    if wt in {"PAGEIOLATCH_SH", "PAGEIOLATCH_EX", "PAGEIOLATCH_UP"}:
        return {
            "category": "io",
            "root_cause": "Waiting for data pages to be read from disk into buffer pool.",
            "action": "Check disk latency (avg_read_stt_us, avg_write_stt_us), add missing indexes, increase buffer pool.",
            "severity": "high",
            "is_background": False,
        }
    if wt in {"LCK_M_U", "LCK_M_X", "LCK_M_IS", "LCK_M_IX", "LCK_M_S", "LCK_M_BU"}:
        return {
            "category": "locking",
            "root_cause": "Sessions blocked waiting to acquire locks — likely blocking chain.",
            "action": "Find lead blocker via sp_whoIsActive @blocked=1, kill if necessary, review isolation level.",
            "severity": "high",
            "is_background": False,
        }
    if wt.startswith("ASYNC_NETWORK_IO"):
        return {
            "category": "network",
            "root_cause": "SQL Server waiting for client to consume result set — client is slow.",
            "action": "Check client app, use SET NOCOUNT ON, consider cursor/FORWARD_ONLY STATIC.",
            "severity": "medium",
            "is_background": False,
        }
    if wt.startswith("SOS_SCHEDULER"):
        return {
            "category": "cpu",
            "root_cause": "Runnable threads waiting for CPU scheduler — high CPU load.",
            "action": "Check running query CPU time, identify top consumers, consider MAX_WORKER_THREADS.",
            "severity": "high",
            "is_background": False,
        }
    if wt in {"PAGELATCH_SH", "PAGELATCH_EX", "PAGELATCH_UP"}:
        return {
            "category": "latch",
            "root_cause": "In-memory page latch contention — often tempdb page allocation bitmap.",
            "action": "If tempdb: add tempdb data files (equal to CPU cores), check GAM/SGAM contention.",
            "severity": "medium",
            "is_background": False,
        }
    if wt in {"RESOURCE_SEMAPHORE_QUERY_COMPILE", "RESOURCE_SEMAPHORE"}:
        return {
            "category": "memory",
            "root_cause": "Queries waiting for memory grants or compilation slots.",
            "action": "Check plan cache pressure, clear compile plan for specific DB if needed.",
            "severity": "medium",
            "is_background": False,
        }
    if wt.startswith("WRITELOG"):
        return {
            "category": "log_io",
            "root_cause": "Transaction log write latency — disk or log file contention.",
            "action": "Move log to faster disk, increase log file size to avoid autogrow, check VLFs.",
            "severity": "high",
            "is_background": False,
        }
    if wt.startswith("OLEDB"):
        return {
            "category": "linked-server",
            "root_cause": "OLEDB provider waiting for remote query response.",
            "action": "Check linked server latency, consider OPENQUERY vs distributed join, increase query timeout.",
            "severity": "medium",
            "is_background": False,
        }
    if wt in {"QDS_PENDING_TASKS", "QDS_CAPTURE_INIT", "QDS_SHUTDOWN_QUEUE"}:
        return {
            "category": "background",
            "root_cause": "Query Data Store internal housekeeping tasks.",
            "action": "Observe only. Not actionable unless sustained.",
            "severity": "low",
            "is_background": True,
        }
    if wt.startswith("QDS_") or wt in {"DIRTY_PAGE_POLL", "LAZYWRITER_SLEEP"} or wt.startswith("SLEEP_"):
        return {
            "category": "background",
            "root_cause": "Background maintenance task — not directly impacting user queries.",
            "action": "Monitor only. Investigate further only if correlated with real slowness.",
            "severity": "low",
            "is_background": True,
        }
    return {
        "category": "other",
        "root_cause": "General wait type requires further investigation with query correlation.",
        "action": "Identify correlated slow queries before deciding on remediation.",
        "severity": "medium",
        "is_background": False,
    }


def _enrich_wait_stats(wait_rows: list) -> list:
    enriched = []
    for w in wait_rows or []:
        row = dict(w)
        insight = _wait_insight(str(row.get("wait_type", "")))
        row.update(insight)
        enriched.append(row)
    return enriched


def _run_single_query(key: str, sql: str, params: list, timeout_sec: int = 30) -> tuple:
    """Execute a single query and return (key, rows_or_error)."""
    import sys, os
    result_rows = []
    error = None
    conn = None
    cursor = None
    try:
        conn = get_connection()
        cursor = conn.cursor()
        # Per-query timeout to prevent slow/hanging queries
        cursor.execute(f"SET LOCK_TIMEOUT {timeout_sec * 1000}")
        cursor.execute(sql, params)
        rows = _rows_to_dicts(cursor)
        for row in rows:
            for k, v in row.items():
                if hasattr(v, 'isoformat'):
                    row[k] = v.isoformat()
                elif v is None:
                    row[k] = None
                elif hasattr(v, '__str__') and not isinstance(v, (int, float, bool, str)):
                    row[k] = str(v)
        if key == "wait_stats":
            rows = _enrich_wait_stats(rows)
        result_rows = rows
    except Exception as e:
        error = f"{key}: {str(e)}"
    finally:
        try:
            if cursor:
                cursor.close()
        except Exception:
            pass
        try:
            if conn:
                conn.__exit__(None, None, None)  # return to pool, don't close
        except Exception:
            pass
    return key, result_rows, error


def collect_snapshot() -> dict:
    """Run all monitoring queries in parallel and return a unified snapshot dict."""
    result = {
        "slow_queries":       [],
        "missing_indexes":    [],
        "blocking_sessions":  [],
        "recent_deadlocks":   [],
        "wait_stats":         [],
        "unused_indexes":     [],
        "db_size_info":       [],
        "index_fragmentation": [],
        "data_drops":         [],
        "errors":             [],
    }

    queries = [
        ("slow_queries",        SLOW_QUERIES_SQL,    [SLOW_QUERY_THRESHOLD_MS]),
        ("missing_indexes",     MISSING_INDEXES_SQL, []),
        ("blocking_sessions",   BLOCKING_SQL,        []),
        ("wait_stats",          WAIT_STATS_SQL,       []),
        ("unused_indexes",      UNUSED_INDEXES_SQL,   []),
        ("db_size_info",        DB_SIZE_SQL,          []),
        ("index_fragmentation", INDEX_FRAG_SQL,       []),
        ("recent_deadlocks",    DEADLOCKS_SQL,        []),
        ("data_drops",          DROP_TRACE_SQL,       []),
    ]

    errors = []
    executor = _get_executor()
    futures = {}
    for key, sql, params in queries:
        future = executor.submit(_run_single_query, key, sql, params)
        futures[future] = key

    for future in as_completed(futures):
        key, rows, err = future.result()
        if err:
            errors.append(err)
        else:
            result[key] = rows

    result["errors"] = errors
    return result