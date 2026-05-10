"""
Snapshot History + Time-Series Analytics
=========================================
Stores snapshots with timestamps in data/snapshots.db (SQLite).
Enables: trend queries, growth projections, historical comparison.
Prunes snapshots older than TTL.

Config via .env:
  SNAPSHOT_HISTORY_ENABLED=true|false
  SNAPSHOT_HISTORY_TTL_DAYS=30
  SNAPSHOT_HISTORY_HOURS_INTERVAL=1    (store hourly snapshot every N hours)
"""

import json
import os
import sqlite3
import threading
from datetime import datetime, timedelta
from config import SNAPSHOT_FILE

_HISTORY_DB    = os.getenv("SNAPSHOT_HISTORY_DB", "data/snapshots.db")
_HISTORY_TTL   = int(os.getenv("SNAPSHOT_HISTORY_TTL_DAYS", "30"))
_HOURS_INTERVAL = int(os.getenv("SNAPSHOT_HISTORY_HOURS_INTERVAL", "1"))

_lock = threading.Lock()


def _conn():
    os.makedirs(os.path.dirname(_HISTORY_DB), exist_ok=True)
    c = sqlite3.connect(_HISTORY_DB, timeout=30)
    c.row_factory = sqlite3.Row
    return c


def init_history():
    c = _conn()
    c.execute("""
        CREATE TABLE IF NOT EXISTS snapshot_archive (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            snapshot_id      TEXT    NOT NULL,
            captured_at      TEXT    NOT NULL,
            snapshot_type    TEXT    NOT NULL DEFAULT 'full',
            -- key metrics
            health_score     REAL,
            slow_query_count INTEGER,
            blocking_count   INTEGER,
            deadlock_count   INTEGER,
            missing_idx_count INTEGER,
            frag_count       INTEGER,
            db_size_mb       REAL,
            -- raw JSON for full restore
            raw_json         TEXT,
            created_at       TEXT    NOT NULL
        )
    """)
    c.execute("""
        CREATE INDEX IF NOT EXISTS idx_captured_at
        ON snapshot_archive(captured_at DESC)
    """)
    c.execute("""
        CREATE INDEX IF NOT EXISTS idx_snapshot_id
        ON snapshot_archive(snapshot_id)
    """)
    c.commit()
    c.close()


def archive_snapshot(snapshot: dict, snapshot_type: str = "full") -> int:
    """
    Persist a snapshot to history archive.
    Called after each collection cycle.
    Returns archive ID.
    """
    init_history()
    now = datetime.utcnow()

    snap_id    = snapshot.get("snapshot_id", now.strftime("%Y%m%d_%H%M%S"))
    captured   = snapshot.get("captured_at", now.isoformat())
    health     = snapshot.get("health_score", 0) or snapshot.get("health", {}).get("health_score", 0)
    slow_q     = len(snapshot.get("slow_queries", []))
    blocking   = len(snapshot.get("blocking_sessions", []))
    deadlocks  = len(snapshot.get("recent_deadlocks", []))
    missing_i  = len(snapshot.get("missing_indexes", []))
    frag_c     = len(snapshot.get("index_fragmentation", []))
    db_size    = _total_db_size(snapshot)

    raw_json   = json.dumps(snapshot, default=str)

    with _lock:
        c = _conn()
        cur = c.cursor()
        cur.execute("""
            INSERT INTO snapshot_archive
                (snapshot_id, captured_at, snapshot_type, health_score,
                 slow_query_count, blocking_count, deadlock_count,
                 missing_idx_count, frag_count, db_size_mb, raw_json, created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
        """, (snap_id, captured, snapshot_type, health,
              slow_q, blocking, deadlocks, missing_i, frag_c, db_size, raw_json, now.isoformat()))
        archive_id = cur.lastrowid
        c.commit()
        c.close()
        return archive_id


def _total_db_size(snapshot: dict) -> float:
    try:
        return sum(
            float(f.get("size_mb", 0) or 0)
            for f in snapshot.get("db_size_info", [])
        )
    except Exception:
        return 0.0


def get_snapshots(limit: int = 100, since: str = None) -> list:
    """Retrieve historical snapshots."""
    init_history()
    with _lock:
        c = _conn()
        if since:
            rows = c.execute(
                "SELECT * FROM snapshot_archive WHERE captured_at >= ? ORDER BY captured_at DESC LIMIT ?",
                (since, limit)
            ).fetchall()
        else:
            rows = c.execute(
                "SELECT * FROM snapshot_archive ORDER BY captured_at DESC LIMIT ?",
                (limit,)
            ).fetchall()
        cols = [d[0] for d in c.execute("PRAGMA table_info(snapshot_archive)").fetchall()]
        c.close()
        return [dict(zip(cols, r)) for r in rows]


def get_trend(metric: str, days: int = 30) -> list:
    """
    Return time-series of a specific metric.
    metric: health_score | slow_query_count | blocking_count |
            deadlock_count | missing_idx_count | frag_count | db_size_mb
    """
    init_history()
    cutoff = (datetime.utcnow() - timedelta(days=days)).isoformat()
    with _lock:
        c = _conn()
        allowed = {
            "health_score", "slow_query_count", "blocking_count",
            "deadlock_count", "missing_idx_count", "frag_count", "db_size_mb"
        }
        col = metric if metric in allowed else "health_score"
        rows = c.execute(
            f"SELECT captured_at, {col} AS value FROM snapshot_archive "
            f"WHERE captured_at >= ? ORDER BY captured_at ASC",
            (cutoff,)
        ).fetchall()
        c.close()
        # Return as array of dicts with metric name as key AND captured_at
        return [{"captured_at": r[0], metric: r[1]} for r in rows]


def get_growth_forecast(metric: str = "db_size_mb", days: int = 14) -> dict:
    """
    Simple linear projection: fit a trend line over last N days.
    Returns: current, daily_growth, projected_value_30d, projected_date_limit
    """
    init_history()
    cutoff = (datetime.utcnow() - timedelta(days=days)).isoformat()
    with _lock:
        c = _conn()
        rows = c.execute(
            f"SELECT captured_at, {metric} FROM snapshot_archive "
            f"WHERE captured_at >= ? AND {metric} IS NOT NULL ORDER BY captured_at ASC",
            (cutoff,)
        ).fetchall()
        c.close()

    if len(rows) < 3:
        return {"available": False, "message": f"Need at least 3 data points, have {len(rows)}"}

    xs = list(range(len(rows)))
    ys = [float(r[1] or 0) for r in rows]
    n  = len(rows)
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n

    num = sum((xs[i] - mean_x) * (ys[i] - mean_y) for i in range(n))
    den = sum((xs[i] - mean_x) ** 2 for i in range(n))

    if den == 0:
        return {"available": False, "message": "No variance in data"}

    slope     = num / den
    intercept = mean_y - slope * mean_x
    current   = ys[-1]

    projected_30d = current + slope * 30
    projected_90d = current + slope * 90

    # Daily growth
    daily_growth = slope

    # Disk limit projection (assume 100GB data file max as baseline)
    disk_limit_gb = 100.0
    if metric == "db_size_mb":
        days_to_limit = (disk_limit_gb * 1024 - current) / max(slope, 0.001)
    else:
        days_to_limit = None

    return {
        "available":           True,
        "metric":             metric,
        "period_days":        days,
        "data_points":        n,
        "current_value":      round(current, 2),
        "daily_growth_mb":    round(slope, 2),
        "projected_30d_mb":   round(projected_30d, 2),
        "projected_90d_mb":   round(projected_90d, 2),
        "days_to_100gb_limit": round(days_to_limit, 0) if days_to_limit else None,
        "trend":              "growing" if slope > 0.01 else "stable" if slope > -0.01 else "shrinking",
        "regression_r2":      round(
            sum((current + slope * x - mean_y) ** 2 for x in xs) /
            max(sum((y - mean_y) ** 2 for y in ys), 0.001), 4
        ),
    }


def get_anomaly_trend(metric: str = "slow_query_count", stdev_threshold: float = 2.0) -> list:
    """
    Find timestamp anomalies where metric exceeds mean + N*stdev.
    """
    init_history()
    cutoff = (datetime.utcnow() - timedelta(days=30)).isoformat()
    with _lock:
        c = _conn()
        rows = c.execute(
            f"SELECT captured_at, {metric} FROM snapshot_archive "
            f"WHERE captured_at >= ? AND {metric} IS NOT NULL ORDER BY captured_at ASC",
            (cutoff,)
        ).fetchall()
        c.close()

    if len(rows) < 5:
        return []

    values = [float(r[1] or 0) for r in rows]
    mean = sum(values) / len(values)
    variance = sum((v - mean) ** 2 for v in values) / len(values)
    std  = variance ** 0.5

    anomalies = []
    for r in rows:
        v = float(r[1] or 0)
        if std > 0 and abs(v - mean) > stdev_threshold * std:
            anomalies.append({
                "timestamp":   r[0],
                "value":       v,
                "mean":        round(mean, 2),
                "stdev":       round(std, 2),
                "deviation_sigma": round(abs(v - mean) / std, 2),
                "type":        "spike" if v > mean else "drop",
            })
    return anomalies


def prune_old_snapshots(ttl_days: int = None) -> int:
    """Delete snapshots older than TTL."""
    init_history()
    ttl = ttl_days or _HISTORY_TTL
    cutoff = (datetime.utcnow() - timedelta(days=ttl)).isoformat()
    with _lock:
        c = _conn()
        cur = c.execute(
            "DELETE FROM snapshot_archive WHERE captured_at < ?", (cutoff,)
        )
        deleted = cur.rowcount
        c.commit()
        c.close()
    return deleted


def archive_current_snapshot() -> int:
    """
    Called from app.py after each collection cycle.
    Archives snapshot to history DB.
    """
    if not os.getenv("SNAPSHOT_HISTORY_ENABLED", "true").lower() == "true":
        return 0

    snap = None
    if os.path.exists(SNAPSHOT_FILE):
        try:
            with open(SNAPSHOT_FILE) as f:
                snap = json.load(f).get("snapshot")
        except Exception:
            pass

    if not snap:
        return 0

    # Prune every 24h
    prune_old_snapshots()
    return archive_snapshot(snap)


def get_snapshot_stats() -> dict:
    init_history()
    with _lock:
        c = _conn()
        total = c.execute("SELECT COUNT(*) FROM snapshot_archive").fetchone()[0]
        oldest = c.execute(
            "SELECT MIN(captured_at) FROM snapshot_archive"
        ).fetchone()[0]
        newest = c.execute(
            "SELECT MAX(captured_at) FROM snapshot_archive"
        ).fetchone()[0]
        days_span = 0
        if oldest and newest:
            o = datetime.fromisoformat(oldest)
            n = datetime.fromisoformat(newest)
            days_span = (n - o).days
        c.close()
        return {
            "total_snapshots":  total,
            "oldest":          oldest,
            "newest":          newest,
            "days_span":       days_span,
            "ttl_days":        _HISTORY_TTL,
        }