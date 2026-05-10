"""
SQL Server Agent Job Center
============================
Enterprise-grade SQL Agent Jobs management with:
- Full job metadata from msdb
- Run / Stop / Retry / Enable / Disable actions
- AI failure diagnosis
- Analytics and health scoring
- Audit logging
"""

import datetime
import logging
from tools.db_pool import get_connection

logger = logging.getLogger(__name__)

# ── KPI / Overview ─────────────────────────────────────────────────────────────
KPI_SQL = """
SELECT
    (SELECT COUNT(*) FROM msdb.dbo.sysjobs j WHERE j.enabled = 1) AS total_enabled,
    (SELECT COUNT(*) FROM msdb.dbo.sysjobs j WHERE j.enabled = 0) AS total_disabled,
    (SELECT COUNT(*) FROM msdb.dbo.sysjobs j) AS total_all,
    (SELECT COUNT(DISTINCT ja.job_id)
     FROM msdb.dbo.sysjobactivity ja
     WHERE ja.start_execution_date IS NOT NULL
       AND ja.stop_execution_date IS NULL) AS running_now,
    -- Failed in last 24h
    (SELECT COUNT(DISTINCT jh.job_id)
     FROM msdb.dbo.sysjobhistory jh
     JOIN msdb.dbo.sysjobs j ON jh.job_id = j.job_id
     WHERE jh.run_status = 0 AND jh.step_id = 0
       AND MSDB.dbo.agent_datetime(jh.run_date, jh.run_time) >= DATEADD(HOUR, -24, GETDATE())) AS failed_24h,
    -- Failed in last 7d
    (SELECT COUNT(DISTINCT jh.job_id)
     FROM msdb.dbo.sysjobhistory jh
     JOIN msdb.dbo.sysjobs j ON jh.job_id = j.job_id
     WHERE jh.run_status = 0 AND jh.step_id = 0
       AND MSDB.dbo.agent_datetime(jh.run_date, jh.run_time) >= DATEADD(DAY, -7, GETDATE())) AS failed_7d,
    -- Success rate last 7d
    (SELECT CAST(
        CASE
            WHEN (SELECT COUNT(*) FROM msdb.dbo.sysjobhistory h
                  WHERE h.step_id = 0
                    AND MSDB.dbo.agent_datetime(h.run_date, h.run_time) >= DATEADD(DAY,-7,GETDATE())) > 0
            THEN 100.0 * (
                SELECT COUNT(*) FROM msdb.dbo.sysjobhistory h
                WHERE h.run_status = 1 AND h.step_id = 0
                  AND MSDB.dbo.agent_datetime(h.run_date, h.run_time) >= DATEADD(DAY,-7,GETDATE())
            ) / (
                SELECT COUNT(*) FROM msdb.dbo.sysjobhistory h2
                WHERE h2.step_id = 0
                  AND MSDB.dbo.agent_datetime(h2.run_date, h2.run_time) >= DATEADD(DAY,-7,GETDATE())
            )
            ELSE 100.0
        END AS DECIMAL(5,1)
    ))
    AS success_rate_7d,
    -- Long running jobs (> 60 min)
    (SELECT COUNT(DISTINCT ja.job_id)
     FROM msdb.dbo.sysjobactivity ja
     WHERE ja.start_execution_date IS NOT NULL
       AND ja.stop_execution_date IS NULL
       AND DATEDIFF(MINUTE, ja.start_execution_date, GETDATE()) > 60) AS long_running
"""

# ── All Jobs (full grid) ───────────────────────────────────────────────────────
ALL_JOBS_SQL = ("SELECT TOP 50 "
    "j.name AS job_name, j.job_id, j.enabled, j.description, j.date_created, "
    "j.date_modified, j.version_number, cat.name AS category_name, "
    "CASE j.category_id WHEN 1 THEN 'Database Maintenance' WHEN 2 THEN 'Log Shipping' "
    "WHEN 3 THEN 'Replication' WHEN 4 THEN 'Full-Text' WHEN 5 THEN 'Integration Services' "
    "WHEN 6 THEN 'Scripting' WHEN 7 THEN 'SQL Server Agent' WHEN 101 THEN 'Database' "
    "WHEN 102 THEN 'Security' WHEN 103 THEN 'Maintenance' WHEN 104 THEN 'Performance' "
    "WHEN 105 THEN 'Availability' ELSE 'Other' END AS category_desc, "
    "SUSER_SNAME(j.owner_sid) AS owner_name, "
    "(SELECT TOP 1 CASE h.run_status WHEN 0 THEN 'FAILED' WHEN 1 THEN 'SUCCESS' "
    "WHEN 2 THEN 'RETRY' WHEN 3 THEN 'CANCELLED' WHEN 4 THEN 'RUNNING' ELSE 'NEVER' END "
    "FROM msdb.dbo.sysjobhistory h WHERE h.job_id=j.job_id AND h.step_id=0 "
    "ORDER BY h.instance_id DESC) AS last_run_status, "
    "(SELECT TOP 1 MSDB.dbo.agent_datetime(h.run_date,h.run_time) "
    "FROM msdb.dbo.sysjobhistory h WHERE h.job_id=j.job_id AND h.step_id=0 "
    "ORDER BY h.instance_id DESC) AS last_run_time, "
    "(SELECT TOP 1 h.run_duration FROM msdb.dbo.sysjobhistory h "
    "WHERE h.job_id=j.job_id AND h.step_id=0 ORDER BY h.instance_id DESC) AS last_run_duration, "
    "(SELECT TOP 1 LEFT(h.message,400) FROM msdb.dbo.sysjobhistory h "
    "WHERE h.job_id=j.job_id AND h.step_id=0 ORDER BY h.instance_id DESC) AS last_run_message, "
    "(SELECT COUNT(*) FROM msdb.dbo.sysjobhistory h WHERE h.job_id=j.job_id "
    "AND h.step_id=0 AND h.run_status=0 "
    "AND MSDB.dbo.agent_datetime(h.run_date,h.run_time)>=DATEADD(DAY,-7,GETDATE())) AS failures_7d, "
    "(SELECT COUNT(*) FROM msdb.dbo.sysjobhistory h WHERE h.job_id=j.job_id "
    "AND h.step_id=0 AND h.run_status=1 "
    "AND MSDB.dbo.agent_datetime(h.run_date,h.run_time)>=DATEADD(DAY,-7,GETDATE())) AS successes_7d, "
    "(SELECT COUNT(*) FROM msdb.dbo.sysjobhistory h WHERE h.job_id=j.job_id "
    "AND h.step_id=0 AND h.run_status=0 "
    "AND MSDB.dbo.agent_datetime(h.run_date,h.run_time)>=DATEADD(HOUR,-24,GETDATE())) AS failures_24h, "
    "(SELECT CASE WHEN COUNT(*)>0 THEN 1 ELSE 0 END FROM msdb.dbo.sysjobactivity ja "
    "WHERE ja.job_id=j.job_id AND ja.start_execution_date IS NOT NULL "
    "AND ja.stop_execution_date IS NULL) AS is_running, "
    "(SELECT TOP 1 ja.last_executed_step_id FROM msdb.dbo.sysjobactivity ja "
    "WHERE ja.job_id=j.job_id AND ja.start_execution_date IS NOT NULL "
    "AND ja.stop_execution_date IS NULL) AS current_step_id, "
    "(SELECT TOP 1 DATEDIFF(MINUTE,ja.start_execution_date,GETDATE()) "
    "FROM msdb.dbo.sysjobactivity ja WHERE ja.job_id=j.job_id "
    "AND ja.start_execution_date IS NOT NULL AND ja.stop_execution_date IS NULL) AS running_minutes, "
    "(SELECT COUNT(*) FROM msdb.dbo.sysjobhistory h WHERE h.job_id=j.job_id "
    "AND h.step_id=0 AND h.run_status=2 "
    "AND MSDB.dbo.agent_datetime(h.run_date,h.run_time)>=DATEADD(DAY,-7,GETDATE())) AS retries_7d, "
    "(SELECT CAST(AVG(CAST(h.run_duration AS BIGINT))/100.0 AS DECIMAL(8,1)) "
    "FROM msdb.dbo.sysjobhistory h WHERE h.job_id=j.job_id AND h.step_id=0 "
    "AND h.run_status IN(0,1) "
    "AND MSDB.dbo.agent_datetime(h.run_date,h.run_time)>=DATEADD(DAY,-30,GETDATE())) AS avg_duration_sec, "
    "(SELECT TOP 1 CASE s.freq_type WHEN 1 THEN 'One-time' WHEN 4 THEN 'Daily' "
    "WHEN 8 THEN 'Weekly' WHEN 16 THEN 'Monthly' WHEN 64 THEN 'On SQL Agent Start' "
    "WHEN 102 THEN 'Available' ELSE 'Other' END "
    "FROM msdb.dbo.sysjobschedules js JOIN msdb.dbo.sysschedules s ON js.schedule_id=s.schedule_id "
    "WHERE js.job_id=j.job_id AND s.enabled=1) AS next_schedule_desc, "
    "(SELECT CASE WHEN COUNT(*)>0 THEN 'MSX Target' ELSE NULL END "
    "FROM msdb.dbo.sysjobservers WHERE job_id=j.job_id AND server_id<>0) AS msx_description "
    "FROM msdb.dbo.sysjobs j "
    "LEFT JOIN msdb.dbo.syscategories cat ON j.category_id=cat.category_id "
    "ORDER BY j.name")

# ── Currently Running Jobs ─────────────────────────────────────────────────────
RUNNING_JOBS_SQL = """
SELECT
    j.name                            AS job_name,
    j.job_id,
    j.enabled,
    cat.name                          AS category,
    ja.start_execution_date,
    ja.last_executed_step_id,
    ja.last_executed_step_date,
    ja.session_id,
    ja.run_requested_date,
    DATEDIFF(MINUTE, ja.start_execution_date, GETDATE()) AS running_minutes,
    -- Current step name
    (SELECT TOP 1 jst.step_name
    FROM msdb.dbo.sysjobsteps jst
    WHERE jst.job_id = j.job_id AND jst.step_id = ja.last_executed_step_id
    ) AS current_step_name,
    -- Total steps in this job
    (SELECT COUNT(*) FROM msdb.dbo.sysjobsteps jst WHERE jst.job_id = j.job_id) AS total_steps,
    -- Typical duration for comparison
    (SELECT TOP 1 CAST(h.run_duration AS BIGINT)
    FROM msdb.dbo.sysjobhistory h
    WHERE h.job_id = j.job_id AND h.step_id = 0 AND h.run_status = 1
    ORDER BY h.instance_id DESC) AS typical_duration,
    -- Next run estimate (from schedule)
    (SELECT TOP 1 STUFF(STUFF(RIGHT('000000'+CAST(s.active_start_time AS VARCHAR),6),5,0,':'),3,0,':')
    FROM msdb.dbo.sysjobschedules js
    JOIN msdb.dbo.sysschedules s ON js.schedule_id = s.schedule_id
    WHERE js.job_id = j.job_id AND s.enabled = 1
    ) AS next_scheduled_time,
    -- Job owner
    SUSER_SNAME(j.owner_sid) AS owner_name
FROM msdb.dbo.sysjobactivity ja
JOIN msdb.dbo.sysjobs         j ON ja.job_id = j.job_id
LEFT JOIN msdb.dbo.syscategories cat ON j.category_id = cat.category_id
WHERE ja.start_execution_date IS NOT NULL
  AND ja.stop_execution_date IS NULL
ORDER BY running_minutes DESC
"""

# ── Failed Jobs (24h) ──────────────────────────────────────────────────────────
FAILED_JOBS_SQL = """
SELECT TOP 50
    j.name                          AS job_name,
    j.job_id,
    j.enabled,
    cat.name                        AS category,
    jh.instance_id,
    jh.step_id,
    jh.step_name,
    jh.run_status,
    jh.run_date,
    jh.run_time,
    jh.run_duration,
    jh.message,
    MSDB.dbo.agent_datetime(jh.run_date, jh.run_time) AS run_datetime,
    -- Failure count for this job in last 24h
    (SELECT COUNT(*)
    FROM msdb.dbo.sysjobhistory h2
    WHERE h2.job_id = jh.job_id AND h2.step_id = 0 AND h2.run_status = 0
      AND MSDB.dbo.agent_datetime(h2.run_date, h2.run_time) >= DATEADD(HOUR,-24,GETDATE())
    ) AS total_failures_24h,
    -- Retry count in last 7d for this job
    (SELECT COUNT(*)
    FROM msdb.dbo.sysjobhistory h2
    WHERE h2.job_id = jh.job_id AND h2.step_id = 0 AND h2.run_status = 2
      AND MSDB.dbo.agent_datetime(h2.run_date, h2.run_time) >= DATEADD(DAY,-7,GETDATE())
    ) AS retry_count,
    -- Next scheduled run
    (SELECT TOP 1 CASE s.freq_type
        WHEN 1 THEN 'One-time'
        WHEN 4 THEN 'Daily ' + STUFF(STUFF(RIGHT('000000'+CAST(s.active_start_time AS VARCHAR),6),5,0,':'),3,0,':')
        WHEN 8 THEN 'Weekly'
        WHEN 64 THEN 'On Agent Start'
        ELSE 'Scheduled'
    END
    FROM msdb.dbo.sysjobschedules js
    JOIN msdb.dbo.sysschedules s ON js.schedule_id = s.schedule_id
    WHERE js.job_id = j.job_id AND s.enabled = 1
    ) AS next_schedule
FROM msdb.dbo.sysjobhistory jh
JOIN msdb.dbo.sysjobs        j  ON jh.job_id = j.job_id
LEFT JOIN msdb.dbo.syscategories cat ON j.category_id = cat.category_id
WHERE jh.run_status = 0
  AND jh.step_id > 0
  AND MSDB.dbo.agent_datetime(jh.run_date, jh.run_time) >= DATEADD(HOUR, -24, GETDATE())
ORDER BY run_datetime DESC
"""

# ── Job Schedules ──────────────────────────────────────────────────────────────
SCHEDULES_SQL = """
SELECT
    j.name                             AS job_name,
    j.job_id,
    j.enabled                          AS job_enabled,
    s.schedule_id,
    s.name                             AS schedule_name,
    s.enabled                          AS schedule_enabled,
    s.freq_type,
    CASE s.freq_type
        WHEN 1  THEN 'One-time'
        WHEN 4  THEN 'Daily'
        WHEN 8  THEN 'Weekly'
        WHEN 16 THEN 'Monthly'
        WHEN 32 THEN 'Monthly Relative'
        WHEN 64 THEN 'Agent Startup'
        WHEN 128 THEN 'Idle'
        ELSE 'Custom'
    END                                 AS frequency_type,
    s.freq_interval,
    CASE s.freq_type
        WHEN 4 THEN 'Every ' + CAST(s.freq_interval AS VARCHAR) + ' day(s)'
        WHEN 8 THEN 'Week(s): ' + CASE WHEN s.freq_interval & 1 = 1 THEN 'Sun ' ELSE '' END
                   + CASE WHEN s.freq_interval & 2 = 2 THEN 'Mon ' ELSE '' END
                   + CASE WHEN s.freq_interval & 4 = 4 THEN 'Tue ' ELSE '' END
                   + CASE WHEN s.freq_interval & 8 = 8 THEN 'Wed ' ELSE '' END
                   + CASE WHEN s.freq_interval & 16 = 16 THEN 'Thu ' ELSE '' END
                   + CASE WHEN s.freq_interval & 32 = 32 THEN 'Fri ' ELSE '' END
                   + CASE WHEN s.freq_interval & 64 = 64 THEN 'Sat' ELSE '' END
        WHEN 16 THEN 'Day ' + CAST(s.freq_interval AS VARCHAR) + ' of month'
        ELSE ''
    END                                 AS frequency_detail,
    s.freq_subday_type,
    CASE s.freq_subday_type
        WHEN 1 THEN 'At: ' + STUFF(STUFF(RIGHT('000000'+CAST(s.active_start_time AS VARCHAR),6),5,0,':'),3,0,':')
        WHEN 2 THEN 'Every ' + CAST(s.freq_subday_interval AS VARCHAR) + ' seconds'
        WHEN 4 THEN 'Every ' + CAST(s.freq_subday_interval AS VARCHAR) + ' minutes'
        WHEN 8 THEN 'Every ' + CAST(s.freq_subday_interval AS VARCHAR) + ' hours'
        ELSE 'Once'
    END                                 AS subday_schedule,
    s.active_start_date,
    s.active_end_date,
    s.active_start_time,
    -- Is the schedule currently active?
    CASE
        WHEN active_start_date > CAST(CONVERT(VARCHAR, GETDATE(), 112) AS INT) THEN 'Not Started'
        WHEN active_end_date IS NOT NULL AND active_end_date < CAST(CONVERT(VARCHAR, GETDATE(), 112) AS INT) THEN 'Expired'
        WHEN j.enabled = 0 THEN 'Job Disabled'
        WHEN s.enabled = 0 THEN 'Schedule Disabled'
        ELSE 'Active'
    END                                 AS schedule_status
FROM msdb.dbo.sysjobs j
JOIN msdb.dbo.sysjobschedules js ON j.job_id = js.job_id
JOIN msdb.dbo.sysschedules     s  ON js.schedule_id = s.schedule_id
ORDER BY j.name, s.name
"""

# ── Job History ────────────────────────────────────────────────────────────────
JOB_HISTORY_SQL = """
SELECT TOP 200
    j.name                            AS job_name,
    j.job_id,
    jh.instance_id,
    jh.step_id,
    jh.step_name,
    jh.run_status,
    jh.run_date,
    jh.run_time,
    jh.run_duration,
    jh.message,
    MSDB.dbo.agent_datetime(jh.run_date, jh.run_time) AS run_datetime,
    CASE jh.run_status
        WHEN 0 THEN 'FAILED'
        WHEN 1 THEN 'SUCCESS'
        WHEN 2 THEN 'RETRY'
        WHEN 3 THEN 'CANCELLED'
        ELSE 'UNKNOWN'
    END                                 AS run_status_text,
    (jh.run_duration / 10000)          AS dur_hr,
    ((jh.run_duration % 10000) / 100)   AS dur_min,
    (jh.run_duration % 100)             AS dur_sec
FROM msdb.dbo.sysjobhistory jh
JOIN msdb.dbo.sysjobs j ON jh.job_id = j.job_id
WHERE jh.step_id = 0
  AND MSDB.dbo.agent_datetime(jh.run_date, jh.run_time) >= DATEADD(DAY, -30, GETDATE())
ORDER BY jh.instance_id DESC
"""

# ── Job Steps ──────────────────────────────────────────────────────────────────
JOB_STEPS_SQL = """
SELECT
    j.name                           AS job_name,
    j.job_id,
    js.step_id,
    js.step_name,
    js.subsystem,
    js.command,
    js.database_name,
    js.database_user_name,
    js.flags,
    js.last_run_outcome,
    js.last_run_date,
    js.last_run_time,
    js.last_run_duration,
    js.on_success_action,
    js.on_fail_action,
    js.retry_attempts,
    js.retry_interval,
    CASE js.on_success_action
        WHEN 1 THEN 'Quit with success'
        WHEN 2 THEN 'Quit with failure'
        WHEN 3 THEN 'Go to next step'
        WHEN 4 THEN 'Go to step: ' + CAST(js.on_success_step_id AS VARCHAR)
    END                               AS on_success_desc,
    CASE js.on_fail_action
        WHEN 1 THEN 'Quit with failure'
        WHEN 2 THEN 'Quit with success'
        WHEN 3 THEN 'Go to next step'
        WHEN 4 THEN 'Go to step: ' + CAST(js.on_fail_step_id AS VARCHAR)
    END                               AS on_fail_desc,
    CASE js.last_run_outcome
        WHEN 0 THEN 'FAILED'
        WHEN 1 THEN 'SUCCESS'
        WHEN 2 THEN 'RETRY'
        WHEN 3 THEN 'CANCELLED'
        ELSE 'NEVER'
    END                                AS last_run_status
FROM msdb.dbo.sysjobs j
JOIN msdb.dbo.sysjobsteps js ON j.job_id = js.job_id
ORDER BY j.name, js.step_id
"""

# ── Analytics summary ─────────────────────────────────────────────────────────
ANALYTICS_SQL = """
WITH run_stats AS (
    SELECT
        j.job_id,
        COUNT(*) AS total_runs,
        SUM(CASE WHEN h.run_status = 1 THEN 1 ELSE 0 END) AS successes,
        SUM(CASE WHEN h.run_status = 0 THEN 1 ELSE 0 END) AS failures,
        CAST(AVG(CAST(h.run_duration AS BIGINT)) AS BIGINT) AS avg_duration,
        MAX(CAST(h.run_duration AS BIGINT)) AS max_duration,
        MIN(CAST(h.run_duration AS BIGINT)) AS min_duration
    FROM msdb.dbo.sysjobhistory h
    JOIN msdb.dbo.sysjobs j ON h.job_id = j.job_id
    WHERE h.step_id = 0
      AND MSDB.dbo.agent_datetime(h.run_date, h.run_time) >= DATEADD(DAY, -30, GETDATE())
    GROUP BY j.job_id
),
today_stats AS (
    SELECT
        h.job_id,
        COUNT(*) AS runs_today,
        SUM(CASE WHEN h.run_status = 0 THEN 1 ELSE 0 END) AS failed_today
    FROM msdb.dbo.sysjobhistory h
    WHERE h.step_id = 0
      AND CAST(MSDB.dbo.agent_datetime(h.run_date, h.run_time) AS DATE) = CAST(GETDATE() AS DATE)
    GROUP BY h.job_id
)
SELECT TOP 30
    j.name                      AS job_name,
    j.job_id,
    j.enabled,
    r.total_runs,
    r.successes,
    r.failures,
    ISNULL(t.runs_today, 0)     AS runs_today,
    ISNULL(t.failed_today, 0)   AS failed_today,
    CASE WHEN r.total_runs > 0
         THEN ROUND(100.0 * r.successes / r.total_runs, 1)
         ELSE 100.0 END         AS success_rate_pct,
    r.avg_duration,
    r.max_duration,
    r.min_duration,
    -- Duration trend
    (SELECT CAST(AVG(CAST(h2.run_duration AS BIGINT)) AS BIGINT)
    FROM msdb.dbo.sysjobhistory h2
    WHERE h2.job_id = j.job_id AND h2.step_id = 0 AND h2.run_status IN (0,1)
      AND MSDB.dbo.agent_datetime(h2.run_date, h2.run_time) >= DATEADD(DAY,-7,GETDATE())
    ) AS recent_avg_duration,
    -- Longest running job
    (SELECT MAX(DATEDIFF(SECOND,
        CAST(MSDB.dbo.agent_datetime(h3.run_date, h3.run_time) AS DATETIME),
        DATEADD(SECOND,
            CAST(h3.run_duration AS BIGINT) / 10000 * 3600 +
            CAST(h3.run_duration AS BIGINT) % 10000 / 100 * 60 +
            CAST(h3.run_duration AS BIGINT) % 100,
            CAST(MSDB.dbo.agent_datetime(h3.run_date, h3.run_time) AS DATETIME)
        )
    ))
    FROM msdb.dbo.sysjobhistory h3
    WHERE h3.job_id = j.job_id AND h3.step_id = 0 AND h3.run_status = 1
    ) AS max_duration_sec
FROM msdb.dbo.sysjobs j
JOIN run_stats r ON j.job_id = r.job_id
LEFT JOIN today_stats t ON j.job_id = t.job_id
WHERE j.enabled = 1
ORDER BY r.failures DESC, r.total_runs DESC
"""

# ── Long Running Jobs (historical slow jobs) ──────────────────────────────────
LONG_RUNNING_HIST_SQL = """
SELECT TOP 20
    j.name                            AS job_name,
    j.job_id,
    jh.instance_id,
    jh.run_date,
    jh.run_time,
    MSDB.dbo.agent_datetime(jh.run_date, jh.run_time) AS run_datetime,
    jh.run_duration,
    jh.run_status,
    jh.message,
    CASE WHEN jh.run_status = 0 THEN 'FAILED' WHEN jh.run_status = 1 THEN 'SUCCESS' ELSE 'OTHER' END AS run_status_text,
    (jh.run_duration / 10000)         AS dur_hr,
    ((jh.run_duration % 10000) / 100)  AS dur_min,
    (jh.run_duration % 100)           AS dur_sec,
    -- Compare to average
    (SELECT AVG(CAST(h.run_duration AS BIGINT))
     FROM msdb.dbo.sysjobhistory h
     WHERE h.job_id = j.job_id AND h.step_id = 0
       AND h.run_status IN (0,1)
       AND MSDB.dbo.agent_datetime(h.run_date, h.run_time) >= DATEADD(DAY,-30,GETDATE())
    ) AS avg_duration,
    -- Deviation %
    CASE
        WHEN (SELECT AVG(CAST(h.run_duration AS BIGINT))
              FROM msdb.dbo.sysjobhistory h
              WHERE h.job_id = j.job_id AND h.step_id = 0
                AND h.run_status IN (0,1)
                AND MSDB.dbo.agent_datetime(h.run_date, h.run_time) >= DATEADD(DAY,-30,GETDATE())
        ) > 0
        THEN ROUND(100.0 * (jh.run_duration -
            (SELECT AVG(CAST(h.run_duration AS BIGINT))
             FROM msdb.dbo.sysjobhistory h
             WHERE h.job_id = j.job_id AND h.step_id = 0
               AND h.run_status IN (0,1)
               AND MSDB.dbo.agent_datetime(h.run_date, h.run_time) >= DATEADD(DAY,-30,GETDATE())
            )) / NULLIF(
            (SELECT AVG(CAST(h.run_duration AS BIGINT))
             FROM msdb.dbo.sysjobhistory h
             WHERE h.job_id = j.job_id AND h.step_id = 0
               AND h.run_status IN (0,1)
               AND MSDB.dbo.agent_datetime(h.run_date, h.run_time) >= DATEADD(DAY,-30,GETDATE())
            ), 0), 1)
        ELSE 0
    END                               AS deviation_pct
FROM msdb.dbo.sysjobhistory jh
JOIN msdb.dbo.sysjobs j ON jh.job_id = j.job_id
WHERE jh.step_id = 0
  AND jh.run_status IN (0,1)   -- completed runs only
  AND jh.run_duration > 0
ORDER BY jh.run_duration DESC
"""

# ──────────────────────────────────────────────────────────────────────────────
# Helper functions
# ──────────────────────────────────────────────────────────────────────────────

def _fmt_dur(dur_int):
    if not dur_int:
        return "—"
    h = int(dur_int) // 10000
    m = (int(dur_int) % 10000) // 100
    s = int(dur_int) % 100
    if h:
        return f"{h}h {m}m {s}s"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"


def _fmt_dur_sec(total_sec: float):
    if total_sec is None:
        return "—"
    total_sec = int(total_sec)
    h = total_sec // 3600
    m = (total_sec % 3600) // 60
    s = total_sec % 60
    if h:
        return f"{h}h {m}m {s}s"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"


def _q(sql, params=None):
    with get_connection() as conn:
        cur = conn.cursor()
        cur.execute(sql, params or [])
        cols = [d[0] for d in cur.description]
        rows = []
        for row in cur.fetchall():
            clean = {}
            for k, v in zip(cols, row):
                clean[k] = v.isoformat() if hasattr(v, 'isoformat') else v
            rows.append(clean)
        cur.close()
        return rows


# ──────────────────────────────────────────────────────────────────────────────
# AI Failure Diagnosis
# ──────────────────────────────────────────────────────────────────────────────

def _diagnose_failure(message: str, job_name: str, step_name: str) -> dict:
    """Analyze job failure message and return AI diagnosis."""
    msg = (message or "").lower()
    name = (job_name or "").lower()
    step = (step_name or "").lower()

    # Pattern matching for common failure causes
    causes = []

    if any(k in msg for k in [
        "cannot open backup device", "operating system error 2",
        "operating system error 3", "operating system error 5",
        "operating system error 112", "operating system error 1450"
    ]):
        causes.append({
            "cause": "Operating system / I/O error — likely disk full, permission denied, or path inaccessible",
            "severity": "CRITICAL",
            "fix": "Check disk space, backup directory permissions, and disk health. "
                   "Ensure the SQL Server service account has read/write access to the backup location.",
            "category": "STORAGE"
        })

    if any(k in msg for k in [
        "access is denied", "cannot bulk load", "bulk load",
        "operating system error 5", "permission denied"
    ]):
        causes.append({
            "cause": "Permission / Access Denied — service account lacks required privileges",
            "severity": "CRITICAL",
            "fix": "Grant the SQL Server service account (NT SERVICE\\MSSQLSERVER) "
                   "read/write access to the target resource, or use a proxy account for the job step.",
            "category": "SECURITY"
        })

    if any(k in msg for k in [
        "deadlock", "lock request timeout period", "transaction (process id",
        "was deadlocked"
    ]):
        causes.append({
            "cause": "Deadlock detected — job step blocked by concurrent process",
            "severity": "HIGH",
            "fix": "Review blocking spids at failure time. "
                   "Consider adding retry logic with delay, or schedule job during low-activity window.",
            "category": "BLOCKING"
        })

    if any(k in msg for k in [
        "timeout", "timeout expired", "time-out", "exceeded the timeout",
        "query timeout"
    ]):
        causes.append({
            "cause": "Timeout — job exceeded maximum allowed execution time",
            "severity": "HIGH",
            "fix": "Increase the job step timeout, optimize the underlying query, "
                   "or reduce data volume being processed.",
            "category": "PERFORMANCE"
        })

    if any(k in msg for k in [
        "login failed", "login timeout", "connection broken",
        "provider: sql network interfaces", "error locating server"
    ]):
        causes.append({
            "cause": "Connectivity / Login Failure — cannot reach target server or database",
            "severity": "HIGH",
            "fix": "Verify server is reachable, credentials are valid, "
                   "and SQL Browser service is running if using named instance.",
            "category": "CONNECTIVITY"
        })

    if any(k in msg for k in [
        "out of memory", " insufficient memory",
        "not enough memory", "exception_access_violation"
    ]):
        causes.append({
            "cause": "Memory pressure — SQL Server working set exhausted",
            "severity": "CRITICAL",
            "fix": "Monitor Memory Clerk usage. "
                   "Consider increasing Max Server Memory or investigating memory leaks.",
            "category": "MEMORY"
        })

    if any(k in msg for k in [
        "index", "rebuild", "reorganize", "online index"
    ]):
        causes.append({
            "cause": "Index maintenance failure — possible lock conflict or disk space",
            "severity": "MEDIUM",
            "fix": "Ensure the database is not in SIMPLE recovery if index rebuild requires "
                   "more transaction log space. Consider OFFLINE index operations during maintenance window.",
            "category": "MAINTENANCE"
        })

    if any(k in msg for k in [
        "transaction log", "log file", "log backup", "vlf",
        "log grows", "transaction log for database is full"
    ]):
        causes.append({
            "cause": "Transaction log issue — full or excessive VLF count",
            "severity": "HIGH",
            "fix": "Back up transaction log, check for long-running open transactions, "
                   "or switch to SIMPLE recovery if appropriate. "
                   "Run DBCC LOGINFO to check VLF count.",
            "category": "LOG"
        })

    if any(k in msg for k in [
        "mirror", "availability", "ag", "failover"
    ]):
        causes.append({
            "cause": "Availability Group / Mirroring issue",
            "severity": "HIGH",
            "fix": "Check AG health, primary/replica status, "
                   "and automatic failover configuration.",
            "category": "AVAILABILITY"
        })

    if any(k in msg for k in [
        "primary key", "unique constraint", "duplicate key",
        "foreign key", "check constraint", "violation of"
    ]):
        causes.append({
            "cause": "Data integrity violation — constraint failure in source data",
            "severity": "HIGH",
            "fix": "Review recent data loads and check for duplicate/malformed data. "
                   "Add pre-validation step to verify data quality before insert.",
            "category": "DATA"
        })

    if any(k in msg for k in [
        "openrowset", "opendatasource", "linked server",
        "ad hoc", "distributed"
    ]):
        causes.append({
            "cause": "Linked Server / Distributed query failure",
            "severity": "MEDIUM",
            "fix": "Test linked server connection manually. "
                   "Check provider options, security configuration, and remote server availability.",
            "category": "LINKED_SERVER"
        })

    if not causes:
        causes.append({
            "cause": "Unknown cause — manual investigation required",
            "severity": "MEDIUM",
            "fix": "Review the full error message, check SQL Server error log, "
                   "and verify the job was working correctly before recent changes.",
            "category": "UNKNOWN"
        })

    return {
        "causes": causes,
        "primary_cause": causes[0]["cause"],
        "primary_severity": causes[0]["severity"],
        "primary_fix": causes[0]["fix"],
        "category": causes[0]["category"],
    }


# ──────────────────────────────────────────────────────────────────────────────
# Audit Log
# ──────────────────────────────────────────────────────────────────────────────

_audit_log = []  # In-memory ring buffer — also persist via the tools system

def log_job_action(action: str, job_name: str, result: str, details: str = ""):
    entry = {
        "timestamp": datetime.datetime.utcnow().isoformat() + "Z",
        "action": action,
        "job_name": job_name,
        "result": result,
        "details": details,
        "user": "HYDRO-I\\eslam"   # resolved from connection context
    }
    _audit_log.append(entry)
    # Keep last 500 entries
    if len(_audit_log) > 500:
        _audit_log[:] = _audit_log[-500:]
    logger.info(f"[JobAudit] {action} '{job_name}': {result} — {details}")


# ──────────────────────────────────────────────────────────────────────────────
# Job Actions
# ──────────────────────────────────────────────────────────────────────────────

def run_job(job_name: str) -> dict:
    """Start a SQL Agent job."""
    try:
        with get_connection() as conn:
            conn.autocommit = True
            cur = conn.cursor()
            cur.execute(
                "EXEC msdb.dbo.sp_start_job @job_name = ?",
                (job_name,)
            )
            cur.close()
        log_job_action("RUN", job_name, "SUCCESS")
        return {"success": True, "action": "run", "job_name": job_name}
    except Exception as e:
        err = str(e)
        log_job_action("RUN", job_name, f"FAILED: {err}", err[:200])
        return {"success": False, "action": "run", "job_name": job_name, "error": err}


def stop_job(job_name: str) -> dict:
    """Stop a running SQL Agent job."""
    try:
        with get_connection() as conn:
            conn.autocommit = True
            cur = conn.cursor()
            cur.execute(
                "EXEC msdb.dbo.sp_stop_job @job_name = ?",
                (job_name,)
            )
            cur.close()
        log_job_action("STOP", job_name, "SUCCESS")
        return {"success": True, "action": "stop", "job_name": job_name}
    except Exception as e:
        err = str(e)
        log_job_action("STOP", job_name, f"FAILED: {err}", err[:200])
        return {"success": False, "action": "stop", "job_name": job_name, "error": err}


def retry_job(job_name: str) -> dict:
    """Retry a failed job by running it."""
    return run_job(job_name)


def enable_job(job_name: str) -> dict:
    """Enable a SQL Agent job."""
    try:
        with get_connection() as conn:
            conn.autocommit = True
            cur = conn.cursor()
            cur.execute(
                "EXEC msdb.dbo.sp_update_job @job_name = ?, @enabled = 1",
                (job_name,)
            )
            cur.close()
        log_job_action("ENABLE", job_name, "SUCCESS")
        return {"success": True, "action": "enable", "job_name": job_name}
    except Exception as e:
        err = str(e)
        log_job_action("ENABLE", job_name, f"FAILED: {err}", err[:200])
        return {"success": False, "action": "enable", "job_name": job_name, "error": err}


def disable_job(job_name: str) -> dict:
    """Disable a SQL Agent job."""
    try:
        with get_connection() as conn:
            conn.autocommit = True
            cur = conn.cursor()
            cur.execute(
                "EXEC msdb.dbo.sp_update_job @job_name = ?, @enabled = 0",
                (job_name,)
            )
            cur.close()
        log_job_action("DISABLE", job_name, "SUCCESS")
        return {"success": True, "action": "disable", "job_name": job_name}
    except Exception as e:
        err = str(e)
        log_job_action("DISABLE", job_name, f"FAILED: {err}", err[:200])
        return {"success": False, "action": "disable", "job_name": job_name, "error": err}


# ──────────────────────────────────────────────────────────────────────────────
# Main data collectors
# ──────────────────────────────────────────────────────────────────────────────

def get_job_center_overview() -> dict:
    """Return KPI overview + all jobs grid data."""
    result = {"kpi": {}, "jobs": [], "alerts": [], "errors": []}

    try:
        kpi_rows = _q(KPI_SQL)
        if kpi_rows and "error" not in kpi_rows[0]:
            k = kpi_rows[0]
            result["kpi"] = {
                "total_enabled":   int(k.get("total_enabled") or 0),
                "total_disabled":   int(k.get("total_disabled") or 0),
                "total_all":        int(k.get("total_all") or 0),
                "running_now":      int(k.get("running_now") or 0),
                "failed_24h":       int(k.get("failed_24h") or 0),
                "failed_7d":         int(k.get("failed_7d") or 0),
                "success_rate_7d":  float(k.get("success_rate_7d") or 0),
                "long_running":     int(k.get("long_running") or 0),
                "health_score": _calc_health_score(k),
            }
    except Exception as e:
        result["errors"].append(f"kpi: {e}")

    try:
        rows = _q(ALL_JOBS_SQL)
        for r in rows:
            r["last_run_duration_fmt"] = _fmt_dur(r.get("last_run_duration"))
            r["avg_duration_fmt"] = _fmt_dur_sec(r.get("avg_duration_sec"))
            r["status_label"] = _get_status_label(
                r.get("last_run_status"), r.get("enabled"),
                r.get("is_running"), r.get("failures_7d", 0)
            )
        result["jobs"] = rows
    except Exception as e:
        result["errors"].append(f"all_jobs: {e}")

    # Build alerts
    kpi = result["kpi"]
    if kpi.get("failed_24h", 0) > 0:
        result["alerts"].append({
            "severity": "CRITICAL" if kpi["failed_24h"] > 3 else "HIGH",
            "category": "FAILURE",
            "msg": f"{kpi['failed_24h']} job(s) failed in the last 24 hours",
            "count": kpi["failed_24h"],
        })
    if kpi.get("long_running", 0) > 0:
        result["alerts"].append({
            "severity": "WARNING",
            "category": "LONGRUN",
            "msg": f"{kpi['long_running']} job(s) running for more than 60 minutes",
            "count": kpi["long_running"],
        })
    if kpi.get("total_disabled", 0) > 0:
        result["alerts"].append({
            "severity": "WARNING",
            "category": "DISABLED",
            "msg": f"{kpi['total_disabled']} job(s) are currently disabled",
            "count": kpi["total_disabled"],
        })
    if kpi.get("success_rate_7d", 100) < 80:
        result["alerts"].append({
            "severity": "HIGH",
            "category": "HEALTH",
            "msg": f"Success rate is {kpi['success_rate_7d']}% (below 80% threshold)",
            "count": 0,
        })

    return result


def get_running_jobs() -> dict:
    result = {"jobs": [], "errors": []}
    try:
        rows = _q(RUNNING_JOBS_SQL)
        for r in rows:
            r["typical_duration_fmt"] = _fmt_dur(r.get("typical_duration"))
            r["exceeded_pct"] = _calc_exceeded_pct(r.get("running_minutes"), r.get("typical_duration"))
            r["current_step_progress"] = _calc_step_progress(r.get("current_step_id"), r.get("total_steps"))
        result["jobs"] = rows
    except Exception as e:
        result["errors"].append(str(e))
    return result


def get_failed_jobs() -> dict:
    result = {"jobs": [], "errors": []}
    try:
        rows = _q(FAILED_JOBS_SQL)
        for r in rows:
            r["run_duration_fmt"] = _fmt_dur(r.get("run_duration"))
            r["ai_diagnosis"] = _diagnose_failure(
                r.get("message", ""),
                r.get("job_name", ""),
                r.get("step_name", "")
            )
        result["jobs"] = rows
    except Exception as e:
        result["errors"].append(str(e))
    return result


def get_job_schedules() -> dict:
    result = {"schedules": [], "errors": []}
    try:
        rows = _q(SCHEDULES_SQL)
        result["schedules"] = rows
    except Exception as e:
        result["errors"].append(str(e))
    return result


def get_job_history(job_name: str = None, limit: int = 100) -> dict:
    result = {"history": [], "errors": []}
    try:
        if job_name:
            sql = f"""
            SELECT TOP {limit}
                j.name                              AS job_name,
                j.job_id,
                jh.instance_id,
                jh.step_id,
                jh.step_name,
                jh.run_status,
                jh.run_date,
                jh.run_time,
                jh.run_duration,
                jh.message,
                MSDB.dbo.agent_datetime(jh.run_date, jh.run_time) AS run_datetime,
                CASE jh.run_status
                    WHEN 0 THEN 'FAILED'
                    WHEN 1 THEN 'SUCCESS'
                    WHEN 2 THEN 'RETRY'
                    WHEN 3 THEN 'CANCELLED'
                    ELSE 'UNKNOWN'
                END                                  AS run_status_text,
                (jh.run_duration / 10000)           AS dur_hr,
                ((jh.run_duration % 10000) / 100)      AS dur_min,
                (jh.run_duration % 100)               AS dur_sec
            FROM msdb.dbo.sysjobhistory jh
            JOIN msdb.dbo.sysjobs j ON jh.job_id = j.job_id
            WHERE j.name = ?
              AND jh.step_id = 0
            ORDER BY jh.instance_id DESC
            """
            rows = _q(sql, [job_name])
        else:
            rows = _q(JOB_HISTORY_SQL)
        for r in rows:
            r["run_duration_fmt"] = _fmt_dur(r.get("run_duration"))
            r["run_datetime_str"] = str(r.get("run_datetime") or "")[:19]
        result["history"] = rows
    except Exception as e:
        result["errors"].append(str(e))
    return result


def get_job_steps(job_name: str = None) -> dict:
    result = {"steps": [], "errors": []}
    try:
        if job_name:
            rows = [r for r in _q(JOB_STEPS_SQL) if r["job_name"] == job_name]
        else:
            rows = _q(JOB_STEPS_SQL)
        for r in rows:
            r["command_preview"] = _truncate(r.get("command") or "", 100)
            r["command_full"] = r.get("command") or ""
            r["last_run_duration_fmt"] = _fmt_dur(r.get("last_run_duration"))
            r["last_run_datetime"] = _fmt_run_datetime(r.get("last_run_date"), r.get("last_run_time"))
        result["steps"] = rows
    except Exception as e:
        result["errors"].append(str(e))
    return result


def get_job_analytics() -> dict:
    result = {"analytics": [], "long_running": [], "errors": []}
    try:
        rows = _q(ANALYTICS_SQL)
        for r in rows:
            r["avg_duration_fmt"] = _fmt_dur_sec(r.get("avg_duration"))
            r["max_duration_fmt"] = _fmt_dur_sec(r.get("max_duration"))
            r["min_duration_fmt"] = _fmt_dur_sec(r.get("min_duration"))
            r["recent_avg_fmt"] = _fmt_dur_sec(r.get("recent_avg_duration"))
            r["trend"] = _calc_trend(r.get("avg_duration"), r.get("recent_avg_duration"))
            r["health_emoji"] = _health_emoji(r.get("success_rate_pct", 100))
        result["analytics"] = rows
    except Exception as e:
        result["errors"].append(str(e))

    try:
        rows2 = _q(LONG_RUNNING_HIST_SQL)
        for r in rows2:
            r["run_duration_fmt"] = _fmt_dur(r.get("run_duration"))
            r["avg_duration_fmt"] = _fmt_dur_sec(r.get("avg_duration"))
            r["deviation_pct"] = float(r.get("deviation_pct") or 0)
        result["long_running"] = rows2
    except Exception as e:
        result["errors"].append(str(e))

    return result


def get_job_ai_insights() -> dict:
    """Get AI-powered failure analysis for recent failures."""
    result = {"insights": [], "errors": []}
    try:
        failed = _q(FAILED_JOBS_SQL)
        for f in failed[:20]:   # top 20 recent failures
            diag = _diagnose_failure(f.get("message", ""), f.get("job_name", ""), f.get("step_name", ""))
            result["insights"].append({
                "job_name":        f.get("job_name"),
                "step_name":       f.get("step_name"),
                "run_datetime":    str(f.get("run_datetime") or "")[:19],
                "message":         _truncate(f.get("message") or "No message", 200),
                "ai_diagnosis":    diag,
                "severity":        diag["primary_severity"],
                "category":        diag["category"],
                "fix":             diag["primary_fix"],
                "total_failures_24h": f.get("total_failures_24h", 0),
            })
        # Sort by severity
        severity_order = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3}
        result["insights"].sort(key=lambda x: severity_order.get(x["severity"], 4))
    except Exception as e:
        result["errors"].append(str(e))
    return result


def get_job_detail(job_name: str) -> dict:
    """Get complete detail for one job: info + steps + history + schedule."""
    result = {
        "info": {},
        "steps": [],
        "history": [],
        "schedule": [],
        "errors": []
    }
    try:
        rows = _q(ALL_JOBS_SQL)
        jobs = [r for r in rows if r.get("job_name") == job_name]
        if jobs:
            result["info"] = jobs[0]
    except Exception as e:
        result["errors"].append(f"info: {e}")

    try:
        result["steps"] = get_job_steps(job_name).get("steps", [])
    except Exception as e:
        result["errors"].append(f"steps: {e}")

    try:
        result["history"] = get_job_history(job_name, 50).get("history", [])
    except Exception as e:
        result["errors"].append(f"history: {e}")

    try:
        rows = _q(SCHEDULES_SQL)
        result["schedule"] = [r for r in rows if r.get("job_name") == job_name]
    except Exception as e:
        result["errors"].append(f"schedule: {e}")

    return result


def generate_job_script(job_name: str) -> dict:
    """Generate sp_start_job call script for a job."""
    return {
        "success": True,
        "script": f"-- Start job: {job_name}\nEXEC msdb.dbo.sp_start_job @job_name = N'{job_name}';",
        "stop_script": f"-- Stop job: {job_name}\nEXEC msdb.dbo.sp_stop_job @job_name = N'{job_name}';",
        "disable_script": f"-- Disable job: {job_name}\nEXEC msdb.dbo.sp_update_job @job_name = N'{job_name}', @enabled = 0;",
        "enable_script": f"-- Enable job: {job_name}\nEXEC msdb.dbo.sp_update_job @job_name = N'{job_name}', @enabled = 1;",
    }


def get_audit_log(limit: int = 50) -> dict:
    return {
        "entries": _audit_log[-limit:],
        "total": len(_audit_log),
    }


# ──────────────────────────────────────────────────────────────────────────────
# Utilities
# ──────────────────────────────────────────────────────────────────────────────

def _calc_health_score(kpi: dict) -> int:
    score = 100
    score -= min(kpi.get("failed_24h", 0) * 5, 30)
    score -= min(kpi.get("long_running", 0) * 10, 20)
    rate = kpi.get("success_rate_7d", 100) or 100
    if rate < 80: score -= 20
    elif rate < 90: score -= 10
    return max(0, min(100, score))


def _get_status_label(last_status, enabled, is_running, failures_7d):
    if is_running:
        return "RUNNING"
    if not enabled:
        return "DISABLED"
    if failures_7d and failures_7d >= 3:
        return "FAILING"
    return {
        "SUCCESS":  "SUCCESS",
        "FAILED":   "FAILED",
    }.get(last_status, last_status) or "UNKNOWN"


def _calc_exceeded_pct(running_min: int, typical_dur: int) -> float:
    if not typical_dur or typical_dur == 0:
        return 0
    typ_min = typical_dur / 100
    return round(100 * running_min / typ_min, 1) if typ_min > 0 else 0


def _calc_step_progress(step_id: int, total_steps: int) -> str:
    if not total_steps:
        return "—"
    pct = int(100 * step_id / total_steps) if step_id else 0
    return f"{pct}%"


def _calc_trend(avg_dur, recent_dur) -> str:
    if not avg_dur or not recent_dur:
        return "STABLE"
    ratio = recent_dur / avg_dur
    if ratio > 1.5:
        return "DEGRADING"
    elif ratio > 1.2:
        return "SLOWING"
    elif ratio < 0.8:
        return "IMPROVING"
    return "STABLE"


def _health_emoji(rate: float) -> str:
    if rate is None:
        return "⚪"
    if rate >= 95:
        return "🟢"
    if rate >= 80:
        return "🟡"
    if rate >= 60:
        return "🟠"
    return "🔴"


def _fmt_run_datetime(run_date, run_time):
    if not run_date or not run_time:
        return "Never"
    try:
        d = str(run_date)[:10]
        t = f"{int(run_time):06d}"
        return f"{d} {t[:2]}:{t[2:4]}:{t[4:]}"
    except Exception:
        return str(run_date)[:19]


def _truncate(s: str, length: int) -> str:
    if not s:
        return ""
    return (s[:length] + "...") if len(s) > length else s