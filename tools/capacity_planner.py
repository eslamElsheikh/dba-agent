"""
Capacity Planner Tool — Enterprise Edition
==========================================
Analyzes storage, forecasts growth, reclaims space, manages files,
and provides cleanup recommendations.
"""

from datetime import datetime, timedelta
from tools.db_pool import get_connection


def _rows_to_dicts(rows, cols):
    result = []
    for row in rows:
        clean = {}
        for k, v in zip(cols, row):
            clean[k] = v.isoformat() if hasattr(v, 'isoformat') else v
        result.append(clean)
    return result


def _q(sql, params=None) -> list:
    try:
        with get_connection() as conn:
            cur = conn.cursor()
            cur.execute(sql, params or [])
            cols = [d[0] for d in cur.description]
            rows = _rows_to_dicts(cur.fetchall(), cols)
            cur.close()
            return rows
    except Exception as e:
        return [{"error": str(e)}]


def _qx(sql, params=None) -> dict:
    """Execute and return single row as dict."""
    rows = _q(sql, params)
    if rows and isinstance(rows[0], dict) and "error" in rows[0]:
        return rows[0]
    return rows[0] if rows else {}


def _qx_list(sql, params=None) -> list:
    """Execute and return all rows."""
    return _q(sql, params)


# ─── 1. Top Tables by Size ────────────────────────────────────────────────────
TOP_TABLES_SQL = """
SELECT TOP 50
    s.name                                                     AS schema_name,
    t.name                                                     AS table_name,
    p.rows                                                     AS row_count,
    CAST(SUM(a.total_pages)  * 8.0 / 1024 AS DECIMAL(10,2))  AS total_mb,
    CAST(SUM(a.used_pages)   * 8.0 / 1024 AS DECIMAL(10,2))  AS used_mb,
    CAST(SUM(a.data_pages)   * 8.0 / 1024 AS DECIMAL(10,2))  AS data_mb,
    CAST((SUM(a.total_pages) - SUM(a.used_pages)) * 8.0 / 1024 AS DECIMAL(10,2)) AS unused_mb,
    t.create_date,
    t.modify_date
FROM sys.tables          t
JOIN sys.schemas         s  ON t.schema_id      = s.schema_id
JOIN sys.indexes         i  ON t.object_id      = i.object_id
JOIN sys.partitions      p  ON i.object_id      = p.object_id AND i.index_id = p.index_id
JOIN sys.allocation_units a ON p.partition_id   = a.container_id
WHERE i.index_id <= 1
GROUP BY s.name, t.name, p.rows, t.create_date, t.modify_date
ORDER BY total_mb DESC
"""

# ─── 2. Largest Indexes ────────────────────────────────────────────────────────
LARGEST_INDEXES_SQL = """
SELECT TOP 50
    s.name                                                      AS schema_name,
    OBJECT_NAME(i.object_id)                                    AS table_name,
    i.name                                                      AS index_name,
    i.type_desc                                                 AS index_type,
    p.rows                                                      AS table_rows,
    CAST(SUM(a.total_pages) * 8.0 / 1024 AS DECIMAL(10,2))     AS total_mb,
    CAST(SUM(a.used_pages)  * 8.0 / 1024 AS DECIMAL(10,2))     AS used_mb,
    CAST((SUM(a.total_pages) - SUM(a.used_pages)) * 8.0 / 1024 AS DECIMAL(10,2)) AS unused_mb,
    i.fill_factor,
    i.is_primary_key,
    i.is_unique
FROM sys.indexes         i
JOIN sys.partitions       p ON i.object_id = p.object_id AND i.index_id = p.index_id
JOIN sys.allocation_units a ON p.partition_id = a.container_id
JOIN sys.schemas          s ON OBJECT_SCHEMA_NAME(i.object_id) = s.name
WHERE i.object_id > 100
GROUP BY s.name, i.object_id, i.name, i.type_desc, p.rows, i.fill_factor, i.is_primary_key, i.is_unique
HAVING SUM(a.total_pages) * 8.0 / 1024 > 0.5
ORDER BY total_mb DESC
"""

# ─── 3. Unused Indexes (reads=0, writes>0) ────────────────────────────────────
UNUSED_INDEXES_SQL = """
SELECT TOP 30
    OBJECT_SCHEMA_NAME(i.object_id)                             AS schema_name,
    OBJECT_NAME(i.object_id)                                    AS table_name,
    i.name                                                      AS index_name,
    i.type_desc                                                 AS index_type,
    CAST(SUM(a.total_pages) * 8.0 / 1024 AS DECIMAL(10,2))     AS size_mb,
    SUM(user_seeks)                                             AS user_seeks,
    SUM(user_scans)                                             AS user_scans,
    SUM(user_lookups)                                           AS user_lookups,
    SUM(user_updates)                                           AS user_updates,
    i.is_primary_key,
    ISNULL(CAST(x.record_count AS BIGINT), 0)                  AS record_count
FROM sys.indexes         i
JOIN sys.partitions       p ON i.object_id = p.object_id AND i.index_id = p.index_id
JOIN sys.allocation_units a ON p.partition_id = a.container_id
LEFT JOIN (
    SELECT object_id, index_id, SUM(user_seeks) AS user_seeks,
           SUM(user_scans) AS user_scans, SUM(user_lookups) AS user_lookups,
           SUM(user_updates) AS user_updates
    FROM sys.dm_db_index_usage_stats
    WHERE database_id = DB_ID()
    GROUP BY object_id, index_id
) x ON i.object_id = x.object_id AND i.index_id = x.index_id
WHERE i.object_id > 100 AND i.is_primary_key = 0 AND i.is_unique_constraint = 0
GROUP BY i.object_id, i.name, i.type_desc, i.is_primary_key, x.record_count
HAVING SUM(user_seeks) = 0 AND SUM(user_scans) = 0
   AND SUM(user_updates) > 0
ORDER BY size_mb DESC
"""

# ─── 4. Unused / Stale Tables (no reads since last restart or stats update) ────
STALE_TABLES_SQL = """
SELECT TOP 30
    s.name                                                     AS schema_name,
    t.name                                                     AS table_name,
    p.rows                                                     AS row_count,
    CAST(SUM(a.total_pages) * 8.0 / 1024 AS DECIMAL(10,2))    AS total_mb,
    STATS_DATE(t.object_id, NULL)                               AS last_stats_update,
    ISNULL(
        (SELECT MAX(last_user_seek + last_user_scan + last_user_update)
         FROM sys.dm_db_index_usage_stats WHERE object_id = t.object_id), 0
    )                                                          AS last_access,
    t.modify_date                                              AS last_modified
FROM sys.tables          t
JOIN sys.schemas         s ON t.schema_id = s.schema_id
JOIN sys.indexes         i ON t.object_id = i.object_id
JOIN sys.partitions      p ON i.object_id = p.object_id AND i.index_id = p.index_id
JOIN sys.allocation_units a ON p.partition_id = a.container_id
WHERE i.index_id <= 1
GROUP BY s.name, t.name, p.rows, t.object_id, t.modify_date
HAVING p.rows > 0
ORDER BY total_mb DESC
"""

# ─── 5. DB Files (detailed) ───────────────────────────────────────────────────
DB_FILES_SQL = """
SELECT
    DB_NAME()              AS database_name,
    name                   AS logical_name,
    type_desc,
    physical_name,
    CAST(size  * 8.0 / 1024                        AS DECIMAL(12,2)) AS current_mb,
    CAST(max_size * 8.0 / 1024                     AS DECIMAL(12,2)) AS max_mb,
    CAST(FILEPROPERTY(name,'SpaceUsed') * 8.0/1024 AS DECIMAL(12,2)) AS used_mb,
    CAST((size - FILEPROPERTY(name,'SpaceUsed')) * 8.0 / 1024 AS DECIMAL(12,2)) AS free_mb,
    CAST(100.0 * FILEPROPERTY(name,'SpaceUsed') / NULLIF(size,0) AS DECIMAL(5,2)) AS used_pct,
    CASE WHEN is_percent_growth = 1
        THEN 'Percent: ' + CAST(growth AS VARCHAR) + '%'
        ELSE 'Fixed: ' + CAST(growth * 8.0 / 1024 AS VARCHAR) + ' MB'
    END AS autogrowth_setting,
    is_percent_growth,
    CAST(CASE WHEN is_percent_growth = 1
              THEN size * CAST(growth AS FLOAT) / 100.0 * 8.0 / 1024
              ELSE growth * 8.0 / 1024
         END AS DECIMAL(10,2))                    AS growth_amount_mb,
    CASE WHEN max_size < 0 THEN 'UNLIMITED'
         WHEN (CAST(max_size AS BIGINT) - CAST(size AS BIGINT)) < 5242880
              THEN 'NEAR_LIMIT'
         ELSE 'OK'
    END                                            AS space_status,
    state_desc
FROM sys.database_files
WHERE type <= 1
ORDER BY type_desc, size DESC
"""

# ─── 6. Filegroup Usage ────────────────────────────────────────────────────────
FILEGROUP_SQL = """
SELECT
    fg.name                                                    AS filegroup_name,
    fg.type_desc                                               AS filegroup_type,
    CAST(SUM(f.size * 8.0 / 1048576) AS DECIMAL(12,2))        AS total_size_gb,
    CAST(SUM(FILEPROPERTY(f.name,'SpaceUsed') * 8.0 / 1048576) AS DECIMAL(12,2)) AS used_gb,
    CAST(SUM(f.size * 8.0 / 1048576) -
         SUM(FILEPROPERTY(f.name,'SpaceUsed') * 8.0 / 1048576) AS DECIMAL(12,2)) AS free_gb,
    COUNT(f.file_id)                                           AS file_count,
    fg.is_read_only
FROM sys.filegroups fg
JOIN sys.database_files f ON fg.data_space_id = f.data_space_id
GROUP BY fg.name, fg.type_desc, fg.is_read_only
ORDER BY total_size_gb DESC
"""

# ─── 7. TempDB Usage ───────────────────────────────────────────────────────────
TEMPDB_SQL = """
SELECT
    s.session_id,
    s.login_name,
    s.host_name,
    s.program_name,
    DB_NAME(requests.database_id)                              AS database_name,
    CAST(tsu.user_objects_alloc_page_count * 8.0 / 1024 AS DECIMAL(10,2))  AS user_obj_mb,
    CAST(tsu.internal_objects_alloc_page_count * 8.0 / 1024 AS DECIMAL(10,2)) AS internal_obj_mb,
    CAST((tsu.user_objects_alloc_page_count + tsu.internal_objects_alloc_page_count) * 8.0/1024 AS DECIMAL(10,2)) AS total_mb,
    tsu.user_objects_dealloc_page_count,
    tsu.internal_objects_dealloc_page_count
FROM sys.dm_db_session_space_usage tsu
JOIN sys.dm_exec_sessions           s ON tsu.session_id = s.session_id
LEFT JOIN sys.dm_exec_requests requests ON s.session_id = requests.session_id
WHERE tsu.database_id = 2
  AND (tsu.user_objects_alloc_page_count + tsu.internal_objects_alloc_page_count) > 0
ORDER BY total_mb DESC
"""

# ─── 8. VLF Count ──────────────────────────────────────────────────────────────
VLF_SQL = """
SELECT
    COUNT(*)     AS vlf_count,
    CAST(MAX(vlf_size_mb) AS DECIMAL(10,2))                   AS largest_vlf_mb,
    SUM(CASE WHEN vlf_active = 1 THEN 1 ELSE 0 END)         AS active_vlf,
    SUM(CASE WHEN vlf_active = 0 THEN 1 ELSE 0 END)         AS inactive_vlf,
    DB_NAME()                                                  AS database_name,
    CASE
        WHEN COUNT(*) > 1000 THEN 'CRITICAL'
        WHEN COUNT(*) > 200  THEN 'HIGH'
        WHEN COUNT(*) > 50   THEN 'MODERATE'
        ELSE 'OK'
    END AS assessment
FROM sys.dm_db_log_info(DB_ID())
"""

# ─── 9. All DBs VLF Count ──────────────────────────────────────────────────────
ALL_DBS_VLF_SQL = """
DECLARE @results TABLE (db_name NVARCHAR(128), vlf_count INT, status NVARCHAR(50))
DECLARE @sql NVARCHAR(MAX), @db NVARCHAR(128)
DECLARE db_cursor CURSOR FOR
    SELECT name FROM sys.databases WHERE state = 0 AND name NOT IN ('tempdb')
OPEN db_cursor
FETCH NEXT FROM db_cursor INTO @db
WHILE @@FETCH_STATUS = 0
BEGIN
    SET @sql = N'USE [' + @db + N']; DECLARE @t TABLE(c INT); INSERT @t EXEC(''DBCC LOGINFO''); SELECT @v = COUNT(*) FROM @t; SET @v = (SELECT COUNT(*) FROM @t)'
    SET @sql = N'INSERT INTO @results SELECT ''' + @db + ''', COUNT(*), CASE WHEN COUNT(*) > 200 THEN ''HIGH'' ELSE ''OK'' END FROM (SELECT 1 FROM ' + QUOTENAME(@db) + N'..sys.objects CROSS APPLY (DBCC LOGINFO) AS LOGINFO) t'
    BEGIN TRY
        INSERT INTO @results (db_name, vlf_count, status)
        EXEC sp_executesql @sql
    END TRY BEGIN CATCH END CATCH
    FETCH NEXT FROM db_cursor INTO @db
END
CLOSE db_cursor
DEALLOCATE db_cursor
SELECT db_name, vlf_count, status FROM @results ORDER BY vlf_count DESC
"""

# ─── 10. Storage Growth History (approximated from file sizes over time) ────────
GROWTH_SNAPSHOT_SQL = """
-- Get approximate daily growth from backup history (backup size trend)
SELECT TOP 30
    bs.database_name,
    CAST(bs.backup_size / 1073741824.0 AS DECIMAL(10,2)) AS backup_size_gb,
    bs.backup_start_date,
    bs.type,
    DATEDIFF(DAY, LAG(bs.backup_start_date) OVER(PARTITION BY bs.database_name, bs.type ORDER BY bs.backup_start_date), bs.backup_start_date) AS days_between,
    CAST((bs.backup_size - LAG(bs.backup_size) OVER(PARTITION BY bs.database_name, bs.type ORDER BY bs.backup_start_date)) / 1073741824.0 AS DECIMAL(10,2)) AS daily_growth_gb
FROM msdb.dbo.backupset bs
WHERE bs.backup_start_date >= DATEADD(DAY, -60, GETDATE())
  AND bs.type = 'D'
ORDER BY bs.database_name, bs.backup_start_date DESC
"""

# ─── 11. Cleanup Recommendations ──────────────────────────────────────────────
CLEANUP_RECS_SQL = """
SELECT
    OBJECT_SCHEMA_NAME(i.object_id)                            AS schema_name,
    OBJECT_NAME(i.object_id)                                   AS table_name,
    i.name                                                      AS index_name,
    i.type_desc                                                 AS index_type,
    CAST(SUM(a.total_pages) * 8.0 / 1024 AS DECIMAL(10,2))     AS size_mb,
    SUM(user_seeks + user_scans)                                AS total_reads,
    SUM(user_updates)                                            AS total_writes,
    ISNULL(CAST(x.record_count AS BIGINT), 0)                   AS record_count,
    STATS_DATE(i.object_id, NULL)                              AS last_stats_update,
    i.is_primary_key,
    CASE WHEN SUM(user_seeks + user_scans) = 0 AND SUM(user_updates) > 0
         THEN 'DROP_CANDIDATE'
         WHEN SUM(user_seeks + user_scans) < 10 AND SUM(user_updates) > 1000
         THEN 'REVIEW_CANDIDATE'
         ELSE 'OK'
    END AS recommendation
FROM sys.indexes i
JOIN sys.partitions  p ON i.object_id = p.object_id AND i.index_id = p.index_id
JOIN sys.allocation_units a ON p.partition_id = a.container_id
LEFT JOIN (
    SELECT object_id, index_id,
           SUM(user_seeks) AS user_seeks, SUM(user_scans) AS user_scans,
           SUM(user_updates) AS user_updates
    FROM sys.dm_db_index_usage_stats
    WHERE database_id = DB_ID()
    GROUP BY object_id, index_id
) x ON i.object_id = x.object_id AND i.index_id = x.index_id
WHERE i.object_id > 100 AND i.is_primary_key = 0
GROUP BY i.object_id, i.name, i.type_desc, x.record_count
HAVING SUM(a.total_pages) * 8.0 / 1024 > 0.1
ORDER BY size_mb DESC
"""

# ─── 12. Archive Candidates (tables with very old data) ───────────────────────
ARCHIVE_CANDIDATES_SQL = """
SELECT TOP 20
    s.name                                                     AS schema_name,
    t.name                                                     AS table_name,
    p.rows                                                     AS current_rows,
    CAST(SUM(a.total_pages) * 8.0 / 1024 AS DECIMAL(10,2))    AS total_mb,
    ISNULL(CAST(
        (SELECT TOP 1 modification_counter FROM sys.dm_db_stats_properties(i.object_id, i.index_id)
         WHERE i.index_id > 0) AS BIGINT), 0)                  AS rows_modified,
    i.name                                                     AS index_name,
    t.modify_date,
    CASE WHEN t.modify_date < DATEADD(YEAR, -1, GETDATE()) THEN 'ARCHIVE_CANDIDATE'
         WHEN t.modify_date < DATEADD(MONTH, -6, GETDATE()) THEN 'REVIEW_CANDIDATE'
         ELSE 'ACTIVE'
    END AS archive_tier
FROM sys.tables          t
JOIN sys.schemas         s ON t.schema_id = s.schema_id
JOIN sys.indexes         i ON t.object_id = i.object_id
JOIN sys.partitions      p ON i.object_id = p.object_id AND i.index_id = p.index_id
JOIN sys.allocation_units a ON p.partition_id = a.container_id
WHERE i.index_id <= 1
GROUP BY s.name, t.name, p.rows, t.object_id, i.name, t.modify_date
HAVING p.rows > 1000
ORDER BY total_mb DESC
"""

# ─── 13. Autogrowth Events from Default Trace ─────────────────────────────────
AUTOGROWTH_SQL = """
-- Autogrowth events from default trace (last 7 days)
SELECT TOP 50
    OBJECTNAME      AS object_name,
    EventClass      AS event_type,
    CAST(Duration/1000 AS DECIMAL(10,0)) AS duration_ms,
    StartTime,
    EndTime,
    CAST(IntegerData*8.0/1024 AS DECIMAL(10,2)) AS growth_mb,
    TextData
FROM ::fn_trace_gettable(
    (SELECT TOP 1 value FROM sys.fn_trace_getinfo(NULL) WHERE property = 2), DEFAULT
)
WHERE EventClass IN (92, 93) -- Data file growth, Log file growth
  AND StartTime >= DATEADD(DAY, -7, GETDATE())
ORDER BY StartTime DESC
"""

# ─── 14. Database Filegroup Space Summary ─────────────────────────────────────
DB_SUMMARY_SQL = """
SELECT
    DB_NAME()                                          AS database_name,
    CAST(SUM(CASE WHEN type = 0 THEN size*8.0/1048576 ELSE 0 END) AS DECIMAL(12,2)) AS data_size_gb,
    CAST(SUM(CASE WHEN type = 1 THEN size*8.0/1048576 ELSE 0 END) AS DECIMAL(12,2)) AS log_size_gb,
    CAST(SUM(size*8.0/1048576) AS DECIMAL(12,2))      AS total_size_gb,
    CAST(SUM(FILEPROPERTY(name,'SpaceUsed')*8.0/1048576) AS DECIMAL(12,2)) AS data_used_gb,
    recovery_model_desc
FROM sys.database_files df
CROSS JOIN (SELECT TOP 1 recovery_model_desc FROM sys.databases WHERE database_id = DB_ID()) r
WHERE type <= 1
GROUP BY recovery_model_desc
"""

# ─── Forecast ─────────────────────────────────────────────────────────────────

def forecast_storage(current_mb: float, used_pct: float, growth_rate_pct: float = 5.0,
                     max_mb: float = None, snapshot_days: list = None) -> dict:
    """
    Linear + optional snapshot-based forecast.
    Uses linear from growth_rate_pct, or averages snapshot_days if provided.
    """
    if current_mb <= 0:
        return {"months_to_90pct": None, "months_to_full": None,
                "months_to_70pct": None, "daily_growth_mb": None,
                "projections": []}

    available_mb = max_mb if max_mb and max_mb > 0 else current_mb * 3
    used_mb = current_mb * (used_pct / 100.0)
    free_mb = current_mb - used_mb

    # If snapshot days provided, estimate growth rate
    if snapshot_days and len(snapshot_days) >= 2:
        oldest = snapshot_days[0]
        newest = snapshot_days[-1]
        if oldest and newest and oldest > 0:
            days_span = len(snapshot_days)
            growth_mb = (newest - oldest) / days_span if days_span > 0 else 0
            daily_growth = growth_mb
            monthly_growth = growth_mb * 30
        else:
            monthly_growth = used_mb * (growth_rate_pct / 100.0)
            daily_growth = monthly_growth / 30
    else:
        monthly_growth = used_mb * (growth_rate_pct / 100.0)
        daily_growth = monthly_growth / 30

    projections = []
    months_to_90 = months_to_full = months_to_70 = None

    for m in range(1, 61):
        projected = used_mb + monthly_growth * m
        pct = 100.0 * projected / available_mb if available_mb > 0 else 0
        projections.append({
            "month": m,
            "projected_used_mb": round(projected, 1),
            "projected_pct": round(pct, 1),
            "free_mb": round(available_mb - projected, 1),
        })
        if months_to_70 is None and pct >= 70:
            months_to_70 = m
        if months_to_90 is None and pct >= 90:
            months_to_90 = m
        if months_to_full is None and projected >= available_mb:
            months_to_full = m

    return {
        "current_used_mb":   round(used_mb, 1),
        "current_free_mb":  round(free_mb, 1),
        "daily_growth_mb":  round(daily_growth, 2),
        "monthly_growth_mb": round(monthly_growth, 1),
        "months_to_70pct":  months_to_70,
        "months_to_90pct":  months_to_90,
        "months_to_full":   months_to_full,
        "projections":      projections[:12],
    }


# ─── Shrink Operations ────────────────────────────────────────────────────────

def _exec_sql(sql: str) -> dict:
    """Execute DDL/DML and return result."""
    try:
        with get_connection() as conn:
            cur = conn.cursor()
            cur.execute(sql)
            conn.commit()
            cur.close()
        return {"success": True, "sql": sql}
    except Exception as e:
        return {"success": False, "error": str(e)}


def _exec_no_tx(sql: str) -> dict:
    """Execute DDL that cannot run inside a transaction (DBCC SHRINKFILE, etc.)."""
    try:
        with get_connection() as conn:
            conn.autocommit = True
            cur = conn.cursor()
            cur.execute(sql)
            cur.close()
        return {"success": True, "sql": sql}
    except Exception as e:
        return {"success": False, "error": str(e)}


def shrink_data_file(target_file: str, target_size_mb: int = None,
                      shrink_type: str = "TRUNCATE_ONLY") -> dict:
    """
    Shrink a data file.
    shrink_type: TRUNCATE_ONLY (safe, reclaims free space at end),
                 EMPTYFILE (moves data to other files in FG, then can remove file)
    """
    target_size_str = f", {target_size_mb}" if target_size_mb else ""
    sql = f"DBCC SHRINKFILE(N'{target_file}'{target_size_str})"
    result = _exec_no_tx(sql)
    result["operation"] = "shrink_data_file"
    result["file"] = target_file
    result["type"] = shrink_type
    result["warning"] = (
        "⚠️ After shrinking data files, index fragmentation will increase. "
        "Run index rebuild/reorganize on affected tables to restore performance."
    )
    return result


def shrink_log_file(target_file: str = None, target_size_mb: int = None) -> dict:
    """
    Shrink a log file. target_size_mb is optional (SQL Server chooses if omitted).
    """
    if target_file:
        target_str = f", {target_size_mb}" if target_size_mb else ""
        sql = f"DBCC SHRINKFILE(N'{target_file}'{target_str})"
    else:
        sql = "DBCC SHRINKFILE (2)"  # 2 = current log file
    result = _exec_no_tx(sql)
    result["operation"] = "shrink_log_file"
    result["file"] = target_file or "current_log"
    result["warning"] = (
        "⚠️ Log shrink is normally unnecessary. "
        "Check for active transactions or VLF fragmentation if log is unexpectedly large. "
        "Ensure log backup chain is intact for FULL recovery model databases."
    )
    return result


def empty_file(target_file: str) -> dict:
    """
    EMPTYFILE: migrates all data from specified file to other files in same filegroup.
    After emptying, file can be dropped with ALTER DATABASE REMOVE FILE.
    """
    sql = f"DBCC SHRINKFILE(N'{target_file}', EMPTYFILE)"
    result = _exec_no_tx(sql)
    result["operation"] = "empty_file"
    result["file"] = target_file
    result["warning"] = (
        "✅ Data moved to other files in the filegroup. "
        "Run ALTER DATABASE REMOVE FILE to remove the empty file. "
        "Rebuild indexes on affected tables afterward."
    )
    return result


def get_shrink_estimate(target_file: str) -> dict:
    """
    Estimate reclaimable space from a file shrink.
    Uses DBCC SHOWFILESTATS to get used pages.
    """
    try:
        with get_connection() as conn:
            cur = conn.cursor()
            cur.execute(f"DBCC SHOWFILESTATS(N'{target_file}')")
            cols = [d[0] for d in cur.description]
            rows = _rows_to_dicts(cur.fetchall(), cols)
            cur.close()
        if rows:
            used_mb = float(rows[0].get('UsedPages', 0) or 0) * 8.0 / 1024
            return {
                "file_name": target_file,
                "used_mb": round(used_mb, 2),
                "estimate_note": f"Estimated reclaimable: {used_mb} MB of current file size"
            }
        return {"error": "Could not get shrink estimate"}
    except Exception as e:
        return {"error": str(e)}


# ─── File Management ───────────────────────────────────────────────────────────

def grow_data_file(target_file: str, additional_mb: int) -> dict:
    """Grow a data file by specified MB."""
    sql = f"ALTER DATABASE CURRENT MODIFY FILE (NAME = N'{target_file}', SIZE = {additional_mb}MB)"
    result = _exec_no_tx(sql)
    result["operation"] = "grow_data_file"
    result["file"] = target_file
    result["added_mb"] = additional_mb
    return result


def get_autogrowth_settings() -> list:
    """Get autogrowth settings for all DBs."""
    return _q("""
SELECT
    DB_NAME(mf.database_id) AS database_name,
    mf.name                 AS logical_name,
    mf.type_desc,
    mf.size * 8.0 / 1024   AS current_size_mb,
    CASE mf.is_percent_growth
        WHEN 1 THEN 'Percent: ' + CAST(mf.growth AS VARCHAR) + '%'
        ELSE 'Fixed: ' + CAST(mf.growth * 8.0 / 1024 AS VARCHAR) + ' MB'
    END AS autogrowth,
    CASE WHEN mf.max_size < 0 THEN 'UNLIMITED'
         ELSE CAST(mf.max_size * 8.0 / 1024 AS VARCHAR) + ' MB'
    END AS max_size,
    mf.is_percent_growth,
    CAST(CASE WHEN mf.is_percent_growth = 1
              THEN mf.size * CAST(mf.growth AS FLOAT) / 100.0 * 8.0 / 1024
              ELSE mf.growth * 8.0 / 1024
         END AS DECIMAL(10,2)) AS next_growth_mb
FROM sys.master_files mf
WHERE mf.type <= 1
ORDER BY database_name, mf.type
""")


# ─── Main Collector ────────────────────────────────────────────────────────────

def collect_capacity_snapshot() -> dict:
    result = {
        "top_tables":        [],
        "largest_indexes":   [],
        "unused_indexes":     [],
        "stale_tables":       [],
        "db_files":           [],
        "filegroups":         [],
        "tempdb_usage":       [],
        "vlf_info":           [],
        "cleanup_recs":       [],
        "archive_candidates": [],
        "autogrowth":         [],
        "growth_history":     [],
        "forecasts":          [],
        "alerts":             [],
        "db_summary":         {},
        "errors":             [],
        "collected_at":       datetime.utcnow().isoformat(),
    }

    queries = {
        "top_tables":         TOP_TABLES_SQL,
        "largest_indexes":    LARGEST_INDEXES_SQL,
        "unused_indexes":     UNUSED_INDEXES_SQL,
        "stale_tables":       STALE_TABLES_SQL,
        "db_files":          DB_FILES_SQL,
        "filegroups":        FILEGROUP_SQL,
        "tempdb_usage":      TEMPDB_SQL,
        "vlf_info":          VLF_SQL,
        "cleanup_recs":      CLEANUP_RECS_SQL,
        "archive_candidates":ARCHIVE_CANDIDATES_SQL,
    }

    for key, sql in queries.items():
        try:
            result[key] = _q(sql)
        except Exception as e:
            result["errors"].append(f"{key}: {str(e)}")

    # DB summary
    try:
        result["db_summary"] = _qx(DB_SUMMARY_SQL)
    except Exception as e:
        result["errors"].append(f"db_summary: {str(e)}")

    # Autogrowth
    try:
        result["autogrowth"] = get_autogrowth_settings()
    except Exception as e:
        result["errors"].append(f"autogrowth: {str(e)}")

    # Growth history from backups
    try:
        result["growth_history"] = _q(GROWTH_SNAPSHOT_SQL)
    except Exception as e:
        result["errors"].append(f"growth_history: {str(e)}")

    # ── Generate forecasts for each data file ─────────────────────────────────
    for f in result.get("db_files", []):
        if f.get("type_desc") in ("ROWS", "DATA"):
            fc = forecast_storage(
                current_mb=float(f.get("current_mb", 0) or 0),
                used_pct=float(f.get("used_pct", 0) or 0),
                growth_rate_pct=5.0,
                max_mb=float(f.get("max_mb", 0) or 0) if f.get("max_mb") else None,
            )
            fc["file_name"] = f.get("logical_name", "")
            fc["file_type"] = f.get("type_desc", "")
            result["forecasts"].append(fc)

            if fc.get("months_to_90pct") and fc["months_to_90pct"] < 3:
                result["alerts"].append({
                    "severity": "CRITICAL",
                    "category": "storage",
                    "msg": f"File '{fc['file_name']}' will hit 90% in ~{fc['months_to_90pct']} month(s)"
                })
            elif fc.get("months_to_90pct") and fc["months_to_90pct"] < 6:
                result["alerts"].append({
                    "severity": "WARNING",
                    "category": "storage",
                    "msg": f"File '{fc['file_name']}' will hit 90% in ~{fc['months_to_90pct']} month(s)"
                })

    # VLF alerts
    for v in result.get("vlf_info", []):
        count = v.get("vlf_count", 0)
        if count > 1000:
            result["alerts"].append({
                "severity": "CRITICAL",
                "category": "vlf",
                "msg": f"VLF count {count} is CRITICAL — recommend log shrink and rebuild"
            })
        elif count > 200:
            result["alerts"].append({
                "severity": "WARNING",
                "category": "vlf",
                "msg": f"VLF count {count} is HIGH — consider log maintenance"
            })

    # Unused index alerts
    unused_count = len(result.get("unused_indexes", []))
    if unused_count > 5:
        result["alerts"].append({
            "severity": "WARNING",
            "category": "indexes",
            "msg": f"{unused_count} unused indexes found — consider dropping to reduce write overhead"
        })

    # Space near limit
    for f in result.get("db_files", []):
        if f.get("space_status") == "NEAR_LIMIT":
            result["alerts"].append({
                "severity": "CRITICAL",
                "category": "storage",
                "msg": f"File '{f.get('logical_name','')}' is near max size limit"
            })

    return result
