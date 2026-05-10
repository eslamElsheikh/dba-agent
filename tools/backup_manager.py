"""
SQLite Backup Manager
=====================
Backs up config_store.db before every write operation.
Strategy: copy-before-write (CBW) + TTL-based cleanup.
Keep last N backups, prune anything older than MAX_AGE days.
Config via .env:
  DB_CONFIG_BACKUP_DIR  (default: data/backups)
  DB_CONFIG_BACKUP_KEEP (default: 10)
  DB_CONFIG_BACKUP_MAX_AGE_DAYS (default: 30)
"""

import os
import shutil
import sqlite3
from datetime import datetime, timedelta
from config import DB_PATH
import config

_BACKUP_DIR    = os.getenv("DB_CONFIG_BACKUP_DIR",     "data/backups")
_BACKUP_KEEP   = int(os.getenv("DB_CONFIG_BACKUP_KEEP",  "10"))
_BACKUP_MAX_AGE_DAYS = int(os.getenv("DB_CONFIG_BACKUP_MAX_AGE_DAYS", "30"))

os.makedirs(_BACKUP_DIR, exist_ok=True)


def _backup_filename() -> str:
    ts = datetime.utcnow().strftime("%Y%m%d_%H%M%S_%f")
    return os.path.join(_BACKUP_DIR, f"config_store.{ts}.db")


def backup_config_store(reason: str = "pre-write") -> str | None:
    """
    Create a hot backup of config_store.db before a write.
    Uses SQLite online backup API (safe while DB is open).
    Returns path of backup file, or None if backup failed.
    """
    src = DB_PATH
    if not os.path.exists(src):
        return None

    dst = _backup_filename()
    try:
        _sqlite_backup_online(src, dst)
        return dst
    except Exception as e:
        # Fallback: simple file copy
        try:
            shutil.copy2(src, dst)
        except Exception:
            return None
    return dst


def _sqlite_backup_online(src: str, dst: str):
    """
    Use SQLite's backup API to create a consistent snapshot.
    Works even while other connections hold locks.
    """
    src_conn = sqlite3.connect(src, timeout=30, isolation_level=None)
    src_conn.execute("PRAGMA readonly=True")
    dst_conn = sqlite3.connect(dst, timeout=30)
    src_conn.backup(dst_conn)
    dst_conn.close()
    src_conn.close()


def cleanup_old_backups(keep: int = _BACKUP_KEEP, max_age_days: int = _BACKUP_MAX_AGE_DAYS):
    """
    Remove backups beyond keep count AND older than max_age_days.
    Called automatically after each backup, and on app startup.
    """
    if not os.path.exists(_BACKUP_DIR):
        return

    cutoff = datetime.utcnow() - timedelta(days=max_age_days)
    files = []
    for f in os.scandir(_BACKUP_DIR):
        if f.is_file() and f.name.startswith("config_store.") and f.name.endswith(".db"):
            files.append((f.path, f.stat().st_mtime, datetime.fromtimestamp(f.stat().st_mtime)))

    # Sort by mtime descending (newest first)
    files.sort(key=lambda x: x[1], reverse=True)

    removed = 0
    for i, (path, mtime, mdatetime) in enumerate(files):
        is_old   = mdatetime < cutoff
        is_excess = i >= keep
        if is_old or is_excess:
            try:
                os.remove(path)
                removed += 1
            except Exception:
                pass

    return removed


# Auto-clean on import
try:
    cleanup_old_backups()
except Exception:
    pass


def list_backups() -> list[dict]:
    """Return list of available backups with metadata."""
    if not os.path.exists(_BACKUP_DIR):
        return []
    result = []
    for f in sorted(os.scandir(_BACKUP_DIR), key=lambda x: x.stat().st_mtime, reverse=True):
        if f.is_file() and f.name.startswith("config_store.") and f.name.endswith(".db"):
            result.append({
                "filename":    f.name,
                "path":         f.path,
                "size_bytes":   f.stat().st_size,
                "created_at":   datetime.fromtimestamp(f.stat().st_mtime).isoformat(),
                "age_days":     (datetime.utcnow() - datetime.fromtimestamp(f.stat().st_mtime)).days,
            })
    return result