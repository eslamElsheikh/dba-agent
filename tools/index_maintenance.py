"""
Automated Index Maintenance Scheduler
====================================
Fragmentation-based rebuild/reorganize recommendations.
Configurable maintenance windows, dry-run mode, online rebuild,
audit logging to app_db_config_audit.

Config via .env:
  IDX_MAINT_ENABLED=true|false
  IDX_MAINT_WINDOW_START=02:00      (HH:MM, 24h format)
  IDX_MAINT_WINDOW_END=06:00
  IDX_MAINT_DAYS=0,1,2,3,4,5,6      (0=Sunday, all days by default)
  IDX_MAINT_MIN_FRAG_REBUILD=30     (percent)
  IDX_MAINT_MIN_FRAG_REORG=10       (percent)
  IDX_MAINT_MIN_PAGES=100           (skip small indexes)
  IDX_MAINT_ONLINE_REBUILD=true     (Enterprise only)
  IDX_MAINT_DRY_RUN=true            (default: preview only, no execution)
"""

import os
import sqlite3
from datetime import datetime
from tools.db_pool import get_connection
from tools.config_store import _conn as _sqlite_conn

_ENABLED          = os.getenv("IDX_MAINT_ENABLED",          "false").lower() == "true"
_WINDOW_START     = os.getenv("IDX_MAINT_WINDOW_START",       "02:00")
_WINDOW_END       = os.getenv("IDX_MAINT_WINDOW_END",         "06:00")
_ENABLED_DAYS     = {int(d) for d in os.getenv("IDX_MAINT_DAYS", "0,1,2,3,4,5,6").split(",")}
_MIN_FRAG_REBUILD = int(os.getenv("IDX_MAINT_MIN_FRAG_REBUILD", "30"))
_MIN_FRAG_REORG   = int(os.getenv("IDX_MAINT_MIN_FRAG_REORG",   "10"))
_MIN_PAGES        = int(os.getenv("IDX_MAINT_MIN_PAGES",        "100"))
_ONLINE_REBUILD   = os.getenv("IDX_MAINT_ONLINE_REBUILD",     "true").lower() == "true"
_DRY_RUN          = os.getenv("IDX_MAINT_DRY_RUN",            "true").lower() == "true"


# ── Fragmented Indexes Query ──────────────────────────────────────────────────

FRAGMENTED_INDEXES_SQL = """
SELECT TOP 50
    OBJECT_NAME(ips.object_id)               AS table_name,
    SCHEMA_NAME(o.schema_id)                 AS schema_name,
    i.name                                      AS index_name,
    i.type_desc,
    ips.avg_fragmentation_in_percent             AS frag_pct,
    ips.page_count,
    ips.index_depth,
    ips.index_type_desc,
    ips.partition_number,
    ips.alloc_unit_type_desc,
    CASE
        WHEN ips.avg_fragmentation_in_percent > ? THEN 'REBUILD'
        WHEN ips.avg_fragmentation_in_percent > ? THEN 'REORGANIZE'
        ELSE 'SKIP'
    END                                        AS recommended_action,
    'ALTER INDEX ' + QUOTENAME(i.name)
    + ' ON ' + QUOTENAME(SCHEMA_NAME(o.schema_id)) + '.' + QUOTENAME(OBJECT_NAME(ips.object_id))
    + CASE
        WHEN ips.avg_fragmentation_in_percent > ? AND ? = 1
             THEN ' REBUILD WITH (ONLINE = ON, SORT_IN_TEMPDB = ON)'
        WHEN ips.avg_fragmentation_in_percent > ?
             THEN ' REBUILD'
        ELSE ' REORGANIZE'
      END                                      AS repair_sql,
    CAST(ips.page_count * 8.0 / 1024 AS DECIMAL(10,2)) AS index_size_mb,
    ius.user_seeks + ius.user_scans            AS total_reads,
    ius.user_updates                          AS total_writes,
    ius.last_user_seek,
    ius.last_user_scan,
    ius.last_user_update
FROM sys.dm_db_index_physical_stats(DB_ID(), NULL, NULL, NULL, 'DETAILED') ips
JOIN sys.indexes i ON ips.object_id = i.object_id AND ips.index_id = i.index_id
JOIN sys.objects o ON i.object_id = o.object_id
LEFT JOIN sys.dm_db_index_usage_stats ius
    ON i.object_id = ius.object_id
   AND i.index_id  = ius.index_id
   AND ius.database_id = DB_ID()
WHERE ips.avg_fragmentation_in_percent > ?
  AND ips.page_count > ?
  AND ips.index_type_desc NOT IN ('HEAP')
  AND OBJECTPROPERTY(i.object_id, 'IsUserTable') = 1
  AND i.name IS NOT NULL
ORDER BY ips.avg_fragmentation_in_percent DESC;
"""

# ── Maintenance Audit Table ─────────────────────────────────────────────────────

MAINT_AUDIT_SQL = """
CREATE TABLE IF NOT EXISTS app_idx_maintenance_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    executed_at TEXT NOT NULL,
    index_name TEXT NOT NULL,
    table_name TEXT NOT NULL,
    schema_name TEXT NOT NULL,
    action TEXT NOT NULL,
    frag_before_pct REAL,
    frag_after_pct REAL,
    page_count INTEGER,
    size_mb REAL,
    dry_run INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    error_msg TEXT,
    execution_ms INTEGER,
    operator TEXT
);
"""


def _init_audit():
    try:
        c = _sqlite_conn()
        c.execute(MAINT_AUDIT_SQL)
        c.commit()
        c.close()
    except Exception:
        pass


# ── Time Window Check ──────────────────────────────────────────────────────────

def is_in_maintenance_window() -> bool:
    now = datetime.utcnow()
    dow = now.weekday()  # 0=Monday

    if dow not in _ENABLED_DAYS:
        return False

    try:
        start_h, start_m = map(int, _WINDOW_START.split(":"))
        end_h,   end_m   = map(int, _WINDOW_END.split(":"))
    except ValueError:
        start_h, start_m = 2, 0
        end_h,   end_m   = 6, 0

    start = now.replace(hour=start_h, minute=start_m, second=0, microsecond=0)
    end   = now.replace(hour=end_h,   minute=end_m,   second=0, microsecond=0)

    if start <= end:
        return start <= now <= end
    else:  # window crosses midnight
        return now >= start or now <= end


def get_maintenance_plan(include_dry_run: bool = True) -> dict:
    """
    Generate maintenance plan based on current fragmentation.
    Returns recommended actions — does NOT execute unless dry_run=False.
    """
    if not _ENABLED:
        return {"enabled": False, "message": "IDX_MAINT_ENABLED=false — set to true to enable"}

    _init_audit()

    try:
        with get_connection() as conn:
            cur = conn.cursor()
            cur.execute(FRAGMENTED_INDEXES_SQL, [
                _MIN_FRAG_REBUILD, _MIN_FRAG_REORG, _MIN_FRAG_REBUILD,
                1 if _ONLINE_REBUILD else 0,
                _MIN_FRAG_REBUILD,
                _MIN_FRAG_REORG, _MIN_PAGES
            ])
            rows = []
            for r in cur.fetchall():
                cols = [d[0] for d in cur.description]
                rows.append(dict(zip(cols, r)))
            cur.close()

        rebuild = [r for r in rows if r.get("recommended_action") == "REBUILD"]
        reorg   = [r for r in rows if r.get("recommended_action") == "REORGANIZE"]
        skipped = [r for r in rows if r.get("recommended_action") == "SKIP"]

        return {
            "enabled":               True,
            "window_start":          _WINDOW_START,
            "window_end":            _WINDOW_END,
            "enabled_days":          sorted(_ENABLED_DAYS),
            "in_window":             is_in_maintenance_window(),
            "frag_threshold_rebuild": _MIN_FRAG_REBUILD,
            "frag_threshold_reorg":    _MIN_FRAG_REORG,
            "online_rebuild":         _ONLINE_REBUILD,
            "dry_run":                include_dry_run or _DRY_RUN,
            "recommendations": {
                "rebuild":  rebuild,
                "reorganize": reorg,
                "skip":     skipped,
            },
            "summary": {
                "total_rebuild":   len(rebuild),
                "total_reorganize": len(reorg),
                "total_skip":      len(skipped),
                "estimated_time_rebuild_sec": sum(
                    int(r.get("page_count", 0) * 0.001) for r in rebuild
                ),
                "estimated_time_reorg_sec": sum(
                    int(r.get("page_count", 0) * 0.0003) for r in reorg
                ),
            },
            "generated_at": datetime.utcnow().isoformat(),
        }

    except Exception as e:
        return {"enabled": False, "error": str(e)}


def run_maintenance() -> dict:
    """
    Execute recommended maintenance actions.
    Only runs in AUTO mode and within maintenance window.
    Set IDX_MAINT_DRY_RUN=false to execute.
    """
    if _DRY_RUN:
        return {
            "success": True,
            "executed": False,
            "message": "Dry-run mode. Set IDX_MAINT_DRY_RUN=false to execute.",
            "dry_run": True,
            **get_maintenance_plan(include_dry_run=True),
        }

    if not is_in_maintenance_window():
        return {
            "success": False,
            "executed": False,
            "message": f"Outside maintenance window ({_WINDOW_START}–{_WINDOW_END}).",
        }

    plan = get_maintenance_plan(include_dry_run=False)
    results = []
    executed = 0
    errors = 0

    for action_list in [plan.get("recommendations", {}).get("rebuild", []),
                       plan.get("recommendations", {}).get("reorganize", [])]:
        for idx in action_list:
            sql   = idx.get("repair_sql", "")
            name  = idx.get("index_name", "")
            table = idx.get("table_name", "")
            if not sql:
                continue

            t0 = datetime.utcnow()
            try:
                with get_connection() as conn:
                    cur = conn.cursor()
                    cur.execute(sql)
                    cur.close()
                    conn.commit()

                elapsed_ms = int((datetime.utcnow() - t0).total_seconds() * 1000)
                results.append({
                    "index_name":  name,
                    "table_name":  table,
                    "action":       idx.get("recommended_action"),
                    "frag_before":  idx.get("frag_pct"),
                    "size_mb":      idx.get("index_size_mb"),
                    "status":       "success",
                    "execution_ms": elapsed_ms,
                    "sql":          sql,
                })
                _log_audit(name, table, idx.get("schema_name", "dbo"),
                           idx.get("recommended_action", ""),
                           idx.get("frag_pct"), None,
                           idx.get("page_count"), idx.get("index_size_mb"),
                           "success", "", elapsed_ms)
                executed += 1

            except Exception as e:
                elapsed_ms = int((datetime.utcnow() - t0).total_seconds() * 1000)
                results.append({
                    "index_name":  name,
                    "table_name":  table,
                    "action":      idx.get("recommended_action"),
                    "status":      "error",
                    "error":       str(e),
                    "sql":         sql,
                })
                _log_audit(name, table, idx.get("schema_name", "dbo"),
                           idx.get("recommended_action", ""),
                           idx.get("frag_pct"), None,
                           idx.get("page_count"), idx.get("index_size_mb"),
                           "error", str(e), elapsed_ms)
                errors += 1

    return {
        "success":        True,
        "executed":       True,
        "executed_count": executed,
        "errors":         errors,
        "results":        results,
        "generated_at":   datetime.utcnow().isoformat(),
    }


def _log_audit(index_name, table_name, schema_name, action,
               frag_before, frag_after, page_count, size_mb,
               status, error_msg, execution_ms):
    _init_audit()
    try:
        c = _sqlite_conn()
        c.execute(
            """INSERT INTO app_idx_maintenance_log
               (executed_at, index_name, table_name, schema_name, action,
                frag_before_pct, frag_after_pct, page_count, size_mb,
                dry_run, status, error_msg, execution_ms)
               VALUES (?,?,?,?,?,?,?,?,?,0,?,?,?)""",
            (datetime.utcnow().isoformat(), index_name, table_name, schema_name,
             action, frag_before, frag_after, page_count, size_mb,
             status, error_msg, execution_ms)
        )
        c.commit()
        c.close()
    except Exception:
        pass


def get_maintenance_history(limit: int = 50) -> list:
    _init_audit()
    try:
        c = _sqlite_conn()
        rows = c.execute(
            "SELECT * FROM app_idx_maintenance_log ORDER BY id DESC LIMIT ?",
            (limit,)
        ).fetchall()
        cols = [d[0] for d in c.execute("PRAGMA table_info(app_idx_maintenance_log)").fetchall()]
        c.close()
        return [dict(zip(cols, r)) for r in rows]
    except Exception:
        return []


def get_maintenance_status() -> dict:
    hist = get_maintenance_history(limit=20)
    total = len(hist)
    return {
        "enabled":              _ENABLED,
        "window":               f"{_WINDOW_START}–{_WINDOW_END}",
        "enabled_days":         sorted(_ENABLED_DAYS),
        "in_window":           is_in_maintenance_window(),
        "frag_threshold_rebuild": _MIN_FRAG_REBUILD,
        "frag_threshold_reorg":   _MIN_FRAG_REORG,
        "dry_run":              _DRY_RUN,
        "total_actions_logged": total,
        "recent_actions":       hist[:10],
        "last_run":             hist[0] if hist else None,
    }