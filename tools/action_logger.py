"""
Action Logger
==============
Persists every resolved issue and executed action to data/action_log.json.
Logs: timestamp, issue_type, severity, action_taken, success/failure, mode.
"""

import json
import os
from datetime import datetime, timezone

_LOG_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "action_log.json")


def _load() -> list:
    if os.path.exists(_LOG_PATH):
        try:
            with open(_LOG_PATH) as f:
                return json.load(f)
        except Exception:
            return []
    return []


def _save(entries: list):
    os.makedirs(os.path.dirname(_LOG_PATH), exist_ok=True)
    with open(_LOG_PATH, "w") as f:
        json.dump(entries[-2000:], f, indent=2, default=str)


def log_action(
    issue_type: str,
    severity: str,
    description: str,
    action_taken: str,
    success: bool,
    error: str = None,
    mode: str = None,
    details: dict = None,
):
    """Append one action log entry."""
    entry = {
        "timestamp":     datetime.now(timezone.utc).isoformat(),
        "issue_type":    issue_type,
        "severity":      severity,
        "description":   description,
        "action_taken":  action_taken,
        "success":       success,
        "error":         error,
        "mode":          mode,
        "details":       details or {},
    }
    entries = _load()
    entries.append(entry)
    _save(entries)
    return entry


def get_recent_actions(limit: int = 50) -> list:
    """Return most recent action log entries."""
    entries = _load()
    return entries[-limit:]