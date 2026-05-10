"""
Query Cost Attribution Engine
==============================
Estimates SQL Server resource cost per query in:
  - CPU milliseconds
  - Logical I/O units
  - Physical I/O units
  - Estimated execution cost (SQL Server cost model units)

Provides:
  - Top N most expensive queries by combined resource cost
  - Per-database cost summary
  - Daily/weekly cost trends
  - Business-hour cost breakdown

Config via .env:
  COST_CPU_WEIGHT=0.40      (relative weight for CPU in total score)
  COST_IO_WEIGHT=0.40       (relative weight for I/O in total score)
  COST_MEMORY_WEIGHT=0.20   (relative weight for memory grants)
  COST_BUSINESS_HOUR_START=8   (24h format)
  COST_BUSINESS_HOUR_END=18
  COST_BUSINESS_DAYS=1,2,3,4,5  (Mon-Fri)
"""

import os
from datetime import datetime, timedelta
from tools.db_pool import get_connection

_CPU_WEIGHT   = float(os.getenv("COST_CPU_WEIGHT",      "0.40"))
_IO_WEIGHT    = float(os.getenv("COST_IO_WEIGHT",       "0.40"))
_MEM_WEIGHT   = float(os.getenv("COST_MEMORY_WEIGHT",  "0.20"))
_BIZ_START    = int(os.getenv("COST_BUSINESS_HOUR_START", "8"))
_BIZ_END      = int(os.getenv("COST_BUSINESS_HOUR_END",   "18"))
_BIZ_DAYS     = {int(d) for d in os.getenv("COST_BUSINESS_DAYS", "1,2,3,4,5").split(",")}

# ── Helper ────────────────────────────────────────────────────────────────────

def _q(sql: str, params: list = None) -> list:
    try:
        with get_connection() as conn:
            cur = conn.cursor()
            cur.execute(sql, params or [])
            cols = [d[0] for d in cur.description]
            rows = []
            for r in cur.fetchall():
                row = {}
                for k, v in zip(cols, r):
                    row[k] = v.isoformat() if hasattr(v, "isoformat") else v
                rows.append(row)
            cur.close()
            return rows
    except Exception as e:
        return [{"error": str(e)}]


# ── SQL: Top N Most Expensive Queries ─────────────────────────────────────────

TOP_EXPENSIVE_SQL = """
WITH query_stats AS (
    SELECT TOP 100
        qs.query_id,
        OBJECT_NAME(qsq.object_id, qsq.database_id) AS parent_object,
        qsqt.query_sql_text,
        SUM(qsr.count_executions)                               AS execution_count,
        SUM(qsr.count_executions * qsr.avg_cpu_time) / NULLIF(SUM(qsr.count_executions),0) AS avg_cpu_us,
        SUM(qsr.count_executions * qsr.avg_duration) / NULLIF(SUM(qsr.count_executions),0) AS avg_duration_us,
        SUM(qsr.count_executions * qsr.avg_logical_io_reads) / NULLIF(SUM(qsr.count_executions),0) AS avg_logical_reads,
        SUM(qsr.count_executions * qsr.avg_physical_io_reads) / NULLIF(SUM(qsr.count_executions),0) AS avg_physical_reads,
        SUM(qsr.count_executions * qsr.avg_rowcount)             AS total_rows,
        SUM(qsr.avg_query_max_used_memory_grant_kb)            AS peak_memory_kb,
        qsq.last_execution_time
    FROM sys.query_store_query         qsq
    JOIN sys.query_store_query_text    qsqt ON qsq.query_text_id = qsqt.query_text_id
    JOIN sys.query_store_runtime_stats qsr  ON qsq.query_id = qsr.query_id
    WHERE qsqt.query_sql_text NOT LIKE '%query_store%'
    GROUP BY qs.query_id, qsq.query_id, qsqt.query_sql_text, qsqt.query_sql_text,
             OBJECT_NAME(qsq.object_id, qsq.database_id), qsq.last_execution_time
)
SELECT TOP 30
    q.query_id,
    q.parent_object,
    LEFT(q.query_sql_text, 200)                               AS query_preview,
    q.execution_count,
    ROUND(q.avg_cpu_us / 1000.0, 2)                          AS avg_cpu_ms,
    ROUND(q.avg_duration_us / 1000.0, 2)                     AS avg_elapsed_ms,
    ROUND(q.avg_logical_reads, 0)                             AS avg_logical_reads,
    ROUND(q.avg_physical_reads, 0)                             AS avg_physical_reads,
    q.total_rows,
    q.peak_memory_kb,
    q.last_execution_time,
    -- Combined cost score (normalized 0-100)
    ROUND(
        (_CPU_WEIGHT * (q.avg_cpu_us / 1000.0 / NULLIF((SELECT MAX(avg_cpu_us/1000.0) FROM query_stats),0)))
      + (_IO_WEIGHT * (q.avg_logical_reads / NULLIF((SELECT MAX(avg_logical_reads) FROM query_stats),0)))
      , 2
    ) AS cost_score,
    -- Total cost per day
    ROUND(
        q.execution_count * q.avg_cpu_us / 1000.0 / 1000.0
      + q.execution_count * q.avg_logical_reads * 0.00005
    , 4) AS estimated_daily_cost_units
FROM query_stats q
ORDER BY cost_score DESC, execution_count DESC;
""".replace("_CPU_WEIGHT", str(_CPU_WEIGHT)).replace("_IO_WEIGHT", str(_IO_WEIGHT))

# ── Fallback: DMF-based expensive queries ──────────────────────────────────────

DMF_EXPENSIVE_SQL = """
SELECT TOP 30
    SUBSTRING(st.text, (qs.statement_start_offset/2)+1,
        ((CASE qs.statement_end_offset WHEN -1 THEN DATALENGTH(st.text)
          ELSE qs.statement_end_offset END - qs.statement_start_offset)/2)+1
    ) AS query_text,
    DB_NAME(st.dbid)                AS db_name,
    qs.execution_count,
    CAST((qs.total_worker_time*1.0/NULLIF(qs.execution_count,0))/1000.0 AS DECIMAL(18,2)) AS avg_cpu_ms,
    CAST((qs.total_elapsed_time*1.0/NULLIF(qs.execution_count,0))/1000.0 AS DECIMAL(18,2)) AS avg_elapsed_ms,
    CAST(qs.total_logical_reads*1.0/NULLIF(qs.execution_count,0) AS DECIMAL(18,2)) AS avg_logical_reads,
    CAST(qs.total_physical_reads*1.0/NULLIF(qs.execution_count,0) AS DECIMAL(18,2)) AS avg_physical_reads,
    qs.total_logical_reads / NULLIF(qs.execution_count,0) * qs.execution_count AS total_logical_reads,
    qs.total_cpu_time / 1000000.0  AS total_cpu_sec,
    qs.total_elapsed_time / 1000000.0 AS total_elapsed_sec,
    qs.last_execution_time,
    -- Normalized cost score
    CAST(
        ((qs.total_cpu_time*1.0/1000.0 + qs.total_logical_reads*0.00005) /
         NULLIF((SELECT MAX(total_cpu_time/1000.0 + total_logical_reads*0.00005) FROM sys.dm_exec_query_stats),0)
        ) * 100
    AS DECIMAL(10,2)) AS cost_score,
    -- Estimated dollar cost (rough: $0.01 per 100k logical reads + $0.05 per CPU-second)
    CAST(
        qs.total_logical_reads * 0.00001
      + qs.total_cpu_time * 0.05 / 1000000.0
    AS DECIMAL(18,4)) AS estimated_dollar_cost
FROM sys.dm_exec_query_stats qs
CROSS APPLY sys.dm_exec_sql_text(qs.sql_handle) st
WHERE st.text NOT LIKE '%dm_exec%'
  AND st.text NOT LIKE '%sys.dm%'
ORDER BY (qs.total_cpu_time + qs.total_logical_reads * 0.5) DESC;
"""

# ── Per-Database Cost Summary ─────────────────────────────────────────────────

DB_COST_SQL = """
SELECT TOP 20
    DB_NAME(st.dbid)                        AS db_name,
    COUNT(DISTINCT qs.plan_id)               AS unique_plans,
    SUM(qs.execution_count)                 AS total_executions,
    CAST(SUM(qs.total_worker_time)*1.0/1000000.0 AS DECIMAL(18,2)) AS total_cpu_sec,
    CAST(SUM(qs.total_logical_reads) * 0.00005 AS DECIMAL(18,4))  AS estimated_cost_logical_reads,
    CAST(SUM(qs.total_worker_time)*1.0/1000000.0 * 0.05 AS DECIMAL(18,4)) AS estimated_cost_cpu,
    CAST(SUM(qs.total_logical_reads) * 0.00005 + SUM(qs.total_worker_time)*1.0/1000000.0 * 0.05 AS DECIMAL(18,4)) AS total_estimated_dollar_cost,
    CAST(AVG(qs.total_worker_time*1.0/NULLIF(qs.execution_count,1)/1000.0) AS DECIMAL(18,2)) AS avg_cpu_ms,
    CAST(AVG(qs.total_logical_reads*1.0/NULLIF(qs.execution_count,1)) AS DECIMAL(18,0)) AS avg_logical_reads
FROM sys.dm_exec_query_stats qs
CROSS APPLY sys.dm_exec_sql_text(qs.sql_handle) st
WHERE st.dbid IS NOT NULL
GROUP BY DB_NAME(st.dbid)
ORDER BY total_estimated_dollar_cost DESC;
"""

# ── Cost Trend (daily) ─────────────────────────────────────────────────────────

COST_TREND_SQL = """
SELECT TOP 30
    CAST(qs.last_execution_time AS DATE) AS stat_date,
    COUNT(DISTINCT qs.query_id)            AS distinct_queries,
    SUM(qs.execution_count)                AS total_executions,
    CAST(SUM(qs.total_worker_time)*1.0/1000000.0 AS DECIMAL(18,2)) AS total_cpu_sec,
    SUM(qs.total_logical_reads)            AS total_logical_reads,
    CAST(
        SUM(qs.total_logical_reads) * 0.00005
      + SUM(qs.total_worker_time)*1.0/1000000.0 * 0.05
    AS DECIMAL(18,4)) AS total_estimated_dollar_cost,
    CAST(AVG(qs.total_worker_time*1.0/NULLIF(qs.execution_count,1)/1000.0) AS DECIMAL(18,2)) AS avg_cpu_ms,
    CAST(AVG(qs.total_logical_reads*1.0/NULLIF(qs.execution_count,1)) AS DECIMAL(18,0)) AS avg_logical_reads
FROM sys.dm_exec_query_stats qs
WHERE qs.last_execution_time >= DATEADD(DAY, -30, GETDATE())
GROUP BY CAST(qs.last_execution_time AS DATE)
ORDER BY stat_date DESC;
"""

# ── Business Hours vs Off-Hours ────────────────────────────────────────────────

BIZ_VS_OFF_HOURS_SQL = """
SELECT TOP 30
    CASE WHEN DATEPART(HOUR, qs.last_execution_time) BETWEEN _BIZ_START AND _BIZ_END
              AND DATEPART(WEEKDAY, qs.last_execution_time) IN (_BIZ_DAYS_LIST)
         THEN 'BUSINESS_HOURS' ELSE 'OFF_HOURS' END AS period,
    COUNT(DISTINCT qs.query_id)                    AS distinct_queries,
    SUM(qs.execution_count)                        AS total_executions,
    CAST(SUM(qs.total_worker_time)*1.0/1000000.0 AS DECIMAL(18,2)) AS total_cpu_sec,
    CAST(SUM(qs.total_logical_reads) * 0.00005 AS DECIMAL(18,4)) AS estimated_cost
FROM sys.dm_exec_query_stats qs
WHERE qs.last_execution_time >= DATEADD(DAY, -7, GETDATE())
GROUP BY
    CASE WHEN DATEPART(HOUR, qs.last_execution_time) BETWEEN _BIZ_START AND _BIZ_END
              AND DATEPART(WEEKDAY, qs.last_execution_time) IN (_BIZ_DAYS_LIST)
         THEN 'BUSINESS_HOURS' ELSE 'OFF_HOURS' END
ORDER BY period;
""".replace("_BIZ_START", str(_BIZ_START)).replace(
    "_BIZ_END", str(_BIZ_END)).replace(
    "_BIZ_DAYS_LIST", ",".join(str(d) for d in _BIZ_DAYS))


def _clean(v):
    if hasattr(v, "isoformat"):
        return v.isoformat()
    elif v is None:
        return None
    return v


def get_top_expensive_queries(limit: int = 30) -> dict:
    rows = _q(TOP_EXPENSIVE_SQL.replace("{limit}", str(limit)))
    if rows and "error" in rows[0]:
        # Fallback to DMF if Query Store not enabled
        rows = _q(DMF_EXPENSIVE_SQL)
        return {"queries": rows, "source": "dm_exec_query_stats", "fallback": True}
    return {"queries": rows, "source": "query_store"}


def get_database_cost_summary() -> dict:
    rows = _q(DB_COST_SQL)
    total_cost = sum(float(r.get("total_estimated_dollar_cost") or 0) for r in rows)
    return {
        "databases":    rows,
        "total_cost_dollar": round(total_cost, 4),
        "cost_unit":   "estimated USD (logical_reads*0.00001 + cpu_sec*0.05)",
        "weights": {
            "cpu_weight":   _CPU_WEIGHT,
            "io_weight":    _IO_WEIGHT,
            "memory_weight": _MEM_WEIGHT,
        },
    }


def get_cost_trend(days: int = 30) -> dict:
    rows = _q(COST_TREND_SQL)
    if not rows or "error" in rows[0]:
        return {"trend": [], "message": "No data available"}

    # Calculate daily delta
    for i in range(1, len(rows)):
        prev = rows[i - 1]
        curr = rows[i]
        try:
            prev_cost = float(prev.get("total_estimated_dollar_cost") or 0)
            curr_cost = float(curr.get("total_estimated_dollar_cost") or 0)
            rows[i]["cost_delta"] = round(curr_cost - prev_cost, 4)
        except Exception:
            pass

    return {
        "trend":         rows,
        "period_days":   days,
        "cost_unit":     "estimated USD per day",
        "business_hours": {"start": _BIZ_START, "end": _BIZ_END, "days": sorted(_BIZ_DAYS)},
    }


def get_business_vs_offhours() -> dict:
    rows = _q(BIZ_VS_OFF_HOURS_SQL)
    result = {}
    for r in rows:
        if "error" not in r:
            result[r.get("period", "UNKNOWN")] = r
    return result


def estimate_query_cost(query_text: str) -> dict:
    """
    Estimate cost of a given query using SET SHOWPLAN_XML.
    """
    try:
        with get_connection() as conn:
            cur = conn.cursor()
            cur.execute("SET SHOWPLAN_XML ON")
            cur.execute(query_text)
            plan_rows = cur.fetchall()
            cur.execute("SET SHOWPLAN_XML OFF")
            plan_xml = "\n".join([str(r[0]) for r in plan_rows if r[0]])
            cur.close()
        return {
            "success":       True,
            "plan_xml":      plan_xml,
            "note":          "Parse plan_xml for EstimatedSubtreeCost, EstimatedRows, Estimated Operator Cost",
            "cost_hint":     "Higher EstimatedSubtreeCost = higher resource consumption",
        }
    except Exception as e:
        return {"success": False, "error": str(e)}


def collect_full_cost_snapshot() -> dict:
    return {
        "top_queries":   get_top_expensive_queries(),
        "db_summary":     get_database_cost_summary(),
        "trend":          get_cost_trend(),
        "biz_vs_off":     get_business_vs_offhours(),
        "weights": {
            "cpu_weight":    _CPU_WEIGHT,
            "io_weight":    _IO_WEIGHT,
            "memory_weight": _MEM_WEIGHT,
        },
        "business_hours": {"start": _BIZ_START, "end": _BIZ_END, "days": sorted(_BIZ_DAYS)},
        "collected_at":  datetime.utcnow().isoformat(),
    }