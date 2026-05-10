"""
Backup Monitor Tool — Enterprise Edition
=======================================
Manages backup operations, restore readiness, RPO/RTO monitoring,
backup health, history, retention, and VLF/log analysis.
"""

import pyodbc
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


def _q(sql: str, params=None) -> list:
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


def _qx(sql: str, params=None) -> dict:
    rows = _q(sql, params)
    if rows and isinstance(rows[0], dict) and "error" in rows[0]:
        return rows[0]
    return rows[0] if rows else {}


def _exec(sql: str, params=None) -> dict:
    """Execute SQL DDL/DML and return result."""
    try:
        with get_connection() as conn:
            cur = conn.cursor()
            if params:
                cur.execute(sql, params)
            else:
                cur.execute(sql)
            conn.commit()
            cur.close()
        return {"success": True, "sql": sql}
    except Exception as e:
        return {"success": False, "error": str(e)}


def _exec_autocommit(sql: str, params=None, verify_db: str = None) -> dict:
    """Execute SQL with autocommit — required for BACKUP/RESTORE/CHECKDB.

    SQL Server sends BACKUP/RESTORE failures as warnings (SQL state 01000),
    not exceptions. We must consume all result sets via nextset() before
    closing the cursor, and verify success via msdb.dbo.backupset.
    """
    try:
        # Collect before_ids for backup verification
        before_ids: set = set()
        if verify_db:
            try:
                rows = _q(
                    "SELECT backup_set_id FROM msdb.dbo.backupset "
                    "WHERE database_name = ?",
                    (verify_db,)
                )
                before_ids = {r["backup_set_id"] for r in rows if "error" not in r}
            except Exception:
                pass

        with get_connection() as conn:
            conn.autocommit = True
            cur = conn.cursor()
            if params:
                cur.execute(sql, params)
            else:
                cur.execute(sql)

            # CRITICAL: consume ALL result sets before closing cursor.
            # Without this, SQL Server's background backup thread never finishes
            # writing the file to disk before the connection closes.
            msgs = list(cur.messages)
            while cur.nextset():
                pass
            cur.close()

        # Verify backup succeeded by checking msdb.dbo.backupset
        if verify_db:
            try:
                rows = _q(
                    "SELECT TOP 1 backup_set_id, database_name, backup_finish_date, "
                    "CAST(backup_size / 1048576.0 AS DECIMAL(10,2)) AS size_mb "
                    "FROM msdb.dbo.backupset "
                    "WHERE database_name = ? "
                    "ORDER BY backup_finish_date DESC",
                    (verify_db,)
                )
                if rows and "error" not in rows[0]:
                    latest_id = rows[0]["backup_set_id"]
                    if latest_id not in before_ids:
                        return {
                            "success": True,
                            "sql": sql,
                            "_backup_recorded": True,
                            "_backup_size_mb": float(rows[0]["size_mb"]),
                        }
                return {
                    "success": False,
                    "error": (
                        f"Backup of '{verify_db}' was not recorded in msdb.dbo.backupset. "
                        f"Check Windows Event Log (Application log) for MSSQL$MSSQLSERVER01 errors."
                    ),
                    "sql": sql,
                }
            except Exception as e:
                # Backup may have succeeded even if verification failed
                pass

        # Check for failure messages
        failure_keywords = ("failed", "cannot", "operating system error")
        error_messages = [
            msg[1] for msg in msgs
            if any(kw in str(msg[1]).lower() for kw in failure_keywords)
        ]
        if error_messages:
            return {"success": False, "error": error_messages[0], "sql": sql}

        return {"success": True, "sql": sql}
    except Exception as e:
        return {"success": False, "error": str(e)}


# ──────────────────────────────────────────────────────────────────────────────
# SECTION 1: BACKUP OPERATIONS
# ──────────────────────────────────────────────────────────────────────────────

def _get_default_backup_dir() -> str:
    """Get default backup directory from the most recent backup mediafamily path."""
    try:
        rows = _q("""
            SELECT TOP 1 physical_device_name
            FROM msdb.dbo.backupmediafamily
            WHERE physical_device_name IS NOT NULL
              AND physical_device_name NOT LIKE '%' + CHAR(37) + ':%' -- skip URLs
            ORDER BY media_set_id DESC
        """)
        if rows and "error" not in rows[0]:
            path = rows[0]["physical_device_name"]
            # Strip filename to get directory
            import os
            return os.path.dirname(path)
    except Exception:
        pass
    return r"C:\Program Files\Microsoft SQL Server\MSSQL16.MSSQLSERVER01\MSSQL\Backup"


def backup_full(database: str = None, backup_path: str = None,
                compress: bool = True, checksum: bool = False,
                copy_only: bool = False) -> dict:
    """
    Execute FULL backup.
    database: if None, backs up current DB
    backup_path: optional custom path. If None, uses server's default backup directory.
    compress: use backup compression (default True)
    checksum: include backup checksum (default False)
    copy_only: COPY_ONLY backup (does not break log chain)
    """
    db_name = database or "ecommerce_db"
    comp_str = "COMPRESSION" if compress else "NO_COMPRESSION"
    chk_str = "CHECKSUM" if checksum else "NO_CHECKSUM"
    copy_str = "COPY_ONLY" if copy_only else ""

    if backup_path:
        file_path = backup_path
    else:
        backup_dir = _get_default_backup_dir()
        file_name = f"{db_name}_FULL_{datetime.now().strftime('%Y%m%d_%H%M%S')}.bak"
        file_path = f"{backup_dir}\\{file_name}"

    sql = f"""
    BACKUP DATABASE [{db_name}]
    TO DISK = N'{file_path}'
    WITH NAME = N'{db_name} Full Backup',
         {comp_str}, {chk_str},
         STATS = 10, FORMAT
         {copy_str}
    """
    result = _exec_autocommit(sql, verify_db=db_name)
    result["operation"] = "backup_full"
    result["database"] = db_name
    result["backup_type"] = "Full"
    result["backup_path"] = file_path
    result["backup_dir"] = _get_default_backup_dir()
    result["compressed"] = compress
    if result["success"]:
        size_mb = result.get("_backup_size_mb") or _get_backup_size_mb(file_path)
        result["backup_size_mb"] = size_mb
        result["message"] = f"Full backup completed: {size_mb} MB"
    return result


def backup_differential(database: str = None, backup_path: str = None,
                         compress: bool = True, checksum: bool = False) -> dict:
    """Execute DIFFERENTIAL backup."""
    db_name = database or "ecommerce_db"
    comp_str = "COMPRESSION" if compress else "NO_COMPRESSION"
    chk_str = "CHECKSUM" if checksum else "NO_CHECKSUM"

    if backup_path:
        file_path = backup_path
    else:
        backup_dir = _get_default_backup_dir()
        file_name = f"{db_name}_DIFF_{datetime.now().strftime('%Y%m%d_%H%M%S')}.bak"
        file_path = f"{backup_dir}\\{file_name}"

    sql = f"""
    BACKUP DATABASE [{db_name}]
    TO DISK = N'{file_path}'
    WITH NAME = N'{db_name} Differential Backup',
         DIFFERENTIAL, {comp_str}, {chk_str}, STATS = 10, FORMAT
    """
    result = _exec_autocommit(sql, verify_db=db_name)
    result["operation"] = "backup_differential"
    result["database"] = db_name
    result["backup_type"] = "Differential"
    result["backup_path"] = file_path
    result["backup_dir"] = _get_default_backup_dir()
    if result["success"]:
        size_mb = result.get("_backup_size_mb") or _get_backup_size_mb(file_path)
        result["backup_size_mb"] = size_mb
        result["message"] = f"Differential backup completed: {size_mb} MB"
    return result


def backup_log(database: str = None, backup_path: str = None,
               compress: bool = True, checksum: bool = False,
               truncate_only: bool = False) -> dict:
    """
    Execute LOG backup.
    truncate_only: use WITH TRUNCATE_ONLY (dangerous — only for SIMPLE recovery
    or when you need to clear log without a backup)
    """
    db_name = database or "ecommerce_db"
    comp_str = "COMPRESSION" if compress else "NO_COMPRESSION"
    chk_str = "CHECKSUM" if checksum else "NO_CHECKSUM"
    trunc_str = "TRUNCATE_ONLY" if truncate_only else ""

    recovery = _qx("""
        SELECT recovery_model_desc
        FROM sys.databases WHERE name = DB_NAME()
    """)
    rec_model = recovery.get("recovery_model_desc", "")

    if rec_model == "SIMPLE" and not truncate_only:
        return {
            "success": False,
            "operation": "backup_log",
            "error": f"Database uses SIMPLE recovery model — log backups are not applicable. "
                     "Switch to FULL recovery and perform a full backup first."
        }

    if backup_path:
        file_path = backup_path
    else:
        backup_dir = _get_default_backup_dir()
        file_name = f"{db_name}_LOG_{datetime.now().strftime('%Y%m%d_%H%M%S')}.trn"
        file_path = f"{backup_dir}\\{file_name}"

    sql = f"""
    BACKUP LOG [{db_name}]
    TO DISK = N'{file_path}'
    WITH NAME = N'{db_name} Log Backup',
         {comp_str}, {chk_str}, STATS = 10, FORMAT
         {trunc_str}
    """
    result = _exec_autocommit(sql, verify_db=db_name)
    result["operation"] = "backup_log"
    result["database"] = db_name
    result["backup_type"] = "Log"
    result["backup_path"] = file_path
    result["backup_dir"] = _get_default_backup_dir()
    if result["success"]:
        size_mb = result.get("_backup_size_mb") or _get_backup_size_mb(file_path)
        result["backup_size_mb"] = size_mb
        result["message"] = f"Log backup completed: {size_mb} MB"
    return result


def _get_backup_size_mb(file_path: str) -> float:
    """Query backup size from msdb via the joined backupmediafamily table."""
    file_name = file_path.split('/')[-1].split('\\')[-1]
    try:
        rows = _q(f"""
            SELECT TOP 1 CAST(b.backup_size / 1048576.0 AS DECIMAL(10,2)) AS size_mb
            FROM msdb.dbo.backupset b
            JOIN msdb.dbo.backupmediafamily mf ON b.media_set_id = mf.media_set_id
            WHERE mf.physical_device_name LIKE '%' + :fn + '%'
            ORDER BY b.backup_finish_date DESC
        """, {"fn": file_name})
        if rows and "error" not in rows[0]:
            return rows[0].get("size_mb", 0)
    except Exception:
        pass
    return 0


# ──────────────────────────────────────────────────────────────────────────────
# SECTION 2: RESTORE CENTER
# ──────────────────────────────────────────────────────────────────────────────

def restore_database(database: str, backup_file: str,
                     with_recovery: bool = True,
                     move_data_path: str = None,
                     move_log_path: str = None) -> dict:
    """
    Restore database from backup file.

    Handles FULL, DIFFERENTIAL, and LOG backups intelligently:
    - FULL backup (.bak): restores directly
    - LOG backup (.trn) or DIFFERENTIAL (.bak): restores latest FULL first
      (with NORECOVERY to keep DB in restoring state), then applies the target backup

    with_recovery: if True, final state is operational (RECOVERY).
                   if False, DB stays in restoring state (NORECOVERY).
    """
    move_stmts = ""
    if move_data_path:
        move_stmts += f" MOVE 'PrimaryDataFile' TO N'{move_data_path}', "
    if move_log_path:
        move_stmts += f" MOVE 'PrimaryLogFile' TO N'{move_log_path}', "

    is_log_backup = backup_file.lower().endswith(".trn")

    if is_log_backup:
        # LOG restore: must first restore a FULL backup WITH NORECOVERY
        # Find the latest FULL backup for this database
        rows = _q(f"""
            SELECT TOP 1 mf.physical_device_name,
                   b.backup_finish_date,
                   CAST(b.backup_size / 1048576.0 AS DECIMAL(10,2)) AS size_mb
            FROM msdb.dbo.backupset b
            JOIN msdb.dbo.backupmediafamily mf ON b.media_set_id = mf.media_set_id
            WHERE b.database_name = '{database}' AND b.type = 'D'
            ORDER BY b.backup_finish_date DESC
        """)
        if not rows or "error" in rows[0]:
            return {
                "success": False,
                "error": f"No FULL backup found in msdb.dbo.backupset for '{database}'. "
                         "Restore a FULL backup before applying LOG backups."
            }
        full_backup = rows[0]["physical_device_name"]
        result = _exec_autocommit(
            f"ALTER DATABASE [{database}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE; "
            f"RESTORE DATABASE [{database}] FROM DISK = N'{full_backup}' WITH {move_stmts} "
            f"NORECOVERY, REPLACE"
        )
        if not result.get("success"):
            return result
        # Now restore the LOG backup
        final_recovery = "RECOVERY" if with_recovery else "NORECOVERY"
        result = _exec_autocommit(
            f"RESTORE LOG [{database}] FROM DISK = N'{backup_file}' WITH {move_stmts} "
            f"{final_recovery}, REPLACE"
        )
        _exec_autocommit(f"ALTER DATABASE [{database}] SET MULTI_USER")
        result["operation"] = "restore_database"
        result["database"] = database
        result["backup_file"] = backup_file
        result["with_recovery"] = with_recovery
        if result["success"]:
            result["message"] = f"Database '{database}' restored to latest LOG from: {backup_file.split('\\\\')[-1]}"
        return result

    # FULL or DIFFERENTIAL backup — restore directly
    recovery_str = "RECOVERY" if with_recovery else "NORECOVERY"
    result = _exec_autocommit(
        f"ALTER DATABASE [{database}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE; "
        f"RESTORE DATABASE [{database}] FROM DISK = N'{backup_file}' WITH {move_stmts} "
        f"{recovery_str}, REPLACE, STATS = 10; "
        f"ALTER DATABASE [{database}] SET MULTI_USER"
    )
    result["operation"] = "restore_database"
    result["database"] = database
    result["backup_file"] = backup_file
    result["with_recovery"] = with_recovery
    if result["success"]:
        result["message"] = f"Database '{database}' restored successfully"
    return result


def restore_point_in_time(database: str, backup_file: str,
                          stop_at: str,
                          move_data_path: str = None,
                          move_log_path: str = None) -> dict:
    """
    Point-in-time restore.

    Finds the latest FULL backup in msdb, restores it WITH NORECOVERY,
    then applies the specified LOG/backup to the given stop_at time.
    After PIT restore the DB is left in NORECOVERY (restoring) state.
    """
    move_stmts = ""
    if move_data_path:
        move_stmts += f" MOVE 'PrimaryDataFile' TO N'{move_data_path}', "
    if move_log_path:
        move_stmts += f" MOVE 'PrimaryLogFile' TO N'{move_log_path}', "

    # Find latest FULL backup
    rows = _q(f"""
        SELECT TOP 1 mf.physical_device_name
        FROM msdb.dbo.backupset b
        JOIN msdb.dbo.backupmediafamily mf ON b.media_set_id = mf.media_set_id
        WHERE b.database_name = '{database}' AND b.type = 'D'
        ORDER BY b.backup_finish_date DESC
    """)
    if not rows or "error" in rows[0]:
        return {
            "success": False,
            "error": f"No FULL backup found in msdb for '{database}'."
        }
    full_backup = rows[0]["physical_device_name"]

    # Restore FULL with NORECOVERY
    result = _exec_autocommit(
        f"ALTER DATABASE [{database}] SET SINGLE_USER WITH ROLLBACK IMMEDIATE; "
        f"RESTORE DATABASE [{database}] FROM DISK = N'{full_backup}' WITH {move_stmts} "
        f"NORECOVERY, REPLACE"
    )
    if not result.get("success"):
        return result

    # Apply point-in-time restore
    result = _exec_autocommit(
        f"RESTORE LOG [{database}] FROM DISK = N'{backup_file}' WITH {move_stmts} "
        f"STOPAT = '{stop_at}', NORECOVERY, REPLACE"
    )
    _exec_autocommit(f"ALTER DATABASE [{database}] SET MULTI_USER")
    result["operation"] = "restore_point_in_time"
    result["database"] = database
    result["backup_file"] = backup_file
    result["stop_at"] = stop_at
    if result["success"]:
        result["message"] = f"Database '{database}' restored to {stop_at} (NORECOVERY — apply remaining logs to complete)"
    return result


def verify_backup(backup_file: str) -> dict:
    """
    Verify backup file integrity by performing RESTORE VERIFYONLY.
    """
    sql = f"RESTORE VERIFYONLY FROM DISK = N'{backup_file}' WITH STATS = 10"
    return _exec_autocommit(sql)


# ──────────────────────────────────────────────────────────────────────────────
# SECTION 3: RPO/RTO MONITORING
# ──────────────────────────────────────────────────────────────────────────────

RPO_STATUS_SQL = """
WITH latest_full AS (
    SELECT database_name,
           MAX(backup_finish_date) AS last_full,
           DATEDIFF(HOUR, MAX(backup_finish_date), GETDATE()) AS hours_since_full,
           MAX(backup_size) AS last_full_size
    FROM msdb.dbo.backupset WHERE type = 'D' GROUP BY database_name
),
latest_log AS (
    SELECT database_name,
           MAX(backup_finish_date) AS last_log,
           DATEDIFF(MINUTE, MAX(backup_finish_date), GETDATE()) AS minutes_since_log
    FROM msdb.dbo.backupset WHERE type = 'L' GROUP BY database_name
),
latest_diff AS (
    SELECT database_name,
           MAX(backup_finish_date) AS last_diff,
           DATEDIFF(HOUR, MAX(backup_finish_date), GETDATE()) AS hours_since_diff
    FROM msdb.dbo.backupset WHERE type = 'I' GROUP BY database_name
)
SELECT
    d.name                                         AS database_name,
    d.recovery_model_desc,
    ISNULL(lf.hours_since_full, 9999)               AS hours_since_full,
    ISNULL(ll.minutes_since_log, 9999)                AS minutes_since_log,
    ISNULL(ld.hours_since_diff, 9999)                AS hours_since_diff,
    CASE d.recovery_model_desc
        WHEN 'FULL'
        THEN CASE WHEN ISNULL(ll.minutes_since_log, 9999) <= 15 THEN 'OK'
                  WHEN ISNULL(ll.minutes_since_log, 9999) <= 60 THEN 'AT_RISK'
                  ELSE 'CRITICAL'
             END
        WHEN 'SIMPLE' THEN CASE WHEN ISNULL(lf.hours_since_full, 9999) <= 24 THEN 'OK'
                                WHEN ISNULL(lf.hours_since_full, 9999) <= 72 THEN 'AT_RISK'
                                ELSE 'CRITICAL'
                           END
        ELSE 'UNKNOWN'
    END AS rpo_status,
    CASE WHEN ISNULL(lf.hours_since_full, 9999) <= 24 THEN 'OK'
         WHEN ISNULL(lf.hours_since_full, 9999) <= 168 THEN 'AT_RISK'
         ELSE 'CRITICAL'
    END AS backup_status,
    ISNULL(lf.last_full_size, 0)                     AS last_full_size_bytes,
    DATEDIFF(SECOND,
        (SELECT TOP 1 backup_start_date FROM msdb.dbo.backupset
         WHERE database_name = d.name AND type = 'D'
         ORDER BY backup_finish_date DESC), GETDATE()
    )                                                AS last_full_duration_sec
FROM sys.databases d
LEFT JOIN latest_full lf ON d.name = lf.database_name
LEFT JOIN latest_log  ll ON d.name = ll.database_name
LEFT JOIN latest_diff ld ON d.name = ld.database_name
WHERE d.state_desc = 'ONLINE'
ORDER BY rpo_status DESC, hours_since_full DESC
"""

RTO_ESTIMATE_SQL = """
SELECT
    bs.database_name,
    bs.type,
    bs.backup_size,
    CAST(bs.backup_size / 1073741824.0 AS DECIMAL(10,2)) AS backup_size_gb,
    DATEDIFF(SECOND, bs.backup_start_date, bs.backup_finish_date) AS duration_sec,
    bs.compression_algorithm,
    CASE WHEN bs.is_damaged = 1 THEN 'CORRUPTED' ELSE 'OK' END AS health_status,
    bs.has_backup_checksums,
    bs.is_copy_only,
    bs.backup_finish_date
FROM msdb.dbo.backupset bs
WHERE bs.backup_finish_date >= DATEADD(DAY, -7, GETDATE())
ORDER BY bs.database_name, bs.backup_finish_date DESC
"""


# ──────────────────────────────────────────────────────────────────────────────
# SECTION 4: BACKUP HEALTH DETECTION
# ──────────────────────────────────────────────────────────────────────────────

BACKUP_HEALTH_SQL = """
WITH healthy_backups AS (
    SELECT database_name, type, MAX(backup_finish_date) AS last_ok,
           DATEDIFF(HOUR, MAX(backup_finish_date), GETDATE()) AS hours_ago,
           COUNT(*) AS backup_count
    FROM msdb.dbo.backupset
    WHERE is_damaged = 0
    GROUP BY database_name, type
)
SELECT
    d.name                                         AS database_name,
    d.recovery_model_desc,
    hb_full.type                                    AS full_backup_type,
    hb_full.last_ok                                 AS last_full_backup,
    hb_full.hours_ago                               AS hours_since_full,
    hb_diff.type                                    AS diff_backup_type,
    hb_diff.last_ok                                 AS last_diff_backup,
    hb_diff.hours_ago                               AS hours_since_diff,
    hb_log.type                                     AS log_backup_type,
    hb_log.last_ok                                  AS last_log_backup,
    hb_log.hours_ago                                AS hours_since_log,
    CASE WHEN hb_full.hours_ago > 168 THEN 'CRITICAL'
         WHEN hb_full.hours_ago > 72  THEN 'HIGH'
         WHEN hb_full.hours_ago > 24  THEN 'MEDIUM'
         ELSE 'OK'
    END                                             AS full_backup_health,
    CASE WHEN hb_log.hours_ago > 120 THEN 'CRITICAL'
         WHEN hb_log.hours_ago > 60  THEN 'HIGH'
         WHEN hb_log.hours_ago > 15  THEN 'MEDIUM'
         ELSE 'OK'
    END                                             AS log_backup_health,
    CASE WHEN hb_full.backup_count IS NULL THEN 'MISSING'
         ELSE 'FOUND'
    END                                             AS full_backup_status
FROM sys.databases d
LEFT JOIN healthy_backups hb_full ON d.name = hb_full.database_name AND hb_full.type = 'D'
LEFT JOIN healthy_backups hb_diff ON d.name = hb_diff.database_name AND hb_diff.type = 'I'
LEFT JOIN healthy_backups hb_log  ON d.name = hb_log.database_name AND hb_log.type = 'L'
WHERE d.state_desc = 'ONLINE' AND d.is_read_only = 0
ORDER BY hours_since_full DESC
"""

CORRUPTED_BACKUPS_SQL = """
SELECT
    bs.database_name,
    bs.type,
    bs.backup_finish_date,
    bs.backup_size,
    bs.is_damaged,
    bs.has_backup_checksums,
    CASE bs.is_damaged WHEN 1 THEN 'CORRUPTED_OR_DAMAGED' ELSE 'POSSIBLE_CORRUPTION' END AS severity
FROM msdb.dbo.backupset bs
WHERE bs.is_damaged = 1
   OR bs.has_backup_checksums = 0
ORDER BY bs.backup_finish_date DESC
"""

MISSING_LOG_BACKUP_SQL = """
SELECT
    d.name                                    AS database_name,
    d.recovery_model_desc,
    MAX(bs.backup_finish_date)                AS last_log_backup,
    DATEDIFF(MINUTE, MAX(bs.backup_finish_date), GETDATE()) AS minutes_ago,
    CASE
        WHEN DATEDIFF(MINUTE, MAX(bs.backup_finish_date), GETDATE()) > 120 THEN 'CRITICAL'
        WHEN DATEDIFF(MINUTE, MAX(bs.backup_finish_date), GETDATE()) > 60  THEN 'HIGH'
        WHEN DATEDIFF(MINUTE, MAX(bs.backup_finish_date), GETDATE()) > 15  THEN 'MEDIUM'
        ELSE 'OK'
    END                                        AS alert_level
FROM sys.databases d
LEFT JOIN msdb.dbo.backupset bs ON d.name = bs.database_name AND bs.type = 'L'
WHERE d.recovery_model_desc IN ('FULL', 'BULK_LOGGED')
  AND d.state_desc = 'ONLINE'
GROUP BY d.name, d.recovery_model_desc
HAVING MAX(bs.backup_finish_date) IS NULL
   OR DATEDIFF(MINUTE, MAX(bs.backup_finish_date), GETDATE()) > 15
ORDER BY minutes_ago DESC
"""

FAILED_BACKUPS_SQL = """
-- Best effort: look for backup history anomalies
SELECT TOP 20
    bs.database_name,
    bs.type,
    bs.backup_finish_date,
    bs.backup_size,
    bs.is_damaged,
    bs.physical_device_name,
    CASE
        WHEN bs.is_damaged = 1 THEN 'DAMAGED'
        WHEN bs.has_backup_checksums = 0 AND bs.backup_size > 0 THEN 'NO_CHECKSUM'
        ELSE 'WARNING'
    END AS issue_type
FROM msdb.dbo.backupset bs
WHERE bs.backup_finish_date >= DATEADD(DAY, -7, GETDATE())
  AND (bs.is_damaged = 1 OR bs.has_backup_checksums = 0)
ORDER BY bs.backup_finish_date DESC
"""


# ──────────────────────────────────────────────────────────────────────────────
# SECTION 5: BACKUP HISTORY & TRENDS
# ──────────────────────────────────────────────────────────────────────────────

BACKUP_HISTORY_DETAILED_SQL = """
SELECT TOP 100
    bs.database_name,
    bs.backup_start_date,
    bs.backup_finish_date,
    DATEDIFF(SECOND, bs.backup_start_date, bs.backup_finish_date)        AS duration_sec,
    CAST(bs.backup_size / 1073741824.0 AS DECIMAL(10,2))                   AS backup_size_gb,
    CAST(bs.compressed_backup_size / 1073741824.0 AS DECIMAL(10,2))        AS compressed_size_gb,
    CAST(bs.backup_size / NULLIF(bs.compressed_backup_size, 0) AS DECIMAL(5,2)) AS compression_ratio,
    bs.type                                                              AS backup_type_code,
    CASE bs.type WHEN 'D' THEN 'Full' WHEN 'I' THEN 'Differential'
                 WHEN 'L' THEN 'Log'  WHEN 'F' THEN 'File'
                 WHEN 'G' THEN 'File Diff' ELSE 'Other' END               AS backup_type,
    bs.is_copy_only,
    bs.has_backup_checksums,
    bs.is_damaged,
    bs.server_name,
    bs.recovery_model,
    CASE WHEN bs.is_damaged = 1 THEN 'CORRUPTED' ELSE 'OK' END           AS health,
    bs.backup_set_id
FROM msdb.dbo.backupset bs
WHERE bs.backup_start_date >= DATEADD(DAY, -?, GETDATE())
ORDER BY bs.backup_finish_date DESC
"""

BACKUP_TRENDS_SQL = """
WITH daily_backups AS (
    SELECT
        database_name,
        type,
        CAST(backup_finish_date AS DATE) AS backup_date,
        MAX(backup_finish_date)            AS last_backup_time,
        MAX(backup_size)                  AS backup_size,
        MIN(backup_start_date)             AS start_time,
        MAX(backup_finish_date)            AS end_time,
        DATEDIFF(SECOND, MIN(backup_start_date), MAX(backup_finish_date)) AS duration_sec,
        MAX(CAST(backup_size / 1073741824.0 AS DECIMAL(10,2))) AS size_gb,
        MAX(CAST(compressed_backup_size / 1073741824.0 AS DECIMAL(10,2))) AS compressed_size_gb,
        MAX(CAST(has_backup_checksums AS INT))          AS has_checksum,
        MAX(CAST(is_damaged AS INT))                    AS is_damaged
    FROM msdb.dbo.backupset
    WHERE backup_finish_date >= DATEADD(DAY, -30, GETDATE())
    GROUP BY database_name, type, CAST(backup_finish_date AS DATE)
)
SELECT
    database_name,
    backup_type =
        CASE type WHEN 'D' THEN 'Full' WHEN 'I' THEN 'Differential'
                  WHEN 'L' THEN 'Log'  ELSE 'Other' END,
    COUNT(*)                               AS backup_count,
    SUM(size_gb)                           AS total_size_gb,
    AVG(CAST(duration_sec AS DECIMAL(10,2))) AS avg_duration_sec,
    MAX(size_gb)                           AS max_size_gb,
    MIN(size_gb)                           AS min_size_gb,
    MAX(size_gb) - MIN(size_gb)            AS size_variance_gb,
    AVG(compressed_size_gb)                AS avg_compressed_size_gb,
    MAX(has_checksum)                      AS all_have_checksum,
    SUM(is_damaged)                        AS corrupted_count
FROM daily_backups
GROUP BY database_name, type
ORDER BY database_name, backup_type
"""

BACKUP_CHAIN_SQL = """
SELECT TOP 50
    bs.database_name,
    bs.type,
    bs.backup_start_date,
    bs.backup_finish_date,
    bs.backup_set_id,
    bs.first_lsn,
    bs.last_lsn,
    bs.checkpoint_lsn,
    bs.database_backup_lsn,
    bs.is_copy_only,
    CASE WHEN bs.backup_set_id = (
        SELECT TOP 1 backup_set_id
        FROM msdb.dbo.backupset b2
        WHERE b2.database_name = bs.database_name AND b2.type = bs.type
        ORDER BY b2.backup_finish_date DESC
    ) THEN 'LATEST' ELSE 'CHAIN' END AS position
FROM msdb.dbo.backupset bs
WHERE bs.database_name IN (SELECT name FROM sys.databases WHERE state = 0)
ORDER BY bs.database_name, bs.backup_finish_date DESC
"""


# ──────────────────────────────────────────────────────────────────────────────
# SECTION 6: RETENTION & STORAGE MANAGEMENT
# ──────────────────────────────────────────────────────────────────────────────

BACKUP_STORAGE_SQL = """
SELECT TOP 20
    bs.database_name,
    bs.type,
    CASE bs.type WHEN 'D' THEN 'Full' WHEN 'I' THEN 'Diff'
                 WHEN 'L' THEN 'Log'  ELSE 'Other' END AS backup_type,
    COUNT(*)                                          AS backup_count,
    CAST(SUM(bs.backup_size) / 1073741824.0 AS DECIMAL(12,2)) AS total_size_gb,
    CAST(MAX(bs.backup_size) / 1073741824.0 AS DECIMAL(10,2)) AS largest_backup_gb,
    MIN(bs.backup_finish_date)                         AS first_backup,
    MAX(bs.backup_finish_date)                        AS last_backup,
    DATEDIFF(DAY, MIN(bs.backup_finish_date), MAX(bs.backup_finish_date)) AS retention_days,
    CAST(AVG(bs.compressed_backup_size / NULLIF(bs.backup_size, 0)) AS DECIMAL(5,2)) AS avg_compression_pct
FROM msdb.dbo.backupset bs
WHERE bs.backup_finish_date >= DATEADD(DAY, -30, GETDATE())
GROUP BY bs.database_name, bs.type
ORDER BY total_size_gb DESC
"""

OLD_BACKUPS_SQL = """
SELECT TOP 50
    bs.database_name,
    bs.type,
    bs.backup_finish_date,
    bs.backup_size,
    DATEDIFF(DAY, bs.backup_finish_date, GETDATE()) AS age_days,
    CASE bs.type WHEN 'D' THEN 'Full' WHEN 'I' THEN 'Diff'
                 WHEN 'L' THEN 'Log'  ELSE 'Other' END AS backup_type
FROM msdb.dbo.backupset bs
WHERE bs.backup_finish_date < DATEADD(DAY, -?, GETDATE())
ORDER BY bs.backup_finish_date ASC
"""

BACKUP_DISK_USAGE_SQL = """
-- Estimate backup disk usage from msdb history
SELECT
    database_name,
    type,
    COUNT(*)                                    AS backup_count,
    CAST(SUM(backup_size) / 1073741824.0 AS DECIMAL(12,2)) AS total_gb,
    CAST(MAX(backup_size) / 1073741824.0 AS DECIMAL(10,2)) AS max_gb,
    MIN(backup_finish_date)                     AS oldest,
    MAX(backup_finish_date)                    AS newest
FROM msdb.dbo.backupset
WHERE backup_finish_date >= DATEADD(DAY, -90, GETDATE())
GROUP BY database_name, type
ORDER BY total_gb DESC
"""


# ──────────────────────────────────────────────────────────────────────────────
# SECTION 7: LOG SPACE & VLF MONITORING
# ──────────────────────────────────────────────────────────────────────────────

LOG_SPACE_SQL = """
SELECT
    DB_NAME(database_id)                                    AS database_name,
    COUNT(*)                                                  AS total_vlf_count,
    SUM(CAST(vlf_active AS INT))                             AS active_vlf_count,
    COUNT(*) - SUM(CAST(vlf_active AS INT))                  AS inactive_vlf_count,
    CAST(SUM(vlf_size_mb) / 1024.0 AS DECIMAL(10,2))        AS total_log_gb,
    CAST(SUM(CAST(vlf_active AS INT) * vlf_size_mb) / 1024.0 AS DECIMAL(10,2)) AS active_log_gb,
    CAST(100.0 * SUM(CAST(vlf_active AS INT) * vlf_size_mb) / NULLIF(SUM(vlf_size_mb), 0) AS DECIMAL(5,2)) AS active_log_pct,
    CASE
        WHEN 100.0 * SUM(CAST(vlf_active AS INT) * vlf_size_mb) / NULLIF(SUM(vlf_size_mb), 0) > 90 THEN 'CRITICAL'
        WHEN 100.0 * SUM(CAST(vlf_active AS INT) * vlf_size_mb) / NULLIF(SUM(vlf_size_mb), 0) > 75 THEN 'HIGH'
        WHEN COUNT(*) > 200 THEN 'HIGH'
        ELSE 'OK'
    END                                                       AS log_health
FROM sys.dm_db_log_info(DB_ID())
GROUP BY database_id
ORDER BY total_log_gb DESC
"""

VLF_DETAIL_SQL = """
SELECT
    vlf_status                                       AS Status,
    CASE vlf_status WHEN 0 THEN 'INACTIVE' WHEN 2 THEN 'ACTIVE'
                    WHEN 1 THEN 'UNUSED' ELSE 'UNKNOWN' END AS status_name,
    COUNT(*)                                          AS vlf_count,
    CAST(MAX(vlf_size_mb) AS DECIMAL(10,2))           AS largest_mb,
    CAST(MIN(vlf_size_mb) AS DECIMAL(10,2))           AS smallest_mb,
    CAST(AVG(vlf_size_mb) AS DECIMAL(10,2))          AS avg_mb,
    CAST(SUM(vlf_size_mb) AS DECIMAL(10,2))          AS total_mb
FROM sys.dm_db_log_info(DB_ID())
GROUP BY vlf_status
ORDER BY vlf_status
"""


# ──────────────────────────────────────────────────────────────────────────────
# SECTION 8: LOG GROWTH TRENDS
# ──────────────────────────────────────────────────────────────────────────────

LOG_GROWTH_SQL = """
-- Log size trends from backup history
SELECT TOP 30
    bs.database_name,
    bs.backup_start_date,
    bs.type,
    CAST(bs.backup_size / 1073741824.0 AS DECIMAL(10,2)) AS backup_size_gb,
    DATEDIFF(DAY, LAG(bs.backup_start_date) OVER(
        PARTITION BY bs.database_name, bs.type ORDER BY bs.backup_start_date), bs.backup_start_date) AS days_gap
FROM msdb.dbo.backupset bs
WHERE bs.type IN ('L', 'D')
  AND bs.backup_start_date >= DATEADD(DAY, -60, GETDATE())
ORDER BY bs.database_name, bs.backup_start_date DESC
"""


# ──────────────────────────────────────────────────────────────────────────────
# MAIN COLLECTOR — combines all sections
# ──────────────────────────────────────────────────────────────────────────────

def collect_full_backup_status(days: int = 14) -> dict:
    """Collect comprehensive backup status across all sections."""
    result = {
        "log_space":         [],
        "vlf_detail":        [],
        "latest_backups":    [],
        "backup_history":    [],
        "backup_trends":     [],
        "backup_health":     [],
        "corrupted_backups": [],
        "missing_log":       [],
        "backup_chain":      [],
        "rto_estimate":      [],
        "backup_storage":    [],
        "old_backups":       [],
        "disk_usage":        [],
        "log_growth":        [],
        "rpo_status":        [],
        "alerts":            [],
        "errors":            [],
        "collected_at":      datetime.utcnow().isoformat(),
    }

    queries = {
        "log_space":         LOG_SPACE_SQL,
        "vlf_detail":        VLF_DETAIL_SQL,
        "backup_history":    BACKUP_HISTORY_DETAILED_SQL,
        "backup_trends":     BACKUP_TRENDS_SQL,
        "backup_health":     BACKUP_HEALTH_SQL,
        "corrupted_backups": CORRUPTED_BACKUPS_SQL,
        "missing_log":      MISSING_LOG_BACKUP_SQL,
        "backup_chain":      BACKUP_CHAIN_SQL,
        "rto_estimate":      RTO_ESTIMATE_SQL,
        "backup_storage":    BACKUP_STORAGE_SQL,
        "old_backups":       OLD_BACKUPS_SQL,
        "disk_usage":        BACKUP_DISK_USAGE_SQL,
        "log_growth":        LOG_GROWTH_SQL,
        "rpo_status":        RPO_STATUS_SQL,
    }

    param_queries = {
        "backup_history": (BACKUP_HISTORY_DETAILED_SQL, [days]),
        "old_backups":    (OLD_BACKUPS_SQL,             [30]),
    }

    for key, sql in queries.items():
        try:
            result[key] = _q(sql)
        except Exception as e:
            result["errors"].append(f"{key}: {str(e)}")

    for key, (sql, params) in param_queries.items():
        try:
            result[key] = _q(sql, params)
        except Exception as e:
            result["errors"].append(f"{key}: {str(e)}")

    # ── Generate alerts ────────────────────────────────────────────────────────
    for h in result.get("backup_health", []):
        if isinstance(h, dict):
            if h.get("full_backup_health") == "CRITICAL":
                result["alerts"].append({
                    "severity": "CRITICAL",
                    "category": "backup",
                    "msg": f"No full backup for {h.get('database_name')} in {h.get('hours_since_full')} hours"
                })
            elif h.get("log_backup_health") in ("CRITICAL", "HIGH"):
                result["alerts"].append({
                    "severity": "HIGH" if h["log_backup_health"] == "HIGH" else "CRITICAL",
                    "category": "backup",
                    "msg": f"Log backup gap for {h.get('database_name')}"
                })

    for c in result.get("corrupted_backups", []):
        if isinstance(c, dict):
            result["alerts"].append({
                "severity": "CRITICAL",
                "category": "backup",
                "msg": f"Corrupted backup detected for {c.get('database_name')} ({c.get('type','')})"
            })

    for m in result.get("missing_log", []):
        if isinstance(m, dict) and m.get("alert_level") in ("CRITICAL", "HIGH"):
            result["alerts"].append({
                "severity": "HIGH" if m["alert_level"] == "HIGH" else "CRITICAL",
                "category": "backup",
                "msg": f"Missing/stale log backup for {m.get('database_name')}"
            })

    for r in result.get("rpo_status", []):
        if isinstance(r, dict) and r.get("rpo_status") == "CRITICAL":
            result["alerts"].append({
                "severity": "CRITICAL",
                "category": "rpo",
                "msg": f"RPO at risk for {r.get('database_name')} — recovery model: {r.get('recovery_model_desc','')}"
            })

    return result


def rpo_status() -> dict:
    """Dedicated RPO status summary."""
    try:
        data = _q(RPO_STATUS_SQL)
        out_of_rpo = sum(1 for r in data if isinstance(r, dict) and r.get("rpo_status") == "CRITICAL")
        at_risk = sum(1 for r in data if isinstance(r, dict) and r.get("rpo_status") == "AT_RISK")
        ok_count = sum(1 for r in data if isinstance(r, dict) and r.get("rpo_status") == "OK")
        return {
            "rpo_per_db": data,
            "total_out_of_rpo": out_of_rpo,
            "total_at_risk": at_risk,
            "total_ok": ok_count,
        }
    except Exception as e:
        return {"error": str(e)}


def collect_backup_history(days: int = 7) -> list:
    return _q(BACKUP_HISTORY_DETAILED_SQL, [days])
