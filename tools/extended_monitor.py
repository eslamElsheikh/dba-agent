"""
Extended SQL Server Monitoring
=================================
Additional DMVs to complement monitor.py.
Collected separately to avoid slowing the main 30s snapshot cycle.
Includes: tempdb space, log backup stats, plan cache, memory grants,
batch req/sec, page life expectancy, buffer pool, autogrowth events,
and host-level (OS) CPU/RAM metrics via psutil.

Register in app.py by adding to collect_snapshot() or as a separate route.
"""

import pyodbc
import time
import psutil
from tools.db_pool import get_connection

# ── TempDB Space ───────────────────────────────────────────────────────────────
TEMPdb_SPACE_SQL = """
SELECT
    t.name              AS file_name,
    t.type_desc         AS file_type,
    CAST(t.size * 8.0 / 1024 AS DECIMAL(10,2))                AS size_mb,
    CAST(FILEPROPERTY(t.name,'SpaceUsed') * 8.0 / 1024 AS DECIMAL(10,2)) AS used_mb,
    CAST((t.size - FILEPROPERTY(t.name,'SpaceUsed')) * 8.0 / 1024 AS DECIMAL(10,2)) AS free_mb,
    CAST(100.0 * FILEPROPERTY(t.name,'SpaceUsed') / NULLIF(t.size,0) AS DECIMAL(5,2)) AS used_pct
FROM sys.database_files t
WHERE t.database_id = 2;
"""

# ── Plan Cache (top expensive plans) ─────────────────────────────────────────
PLAN_CACHE_SQL = """
SELECT TOP 15
    DB_NAME(ps.database_id)    AS db_name,
    ps.execution_count,
    ps.total_worker_time / 1000.0      AS total_cpu_ms,
    ps.total_elapsed_time / 1000.0    AS total_elapsed_ms,
    CAST(1.0 * ps.total_worker_time / NULLIF(ps.execution_count,0) / 1000.0 AS DECIMAL(18,2)) AS avg_cpu_ms,
    CAST(1.0 * ps.total_elapsed_time / NULLIF(ps.execution_count,0) / 1000.0 AS DECIMAL(18,2)) AS avg_elapsed_ms,
    ps.total_logical_reads,
    ps.total_physical_reads,
    ps.cacheobjtype,
    ps.objtype,
    SUBSTRING(st.text, (qs.statement_start_offset/2)+1,
        ((CASE qs.statement_end_offset WHEN -1 THEN DATALENGTH(st.text)
          ELSE qs.statement_end_offset END - qs.statement_start_offset)/2)+1
    ) AS query_text
FROM sys.dm_exec_query_stats ps
CROSS APPLY sys.dm_exec_sql_text(ps.sql_handle) st
CROSS APPLY sys.dm_exec_query_plan(ps.plan_handle) qp
WHERE ps.execution_count > 5
ORDER BY ps.total_worker_time DESC;
"""

# ── Memory Grants ───────────────────────────────────────────────────────────────
MEMORY_GRANTS_SQL = """
SELECT TOP 20
    session_id,
    request_id,
    dop,
    requested_memory_kb  / 1024.0    AS requested_memory_mb,
    granted_memory_kb    / 1024.0    AS granted_memory_mb,
    required_memory_kb   / 1024.0    AS required_memory_mb,
    max_used_memory_kb   / 1024.0    AS max_used_memory_mb,
    query_cost           AS estimated_cost,
    wait_time_ms         AS wait_ms,
    ideal_memory_kb      / 1024.0   AS ideal_memory_mb,
    is_small_query
FROM sys.dm_exec_query_memory_grants
WHERE granted_memory_kb > 0
ORDER BY granted_memory_kb DESC;
"""

# ── Buffer Pool / Page Life Expectancy ───────────────────────────────────────
BUFFER_POOL_SQL = """
SELECT
    CASE WHEN database_id = 32767 THEN 'ResourceDB'
         ELSE DB_NAME(database_id) END AS db_name,
    COUNT(*) * 8.0 / 1024               AS buffer_pool_mb,
    AVG(ISNULL(free_space_in_bytes, 0)) / 1024.0 AS avg_free_kb
FROM sys.dm_os_buffer_descriptors
GROUP BY database_id
ORDER BY buffer_pool_mb DESC;
"""

# ── Page Life Expectancy + Buffer Cache Hit Ratio ────────────��─────────────────
PAGE_LIFE_EXPECTANCY_SQL = """
SELECT
    object_name  AS counter_name,
    cntr_value   AS page_life_expectancy_sec,
    CASE WHEN i1.cntr_value > 0 THEN
        CAST(1.0 * (i1.cntr_value * i.cntr_value) / NULLIF(i1.cntr_value, 0) AS DECIMAL(10,2))
    ELSE NULL END AS buffer_cache_hit_ratio_pct
FROM sys.dm_os_performance_counters i
JOIN (
    SELECT cntr_value, counter_name
    FROM sys.dm_os_performance_counters
    WHERE counter_name = 'Page life expectancy'
) AS i1 ON 1=1
WHERE i.counter_name IN (
    'Page life expectancy',
    'Buffer cache hit ratio',
    'Batch Requests/sec',
    'SQL Compilations/sec',
    'SQL Re-Compilations/sec'
)
ORDER BY i.counter_name;
"""

# ── Batch Requests / sec ───────────────────────────────────────────────────────
BATCH_REQ_SQL = """
SELECT TOP 1
    cntr_value AS batch_requests_per_sec,
    CASE WHEN i1.cntr_value > 0 THEN
        CAST(1.0 * i.cntr_value / i1.cntr_value * 100 AS DECIMAL(10,2))
    ELSE NULL END AS buffer_cache_hit_ratio_pct
FROM sys.dm_os_performance_counters i
CROSS JOIN (
    SELECT cntr_value
    FROM sys.dm_os_performance_counters
    WHERE counter_name = 'Batch Requests/sec'
    AND object_name LIKE '%Batch Req/sec%'
) AS i1
WHERE i.counter_name IN (
    'SQL Compilations/sec',
    'SQL Re-Compilations/sec',
    'Buffer cache hit ratio'
);
"""

# ── Transaction Log Stats ───────────────────────────────────────────────────────
LOG_STATS_SQL = """
SELECT
    DB_NAME(database_id)                AS db_name,
    total_vlf_count,
    active_vlf_count,
    CAST(total_log_size_kb / 1024.0 / 1024.0 AS DECIMAL(10,2)) AS total_log_gb,
    CAST(active_log_size_kb / 1024.0 / 1024.0 AS DECIMAL(10,2)) AS active_log_gb,
    CAST(100.0 * active_log_size_kb / NULLIF(total_log_size_kb,0) AS DECIMAL(5,2)) AS active_log_pct,
    log_truncation_holdup_reason         AS trunc_holdup,
    last_log_backup_time
FROM sys.dm_db_log_info(DEFAULT);
"""

# ── Autogrowth / Autoshrink Events ───────────────────────────────────────────
AUTOGROWTH_SQL = """
SELECT TOP 20
    vlf.database_name,
    vlf.total_log_size_in_mb,
    vlf.active_log_size_in_mb,
    CAST(100.0 * vlf.active_log_size_in_mb / NULLIF(vlf.total_log_size_in_mb,0) AS DECIMAL(5,2)) AS active_log_pct,
    vlf.total_vlf_count,
    vlf.active_vlf_count,
    CASE WHEN mf.is_percent_growth = 1 THEN
        CAST(mf.growth AS DECIMAL(5,2))
    ELSE
        CAST(mf.growth * 8.0 / 1024 AS DECIMAL(10,2))
    END AS growth_mb,
    mf.is_percent_growth
FROM sys.dm_db_log_info(DEFAULT) vlf
JOIN sys.master_files mf ON mf.database_id = vlf.database_id AND mf.type = 1;
"""

# ── sys.dm_exec_query_memory_grants summary ──────────────────────────────────
MEMORY_GRANT_SUMMARY_SQL = """
SELECT
    COUNT(*)                              AS total_grants,
    SUM(granted_memory_kb) / 1024.0       AS total_granted_mb,
    SUM(requested_memory_kb) / 1024.0     AS total_requested_mb,
    AVG(granted_memory_kb / 1024.0)       AS avg_granted_mb,
    MAX(granted_memory_kb / 1024.0)       AS max_granted_mb,
    SUM(CASE WHEN wait_time_ms > 0 THEN 1 ELSE 0 END) AS waits_pending
FROM sys.dm_exec_query_memory_grants;
"""

# ── Active Sessions extended ──────────────────────────────────────────────────
ACTIVE_SESSIONS_EXTENDED_SQL = """
SELECT TOP 50
    s.session_id,
    s.login_name,
    s.host_name,
    s.program_name,
    s.status,
    s.cpu_time,
    s.memory_usage,
    s.reads + s.writes AS io_total,
    s.open_transaction_count,
    r.wait_type,
    r.wait_time AS wait_ms,
    DB_NAME(s.database_id) AS db_name,
    SUBSTRING(t.text, (r.statement_start_offset/2)+1,
        ((CASE r.statement_end_offset WHEN -1 THEN DATALENGTH(t.text)
          ELSE r.statement_end_offset END - r.statement_start_offset)/2)+1
    ) AS current_sql
FROM sys.dm_exec_sessions s
LEFT JOIN sys.dm_exec_requests r ON s.session_id = r.session_id
OUTER APPLY sys.dm_exec_sql_text(r.sql_handle) t
WHERE s.is_user_process = 1
ORDER BY s.cpu_time DESC;
"""


def _rows_to_dicts(cursor) -> list:
    cols = [d[0] for d in cursor.description]
    return [dict(zip(cols, row)) for row in cursor.fetchall()]


def _clean_row(row: dict) -> dict:
    """Convert non-serializable types."""
    out = {}
    for k, v in row.items():
        if hasattr(v, "isoformat"):
            out[k] = v.isoformat()
        elif v is None:
            out[k] = None
        elif hasattr(v, "__str__") and not isinstance(v, (int, float, bool, str)):
            out[k] = str(v)
        else:
            out[k] = v
    return out


def collect_extended_snapshot() -> dict:
    """
    Collect extended monitoring data.
    Run on a separate longer interval or on-demand via /api/capacity.
    """
    result = {
        "tempdb_space":            [],
        "plan_cache":              [],
        "memory_grants":           [],
        "memory_grant_summary":    {},
        "buffer_pool":             [],
        "page_life_expectancy":    [],
        "batch_requests":         [],
        "log_stats":              [],
        "autogrowth":              [],
        "active_sessions_extended": [],
        "errors":                 [],
    }

    try:
        with get_connection() as conn:
            cursor = conn.cursor()
            queries = [
                ("tempdb_space",             TEMPDB_SPACE_SQL,             []),
                ("plan_cache",               PLAN_CACHE_SQL,               []),
                ("memory_grants",            MEMORY_GRANTS_SQL,            []),
                ("memory_grant_summary",     MEMORY_GRANT_SUMMARY_SQL,     []),
                ("buffer_pool",              BUFFER_POOL_SQL,              []),
                ("page_life_expectancy",     PAGE_LIFE_EXPECTANCY_SQL,    []),
                ("batch_requests",           BATCH_REQ_SQL,                []),
                ("log_stats",                LOG_STATS_SQL,                []),
                ("autogrowth",               AUTOGROWTH_SQL,               []),
                ("active_sessions_extended", ACTIVE_SESSIONS_EXTENDED_SQL, []),
            ]

            for key, sql, params in queries:
                try:
                    cursor.execute(sql, params)
                    rows = _rows_to_dicts(cursor)
                    result[key] = [_clean_row(r) for r in rows]
                except Exception as e:
                    result["errors"].append(f"{key}: {str(e)}")

            cursor.close()

    except Exception as e:
        result["errors"].append(f"connection: {str(e)}")

    return result


def get_memory_pressure_summary() -> dict:
    """Quick memory pressure check — used by /ready endpoint."""
    try:
        with get_connection() as conn:
            cur = conn.cursor()
            cur.execute("""
                SELECT TOP 1
                    cntr_value AS page_life_sec,
                    (SELECT cntr_value FROM sys.dm_os_performance_counters
                     WHERE counter_name = 'Buffer cache hit ratio base') AS cache_hit_base
                FROM sys.dm_os_performance_counters
                WHERE counter_name LIKE '%Page life expectancy%'
            """)
            row = cur.fetchone()
            cur.close()
            if row:
                return {
                    "page_life_sec": row[0],
                    "status":       "ok" if row[0] and row[0] > 300 else "low",
                }
    except Exception:
        pass
    return {"status": "unknown", "page_life_sec": None}


def get_host_metrics() -> dict:
    """Collect OS-level CPU and RAM metrics via psutil.
    This reads the HOST machine metrics, not SQL Server metrics.
    Used by the RESOURCE card in the frontend HUD.
    """
    try:
        vm = psutil.virtual_memory()
        cpu = psutil.cpu_percent(interval=0.1)
        return {
            "cpu_percent":     round(cpu, 1),
            "memory_percent":  round(vm.percent, 1),
            "memory_total_gb": round(vm.total / (1024**3), 2),
            "memory_used_gb":  round(vm.used / (1024**3), 2),
            "memory_avail_gb": round(vm.available / (1024**3), 2),
        }
    except Exception:
        return {"cpu_percent": None, "memory_percent": None,
                "memory_total_gb": None, "memory_used_gb": None, "memory_avail_gb": None}