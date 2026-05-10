"""
Jobs Monitor Tool
=================
Monitors SQL Server Agent jobs:
- Recently failed jobs
- Long-running jobs
- Overlapping job schedules
- Job history trends
- Disabled critical jobs
"""

import pyodbc
from tools.db_pool import get_connection


def _connect():
    return get_connection()


def _q(sql, params=None) -> list:
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(sql, params or [])
        cols = [d[0] for d in cursor.description]
        rows = []
        for row in cursor.fetchall():
            clean = {}
            for k, v in zip(cols, row):
                clean[k] = v.isoformat() if hasattr(v, 'isoformat') else v
            rows.append(clean)
        cursor.close()
        return rows


# ─── Failed Jobs (last 24h) ───────────────────────────────────────────────────
FAILED_JOBS_SQL = """
SELECT TOP 50
    j.name           AS job_name,
    j.enabled,
    jh.run_date,
    jh.run_time,
    jh.run_duration,
    jh.message,
    CASE jh.run_status
        WHEN 0 THEN 'FAILED'
        WHEN 1 THEN 'SUCCEEDED'
        WHEN 2 THEN 'RETRY'
        WHEN 3 THEN 'CANCELLED'
        WHEN 4 THEN 'IN PROGRESS'
        ELSE 'UNKNOWN'
    END AS run_status,
    jh.step_name,
    jh.step_id,
    MSDB.dbo.agent_datetime(jh.run_date, jh.run_time) AS run_datetime
FROM msdb.dbo.sysjobhistory jh
JOIN msdb.dbo.sysjobs        j  ON jh.job_id = j.job_id
WHERE jh.run_status = 0
  AND jh.step_id    > 0
  AND MSDB.dbo.agent_datetime(jh.run_date, jh.run_time) >= DATEADD(HOUR, -24, GETDATE())
ORDER BY run_datetime DESC
"""

# ─── Currently Running Jobs ───────────────────────────────────────────────────
RUNNING_JOBS_SQL = """
SELECT
    j.name          AS job_name,
    ja.start_execution_date,
    DATEDIFF(MINUTE, ja.start_execution_date, GETDATE()) AS running_minutes,
    ja.last_executed_step_id,
    ja.last_executed_step_date
FROM msdb.dbo.sysjobactivity ja
JOIN msdb.dbo.sysjobs         j ON ja.job_id = j.job_id
WHERE ja.start_execution_date IS NOT NULL
  AND ja.stop_execution_date  IS NULL
  AND ja.session_id = (SELECT MAX(session_id) FROM msdb.dbo.sysjobactivity)
ORDER BY running_minutes DESC
"""

# ─── Job History Summary ──────────────────────────────────────────────────────
JOB_HISTORY_SQL = """
SELECT TOP 30
    j.name         AS job_name,
    j.enabled,
    j.date_created,
    j.date_modified,
    (
        SELECT COUNT(*) FROM msdb.dbo.sysjobhistory h
        WHERE h.job_id = j.job_id AND h.run_status = 0 AND h.step_id > 0
          AND MSDB.dbo.agent_datetime(h.run_date, h.run_time) >= DATEADD(DAY,-7,GETDATE())
    ) AS failures_last_7d,
    (
        SELECT COUNT(*) FROM msdb.dbo.sysjobhistory h
        WHERE h.job_id = j.job_id AND h.run_status = 1 AND h.step_id > 0
          AND MSDB.dbo.agent_datetime(h.run_date, h.run_time) >= DATEADD(DAY,-7,GETDATE())
    ) AS successes_last_7d,
    (
        SELECT TOP 1 MSDB.dbo.agent_datetime(h.run_date, h.run_time)
        FROM msdb.dbo.sysjobhistory h
        WHERE h.job_id = j.job_id AND h.step_id = 0
        ORDER BY h.run_date DESC, h.run_time DESC
    ) AS last_run_datetime,
    (
        SELECT TOP 1 CASE h.run_status WHEN 1 THEN 'SUCCESS' WHEN 0 THEN 'FAILED' ELSE 'OTHER' END
        FROM msdb.dbo.sysjobhistory h
        WHERE h.job_id = j.job_id AND h.step_id = 0
        ORDER BY h.run_date DESC, h.run_time DESC
    ) AS last_run_status,
    (
        SELECT TOP 1 h.run_duration
        FROM msdb.dbo.sysjobhistory h
        WHERE h.job_id = j.job_id AND h.step_id = 0
        ORDER BY h.run_date DESC, h.run_time DESC
    ) AS last_run_duration
FROM msdb.dbo.sysjobs j
ORDER BY failures_last_7d DESC, j.name
"""

# ─── Job Schedules ────────────────────────────────────────────────────────────
JOB_SCHEDULES_SQL = """
SELECT
    j.name            AS job_name,
    s.name            AS schedule_name,
    s.enabled         AS schedule_enabled,
    CASE s.freq_type
        WHEN 1  THEN 'Once'
        WHEN 4  THEN 'Daily every ' + CAST(s.freq_interval AS VARCHAR) + ' day(s)'
        WHEN 8  THEN 'Weekly'
        WHEN 16 THEN 'Monthly'
        WHEN 32 THEN 'Monthly relative'
        WHEN 64 THEN 'Agent start'
        WHEN 128 THEN 'Idle'
        ELSE 'Unknown'
    END AS frequency,
    CASE s.freq_subday_type
        WHEN 1 THEN 'At ' + STUFF(STUFF(RIGHT('000000' + CAST(s.active_start_time AS VARCHAR),6),5,0,':'),3,0,':')
        WHEN 2 THEN 'Every ' + CAST(s.freq_subday_interval AS VARCHAR) + ' second(s)'
        WHEN 4 THEN 'Every ' + CAST(s.freq_subday_interval AS VARCHAR) + ' minute(s)'
        WHEN 8 THEN 'Every ' + CAST(s.freq_subday_interval AS VARCHAR) + ' hour(s)'
        ELSE 'Once daily'
    END AS sub_day_schedule,
    s.active_start_date,
    s.active_end_date
FROM msdb.dbo.sysjobs          j
JOIN msdb.dbo.sysjobschedules  js ON j.job_id     = js.job_id
JOIN msdb.dbo.sysschedules      s  ON js.schedule_id = s.schedule_id
ORDER BY j.name, s.name
"""

# ─── Detect overlapping high-frequency jobs ──────────────────────────────────
OVERLAP_SQL = """
SELECT
    j1.name AS job1,
    j2.name AS job2,
    s1.name AS schedule1,
    s2.name AS schedule2,
    'Both run frequently — check for resource contention' AS warning
FROM msdb.dbo.sysjobs         j1
JOIN msdb.dbo.sysjobschedules js1 ON j1.job_id = js1.job_id
JOIN msdb.dbo.sysschedules     s1  ON js1.schedule_id = s1.schedule_id
JOIN msdb.dbo.sysjobs         j2
JOIN msdb.dbo.sysjobschedules js2 ON j2.job_id = js2.job_id
JOIN msdb.dbo.sysschedules     s2  ON js2.schedule_id = s2.schedule_id
WHERE j1.job_id < j2.job_id
  AND j1.enabled = 1
  AND j2.enabled = 1
  AND s1.freq_subday_type IN (2,4,8)
  AND s2.freq_subday_type IN (2,4,8)
  AND s1.freq_subday_interval <= 5
  AND s2.freq_subday_interval <= 5
"""


def _format_duration(dur_int: int) -> str:
    """Convert HHMMSS int to human-readable."""
    if not dur_int:
        return "—"
    h = dur_int // 10000
    m = (dur_int % 10000) // 100
    s = dur_int % 100
    if h:   return f"{h}h {m}m {s}s"
    if m:   return f"{m}m {s}s"
    return f"{s}s"


def collect_jobs_snapshot() -> dict:
    result = {
        "failed_jobs":    [],
        "running_jobs":   [],
        "job_summary":    [],
        "schedules":      [],
        "overlapping":    [],
        "alerts":         [],
        "errors":         [],
    }

    queries = [
        ("failed_jobs",  FAILED_JOBS_SQL),
        ("running_jobs", RUNNING_JOBS_SQL),
        ("job_summary",  JOB_HISTORY_SQL),
        ("schedules",    JOB_SCHEDULES_SQL),
        ("overlapping",  OVERLAP_SQL),
    ]

    for key, sql in queries:
        try:
            result[key] = _q(sql)
        except Exception as e:
            result["errors"].append(f"{key}: {str(e)}")

    # ── Format durations ──────────────────────────────────────────────────────
    for job in result.get("job_summary", []):
        dur = job.get("last_run_duration")
        if dur is not None:
            job["last_run_duration_fmt"] = _format_duration(int(dur))

    for job in result.get("failed_jobs", []):
        dur = job.get("run_duration")
        if dur is not None:
            job["run_duration_fmt"] = _format_duration(int(dur))

    # ── Alerts ────────────────────────────────────────────────────────────────
    if result["failed_jobs"]:
        result["alerts"].append({
            "severity": "HIGH",
            "msg": f"{len(result['failed_jobs'])} job(s) failed in the last 24 hours"
        })

    long_running = [j for j in result["running_jobs"] if (j.get("running_minutes") or 0) > 60]
    if long_running:
        result["alerts"].append({
            "severity": "MEDIUM",
            "msg": f"{len(long_running)} job(s) running for more than 60 minutes"
        })

    repeat_failures = [j for j in result["job_summary"] if (j.get("failures_last_7d") or 0) >= 3]
    if repeat_failures:
        result["alerts"].append({
            "severity": "HIGH",
            "msg": f"{len(repeat_failures)} job(s) failed 3+ times in the last 7 days: "
                   + ", ".join(j["job_name"] for j in repeat_failures[:3])
        })

    return result


# ═══════════════════════════════════════════════════════════════════════════════
# EXTENSION: Job Failure Prediction
# ═══════════════════════════════════════════════════════════════════════════════

# ── At-Risk Jobs: duration trending upward ──────────────────────────────────

JOB_DURATION_TREND_SQL = """
WITH avg_duration AS (
    SELECT
        j.job_id,
        j.name                            AS job_name,
        AVG(CAST(jh.run_duration AS BIGINT)) AS avg_duration_sec,
        MAX(CAST(jh.run_duration AS BIGINT)) AS max_duration_sec,
        MIN(CAST(jh.run_duration AS BIGINT)) AS min_duration_sec,
        COUNT(*)                          AS run_count
    FROM msdb.dbo.sysjobhistory jh
    JOIN msdb.dbo.sysjobs        j  ON jh.job_id = j.job_id
    WHERE jh.step_id = 0  -- job outcome only
      AND jh.run_status IN (0, 1)  -- failed or succeeded
      AND MSDB.dbo.agent_datetime(jh.run_date, jh.run_time) >= DATEADD(DAY, -30, GETDATE())
    GROUP BY j.job_id, j.name
),
recent_trend AS (
    SELECT
        jh.job_id,
        AVG(CAST(jh.run_duration AS BIGINT)) AS recent_avg_sec,
        MAX(CAST(jh.run_duration AS BIGINT)) AS recent_max_sec
    FROM msdb.dbo.sysjobhistory jh
    WHERE jh.step_id = 0
      AND jh.run_status IN (0, 1)
      AND MSDB.dbo.agent_datetime(jh.run_date, jh.run_time) >= DATEADD(DAY, -7, GETDATE())
    GROUP BY jh.job_id
)
SELECT TOP 30
    a.job_name,
    a.avg_duration_sec,
    a.max_duration_sec,
    a.min_duration_sec,
    a.run_count,
    r.recent_avg_sec   AS recent_avg_sec,
    r.recent_max_sec   AS recent_max_sec,
    CASE WHEN a.avg_duration_sec > 0
         THEN ROUND(100.0 * (r.recent_avg_sec - a.avg_duration_sec) / a.avg_duration_sec, 1)
         ELSE 0 END    AS trend_pct,
    CASE WHEN r.recent_avg_sec > a.avg_duration_sec * 1.5
              THEN 'AT_RISK'
         WHEN r.recent_avg_sec > a.avg_duration_sec * 1.25
              THEN 'WARNING'
         ELSE 'OK' END  AS status
FROM avg_duration a
JOIN recent_trend r ON a.job_id = r.job_id
ORDER BY trend_pct DESC;
"""

# ── Long-Running Jobs approaching timeout ────────────────────────────────────

LONG_RUNNING_JOBS_SQL = """
SELECT
    j.name                              AS job_name,
    ja.start_execution_date,
    DATEDIFF(MINUTE, ja.start_execution_date, GETDATE()) AS running_minutes,
    s.name                               AS schedule_name,
    CASE s.freq_type
        WHEN 4 THEN 'Daily'
        WHEN 8 THEN 'Weekly'
        WHEN 1 THEN 'One-time'
        ELSE 'Other'
    END                                  AS frequency,
    -- Typical duration for this job (from history)
    (SELECT TOP 1 CAST(jh.run_duration AS INT) / 100
     FROM msdb.dbo.sysjobhistory jh
     WHERE jh.job_id = j.job_id AND jh.step_id = 0 AND jh.run_status = 1
     ORDER BY jh.run_date DESC, jh.run_time DESC) AS typical_duration_min,
    -- Timeout threshold (2x typical)
    (SELECT TOP 1 CAST(jh.run_duration AS INT) / 100 * 2
     FROM msdb.dbo.sysjobhistory jh
     WHERE jh.job_id = j.job_id AND jh.step_id = 0 AND jh.run_status = 1
     ORDER BY jh.run_date DESC, jh.run_time DESC) AS timeout_threshold_min
FROM msdb.dbo.sysjobactivity ja
JOIN msdb.dbo.sysjobs          j ON ja.job_id = j.job_id
JOIN msdb.dbo.sysjobschedules js ON j.job_id = js.job_id
JOIN msdb.dbo.sysschedules     s ON js.schedule_id = s.schedule_id
WHERE ja.start_execution_date IS NOT NULL
  AND ja.stop_execution_date IS NULL
ORDER BY DATEDIFF(MINUTE, ja.start_execution_date, GETDATE()) DESC;
"""

# ── Job Step Failure Sequences ────────────────────────────────────────────────

STEP_FAILURE_SEQ_SQL = """
SELECT TOP 20
    j.name           AS job_name,
    jh.step_id,
    jh.step_name,
    jh.message,
    jh.run_date,
    jh.run_time,
    MSDB.dbo.agent_datetime(jh.run_date, jh.run_time) AS run_datetime,
    CASE jh.run_status WHEN 0 THEN 'FAILED' ELSE 'UNKNOWN' END AS run_status,
    -- How many failures in a row on this step?
    (SELECT COUNT(*)
     FROM msdb.dbo.sysjobhistory jh2
     WHERE jh2.job_id = jh.job_id
       AND jh2.step_id = jh.step_id
       AND jh2.instance_id > jh.instance_id
       AND jh2.run_status = 0) AS subsequent_failures
FROM msdb.dbo.sysjobhistory jh
JOIN msdb.dbo.sysjobs        j ON jh.job_id = j.job_id
WHERE jh.run_status = 0
  AND jh.step_id > 0
ORDER BY run_datetime DESC;
"""

# ── Schedule Conflict Detection ────────────────────────────────────────────────

SCHEDULE_CONFLICT_SQL = """
WITH freq_jobs AS (
    SELECT
        j.name      AS job_name,
        j.job_id,
        s.freq_type,
        s.freq_subday_type,
        s.freq_subday_interval,
        s.active_start_time,
        s.active_end_time,
        s.freq_interval
    FROM msdb.dbo.sysjobs j
    JOIN msdb.dbo.sysjobschedules js ON j.job_id = js.job_id
    JOIN msdb.dbo.sysschedules     s  ON js.schedule_id = s.schedule_id
    WHERE j.enabled = 1 AND s.enabled = 1
)
SELECT
    j1.job_name   AS job_a,
    j2.job_name   AS job_b,
    j1.active_start_time,
    CASE j1.freq_type
        WHEN 4  THEN 'Daily'
        WHEN 8  THEN 'Weekly on day ' + CAST(j1.freq_interval AS VARCHAR)
        ELSE 'Other'
    END           AS schedule_type,
    'Both run frequently — possible resource contention' AS warning
FROM freq_jobs j1
JOIN freq_jobs j2 ON j1.job_id < j2.job_id
WHERE j1.freq_subday_type IN (2, 4, 8)
  AND j2.freq_subday_type IN (2, 4, 8)
  AND j1.freq_subday_interval <= 10
  AND j2.freq_subday_interval <= 10;
"""

# ── Disabled Critical Jobs ────────────────────────────────────────────────────

CRITICAL_JOBS_SQL = """
SELECT name AS job_name, date_created, is_enabled = 0
FROM msdb.dbo.sysjobs
WHERE enabled = 0
  AND (name LIKE '%backup%' OR name LIKE '%index%' OR name LIKE '%integrity%'
       OR name LIKE '%audit%' OR name LIKE '%maintenance%' OR name LIKE '%sync%');
"""


def collect_at_risk_jobs() -> dict:
    """
    Predict which jobs are likely to fail based on trending.
    """
    result = {}
    try:
        with get_connection() as conn:
            cur = conn.cursor()

            # Duration trend
            cur.execute(JOB_DURATION_TREND_SQL)
            cols = [d[0] for d in cur.description]
            trend = [dict(zip(cols, r)) for r in cur.fetchall()]

            # Long-running
            cur.execute(LONG_RUNNING_JOBS_SQL)
            cols = [d[0] for d in cur.description]
            long_run = [dict(zip(cols, r)) for r in cur.fetchall()]

            # Step failures
            cur.execute(STEP_FAILURE_SEQ_SQL)
            cols = [d[0] for d in cur.description]
            step_fails = [dict(zip(cols, r)) for r in cur.fetchall()]

            # Schedule conflicts
            cur.execute(SCHEDULE_CONFLICT_SQL)
            cols = [d[0] for d in cur.description]
            conflicts = [dict(zip(cols, r)) for r in cur.fetchall()]

            # Disabled critical
            cur.execute(CRITICAL_JOBS_SQL)
            cols = [d[0] for d in cur.description]
            disabled_critical = [dict(zip(cols, r)) for r in cur.fetchall()]

            cur.close()
            result = {
                "trend": trend,
                "long_running": long_run,
                "step_failures": step_fails,
                "conflicts": conflicts,
                "disabled_critical": disabled_critical,
            }
    except Exception as e:
        result = {"error": str(e)}

    # ── At-Risk Assessment ────────────────────────────────────────────────────
    at_risk = []
    for j in trend:
        dur = j.get("recent_avg_sec") or 0
        typ = j.get("avg_duration_sec") or 0
        thresh = (j.get("timeout_threshold_min") or 0) * 60  # convert to sec
        status = j.get("status", "OK")

        if status in ("AT_RISK", "WARNING"):
            at_risk.append({
                "job_name":         j["job_name"],
                "status":           status,
                "trend_pct":         j.get("trend_pct", 0),
                "typical_sec":      typ,
                "recent_sec":       dur,
                "recommendation":   _predict_recommendation(j),
            })

    # Timeout at-risk
    timeout_at_risk = []
    for j in long_run:
        typ_dur = (j.get("typical_duration_min") or 0) * 60
        thresh  = (j.get("timeout_threshold_min") or 0) * 60
        running = (j.get("running_minutes") or 0) * 60
        if typ_dur > 0 and running > thresh:
            timeout_at_risk.append({
                "job_name":        j["job_name"],
                "running_min":     j.get("running_minutes", 0),
                "typical_min":     j.get("typical_duration_min", 0),
                "threshold_min":  j.get("timeout_threshold_min", 0),
                "exceeded_pct":   round(100 * running / max(thresh, 1), 1),
            })

    return {
        "at_risk_jobs":         at_risk,
        "timeout_at_risk":      timeout_at_risk,
        "step_failures":        step_fails,
        "schedule_conflicts":   conflicts,
        "disabled_critical":    disabled_critical,
        "summary": {
            "total_at_risk":       len(at_risk),
            "total_timeout_risk": len(timeout_at_risk),
            "total_conflicts":     len(conflicts),
            "total_disabled":      len(disabled_critical),
        },
        "collected_at": datetime.utcnow().isoformat(),
    }


def _predict_recommendation(job: dict) -> str:
    trend = job.get("trend_pct", 0) or 0
    if trend > 100:
        return "URGENT: Investigate immediately — duration doubled in 7 days"
    if trend > 50:
        return "Review recent changes to job or data volume"
    if job.get("status") == "WARNING":
        return "Monitor closely — trend is rising but not critical yet"
    return "Trending upward — schedule review"


def get_job_history(job_name: str, limit: int = 20) -> list:
    """Get run history for a specific job."""
    sql = f"""
    SELECT TOP {limit}
        j.name            AS job_name,
        jh.step_id,
        jh.step_name,
        CASE jh.run_status
            WHEN 0 THEN 'FAILED'
            WHEN 1 THEN 'SUCCEEDED'
            WHEN 2 THEN 'RETRY'
            WHEN 3 THEN 'CANCELLED'
            ELSE 'IN PROGRESS'
        END                AS run_status,
        MSDB.dbo.agent_datetime(jh.run_date, jh.run_time) AS run_datetime,
        CAST(jh.run_duration AS INT) / 10000  AS duration_hr,
        (CAST(jh.run_duration AS INT) / 100) % 100 AS duration_min,
        (CAST(jh.run_duration AS INT)) % 100 AS duration_sec,
        jh.message
    FROM msdb.dbo.sysjobhistory jh
    JOIN msdb.dbo.sysjobs j ON jh.job_id = j.job_id
    WHERE j.name = ?
    ORDER BY jh.run_date DESC, jh.run_time DESC
    """
    return _q(sql, [job_name])
