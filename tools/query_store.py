"""
Query Store Integration
========================
Leverages SQL Server Query Store for zero-baseline regression detection.

Requires: SQL Server 2016+ with Query Store enabled on target DB.
Enable: ALTER DATABASE <db> SET QUERY_STORE = ON;

Queries:
- Top query regressions (elapsed_ms delta vs prior period)
- Parameter sniffing history per query
- Forced plan management
- Plan change history
- Query cost analysis
"""

from datetime import datetime, timedelta
from tools.db_pool import get_connection

# ── Helpers ───────────────────────────────────────────────────────────────────

def _rows_to_dicts(cursor) -> list:
    cols = [d[0] for d in cursor.description]
    return [dict(zip(cols, row)) for row in cursor.fetchall()]


def _clean_row(row: dict) -> dict:
    out = {}
    for k, v in row.items():
        if hasattr(v, "isoformat"):
            out[k] = v.isoformat()
        elif v is None:
            out[k] = None
        elif hasattr(v, "__str__") and not isinstance(v, (int, float, bool, str, bytes)):
            out[k] = str(v)
        else:
            out[k] = v
    return out


# ── 1. Query Store Status ────────────────────────────────────────────────────

QUERY_STORE_STATUS_SQL = """
SELECT
    actual_state_desc          AS qs_state,
    desired_state              AS qs_desired,
    current_storage_size_mb,
    max_storage_size_mb,
    readonly_reason,
    flush_interval_seconds,
    capture_mode_desc          AS capture_mode,
    wait_stats_capture_mode_desc AS wait_capture,
    actual_storage_size_mb
FROM sys.database_query_store_options qs
CROSS JOIN sys.databases d
WHERE d.database_id = DB_ID();
"""

# ── 2. Top Regressions (current vs prior period) ────────────────────────────

REGRESSIONS_SQL = """
WITH qs_current AS (
    SELECT
        qsq.query_id,
        qsq.query_text_id,
        ROUND(SUM(qsr.count_executions) * AVG(qsr.avg_duration) / 1000 / NULLIF(SUM(qsr.count_executions),0), 0) AS avg_duration_ms,
        SUM(qsr.count_executions) AS execution_count,
        SUM(qsr.count_executions * qsr.avg_duration) / NULLIF(SUM(qsr.count_executions),0) / 1000 AS avg_duration2_ms,
        AVG(qsr.avg_cpu_time) AS avg_cpu_us,
        AVG(qsr.avg_logical_io_reads) AS avg_logical_reads,
        AVG(qsr.avg_physical_io_reads) AS avg_physical_reads,
        qsqt.query_sql_text,
        qsp.plan_id
    FROM sys.query_store_query              qsq
    JOIN sys.query_store_query_text         qsqt ON qsq.query_text_id = qsqt.query_text_id
    JOIN sys.query_store_runtime_stats      qsr  ON qsq.query_id = qsr.query_id
    JOIN sys.query_store_plan               qsp  ON qsq.query_id = qsp.query_id
    WHERE qsr.runtime_stats_interval_id IN (
        SELECT TOP 2 runtime_stats_interval_id
        FROM sys.query_store_runtime_stats_interval
        ORDER BY end_time DESC
    )
    GROUP BY qsq.query_id, qsq.query_text_id, qsqt.query_sql_text, qsp.plan_id
),
qs_prior AS (
    SELECT
        qsq.query_id,
        ROUND(SUM(qsr.count_executions) * AVG(qsr.avg_duration) / 1000 / NULLIF(SUM(qsr.count_executions),0), 0) AS prior_avg_ms,
        SUM(qsr.count_executions) AS prior_exec_count
    FROM sys.query_store_query         qsq
    JOIN sys.query_store_runtime_stats  qsr  ON qsq.query_id = qsr.query_id
    WHERE qsr.runtime_stats_interval_id IN (
        SELECT TOP 2 runtime_stats_interval_id
        FROM sys.query_store_runtime_stats_interval
        ORDER BY end_time DESC
    )
    AND qsr.runtime_stats_interval_id NOT IN (
        SELECT TOP 1 runtime_stats_interval_id
        FROM sys.query_store_runtime_stats_interval
        ORDER BY end_time DESC
    )
    GROUP BY qsq.query_id
)
SELECT TOP 30
    c.query_id,
    c.execution_count,
    c.avg_duration2_ms               AS current_avg_ms,
    c.avg_cpu_us                     AS current_cpu_us,
    c.avg_logical_reads              AS current_logical_reads,
    c.avg_physical_reads             AS current_physical_reads,
    p.prior_avg_ms                   AS prior_avg_ms,
    p.prior_exec_count               AS prior_exec_count,
    CASE WHEN p.prior_avg_ms > 0
         THEN ROUND(100.0 * (c.avg_duration2_ms - p.prior_avg_ms) / p.prior_avg_ms, 1)
         ELSE NULL END               AS regression_pct,
    LEFT(c.query_sql_text, 200)       AS query_preview,
    c.plan_id                        AS current_plan_id,
    CASE WHEN c.avg_duration2_ms > 5000  THEN 'CRITICAL'
         WHEN c.avg_duration2_ms > 1000  THEN 'HIGH'
         WHEN c.avg_duration2_ms > 200   THEN 'MEDIUM'
         ELSE 'LOW' END               AS severity
FROM qs_current c
JOIN qs_prior p ON c.query_id = p.query_id
WHERE p.prior_avg_ms > 0
  AND c.avg_duration2_ms > p.prior_avg_ms * 1.5
ORDER BY regression_pct DESC;
"""

# ── 3. Forced Plans ─────────────────────────────────────────────────────────

FORCED_PLANS_SQL = """
SELECT TOP 20
    qsq.query_id,
    qsqt.query_sql_text,
    qsp.plan_id,
    qsp.is_forced,
    qsp.last_force_failure_reason_desc,
    qsp.force_failure_count,
    qsp.last_force_failure_date,
    qsp.use_count,
    qsp.query_plan,
    qsq.last_execution_time,
    qsp.avg_compile_duration_us / 1000.0  AS avg_compile_ms,
    qsp.avg_execution_time / 1000.0         AS avg_runtime_ms
FROM sys.query_store_query         qsq
JOIN sys.query_store_query_text    qsqt ON qsq.query_text_id = qsqt.query_text_id
JOIN sys.query_store_plan          qsp  ON qsq.query_id = qsp.query_id
WHERE qsp.is_forced = 1
ORDER BY qsp.use_count DESC;
"""

# ── 4. Parameter Sniffing History ─────────────────────────────────────────────

PARAM_SNIFFING_SQL = """
SELECT TOP 30
    qsq.query_id,
    qsqt.query_sql_text,
    qsp.plan_id,
    qsp.is_forced,
    qsp.avg_duration / 1000.0     AS avg_duration_ms,
    qsp.avg_cpu_time / 1000.0    AS avg_cpu_ms,
    qsp.avg_logical_io_reads      AS avg_logical_reads,
    qsp.avg_physical_io_reads     AS avg_physical_reads,
    qsp.execution_count,
    qsp.last_execution_time,
    qsp.plan_type_desc,
    CASE WHEN qsp.avg_duration / 1000.0 > qsqt.avg_duration / 1000.0 * 2
              THEN 'SNIFFED_WORSE'
         WHEN qsp.avg_duration / 1000.0 < qsqt.avg_duration / 1000.0 * 0.5
              THEN 'SNIFFED_BETTER'
         ELSE 'NORMAL' END        AS sniffing_status,
    qsp.query_plan
FROM sys.query_store_query qsq
JOIN sys.query_store_query_text qsqt ON qsq.query_text_id = qsqt.query_text_id
JOIN (
    SELECT query_id, MAX(runtime_stats_interval_id) AS max_interval
    FROM sys.query_store_runtime_stats
    GROUP BY query_id
    HAVING COUNT(*) > 1
) r ON qsq.query_id = r.query_id
JOIN sys.query_store_plan qsp ON qsq.query_id = qsp.query_id
WHERE qsp.is_forced = 0
ORDER BY qsp.avg_duration DESC;
"""

# ── 5. Plan Change History ────────────────────────────────────────────────────

PLAN_CHANGE_HISTORY_SQL = """
SELECT TOP 40
    qsq.query_id,
    LEFT(qsqt.query_sql_text, 200)           AS query_preview,
    qsp.plan_id,
    qsp.avg_duration / 1000.0                 AS avg_duration_ms,
    qsp.avg_cpu_time / 1000.0                 AS avg_cpu_ms,
    qsp.avg_logical_io_reads                   AS avg_logical_reads,
    qsp.execution_count,
    qsp.last_execution_time,
    qsp.is_forced,
    qsp.query_plan,
    qsrsi.start_time,
    qsrsi.end_time,
    DATEDIFF(MINUTE, qsrsi.start_time, qsrsi.end_time) AS interval_minutes
FROM sys.query_store_query         qsq
JOIN sys.query_store_query_text    qsqt ON qsq.query_text_id = qsqt.query_text_id
JOIN sys.query_store_plan          qsp  ON qsq.query_id = qsp.query_id
JOIN sys.query_store_runtime_stats_interval qsrsi
    ON qsp.runtime_stats_interval_id = qsrsi.runtime_stats_interval_id
WHERE qsqt.query_sql_text NOT LIKE '%query_store%'
ORDER BY qsrsi.end_time DESC;
"""

# ── 6. Top Resource Consumers ─────────────────────────────────────────────────

TOP_RESOURCE_SQL = """
SELECT TOP 30
    qsq.query_id,
    qsqt.query_sql_text,
    qsp.plan_id,
    SUM(qsr.count_executions)                  AS total_executions,
    SUM(qsr.count_executions * qsr.avg_duration) / NULLIF(SUM(qsr.count_executions),0) / 1000.0 AS avg_duration_ms,
    SUM(qsr.count_executions * qsr.avg_cpu_time) / NULLIF(SUM(qsr.count_executions),0) / 1000.0 AS avg_cpu_ms,
    SUM(qsr.count_executions * qsr.avg_logical_io_reads) / NULLIF(SUM(qsr.count_executions),0) AS avg_logical_reads,
    SUM(qsr.count_executions * qsr.avg_physical_io_reads) / NULLIF(SUM(qsr.count_executions),0) AS avg_physical_reads,
    SUM(qsr.count_executions * qsr.avg_rowcount) AS total_rows_returned,
    qsq.last_execution_time,
    qsp.query_plan
FROM sys.query_store_query         qsq
JOIN sys.query_store_query_text    qsqt ON qsq.query_text_id = qsqt.query_text_id
JOIN sys.query_store_runtime_stats qsr  ON qsq.query_id = qsr.query_id
JOIN sys.query_store_plan          qsp  ON qsq.query_id = qsp.query_id
WHERE qsr.runtime_stats_interval_id IN (
    SELECT TOP 10 runtime_stats_interval_id
    FROM sys.query_store_runtime_stats_interval
    ORDER BY end_time DESC
)
GROUP BY qsq.query_id, qsqt.query_sql_text, qsp.plan_id,
         qsq.last_execution_time, qsp.query_plan
ORDER BY avg_logical_reads * total_executions DESC;
"""

# ── 7. Wait Stats per Query (via Query Store) ─────────────────────────────────

QS_WAIT_STATS_SQL = """
SELECT TOP 20
    qsq.query_id,
    qsqt.query_sql_text,
    wsi.wait_category_desc,
    wsi.total_query_wait_time_ms / 1000.0           AS total_wait_sec,
    wsi.avg_query_wait_time_ms   / 1000.0            AS avg_wait_ms,
    wsi.wait_time_bucket_desc,
    wsi.total_query_wait_time_ms * 1.0 / NULLIF(
        (SELECT SUM(total_query_wait_time_ms)
         FROM sys.query_store_wait_stats wsi2), 0) * 100 AS wait_pct
FROM sys.query_store_query        qsq
JOIN sys.query_store_query_text   qsqt ON qsq.query_text_id = qsqt.query_text_id
JOIN sys.query_store_wait_stats   wsi  ON qsq.query_id = wsi.query_id
ORDER BY wsi.total_query_wait_time_ms DESC;
"""


def _collect(sql: str, params: list = None) -> list:
    try:
        with get_connection() as conn:
            cur = conn.cursor()
            cur.execute(sql, params or [])
            return [_clean_row(dict(zip([d[0] for d in cur.description], r)))
                    for r in cur.fetchall()]
    except Exception as e:
        return [{"error": str(e)}]


def collect_qs_status() -> dict:
    rows = _collect(QUERY_STORE_STATUS_SQL)
    if rows and "error" not in rows:
        r = rows[0]
        qs_state = r.get("qs_state", "UNKNOWN")
        return {
            "query_store_enabled": qs_state == "ON",
            "current_size_mb":     r.get("current_storage_size_mb", 0),
            "max_size_mb":         r.get("max_storage_size_mb", 0),
            "capture_mode":       r.get("capture_mode", "UNKNOWN"),
            "wait_capture":        r.get("wait_capture", "UNKNOWN"),
            "readonly_reason":     r.get("readonly_reason", ""),
            "status":              rows[0],
        }
    return {"query_store_enabled": False, "error": rows[0].get("error") if rows else "unknown"}


def collect_regressions() -> dict:
    rows = _collect(REGRESSIONS_SQL)
    if not rows:
        return {"regressions": [], "message": "No regressions or Query Store not enabled"}
    for r in rows:
        if "error" not in r:
            r["regression_pct"] = float(r.get("regression_pct") or 0)
            r["current_avg_ms"] = float(r.get("current_avg_ms") or 0)
    return {"regressions": rows, "total": len(rows)}


def collect_forced_plans() -> dict:
    rows = _collect(FORCED_PLANS_SQL)
    return {"forced_plans": rows, "total": len(rows)}


def collect_param_sniffing() -> dict:
    rows = _collect(PARAM_SNIFFING_SQL)
    sniffing = [r for r in rows if r.get("sniffing_status") != "NORMAL"] if rows and "error" not in rows[0] else rows
    return {"queries": rows, "sniffing_issues": sniffing, "total": len(rows)}


def collect_plan_changes() -> dict:
    rows = _collect(PLAN_CHANGE_HISTORY_SQL)
    return {"plan_changes": rows, "total": len(rows)}


def collect_top_resource() -> dict:
    rows = _collect(TOP_RESOURCE_SQL)
    return {"top_queries": rows, "total": len(rows)}


def collect_wait_stats_qs() -> dict:
    rows = _collect(QS_WAIT_STATS_SQL)
    return {"wait_stats": rows, "total": len(rows)}


def force_plan(query_id: int, plan_id: int) -> dict:
    """Force a specific plan for a query (requires auto mode)."""
    try:
        with get_connection() as conn:
            cur = conn.cursor()
            cur.execute(
                "EXEC sp_query_store_force_plan @query_id = ?, @plan_id = ?",
                (query_id, plan_id)
            )
            cur.close()
            return {"success": True, "query_id": query_id, "plan_id": plan_id}
    except Exception as e:
        return {"success": False, "error": str(e)}


def unforce_plan(query_id: int) -> dict:
    """Remove forced plan from a query."""
    try:
        with get_connection() as conn:
            cur = conn.cursor()
            cur.execute(
                "EXEC sp_query_store_remove_plan @plan_id = ?",
                (plan_id,)
            )
            cur.close()
            return {"success": True, "query_id": query_id}
    except Exception as e:
        return {"success": False, "error": str(e)}


def get_query_plans(query_id: int) -> dict:
    sql = """
    SELECT
        qsp.plan_id,
        qsp.query_plan,
        qsp.avg_duration / 1000.0          AS avg_duration_ms,
        qsp.avg_cpu_time / 1000.0           AS avg_cpu_ms,
        qsp.avg_logical_io_reads            AS avg_logical_reads,
        qsp.execution_count,
        qsp.is_forced,
        qsp.last_force_failure_reason_desc AS force_failure,
        qsp.use_count
    FROM sys.query_store_plan qsp
    WHERE qsp.query_id = ?
    ORDER BY qsp.last_execution_time DESC;
    """
    return {"plans": _collect(sql, [query_id])}


def collect_full_qs_snapshot() -> dict:
    """One-shot collection of all Query Store data."""
    return {
        "query_store_status": collect_qs_status(),
        "regressions":        collect_regressions(),
        "forced_plans":      collect_forced_plans(),
        "param_sniffing":    collect_param_sniffing(),
        "plan_changes":      collect_plan_changes(),
        "top_queries":       collect_top_resource(),
        "wait_stats":        collect_wait_stats_qs(),
        "collected_at":      datetime.utcnow().isoformat(),
    }