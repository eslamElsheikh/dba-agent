"""
Webhook Alert Dispatcher
=========================
Sends POST to configurable webhook when critical events occur.
Triggers:
  - Blocking session detected (wait_sec > threshold)
  - Deadlock detected
  - Health score drops below threshold
  - Collection errors accumulate
  - High CPU or memory pressure

Config via .env:
  WEBHOOK_URL           (required for alerts to fire)
  ALERT_BLOCKING_WAIT_SEC  (default: 30)
  ALERT_DEADLOCK_COUNT     (default: 1)
  ALERT_HEALTH_SCORE_MIN   (default: 50)
  ALERT_COOLDOWN_SEC       (default: 300) — prevent spam
"""

import os
import time
import threading
import requests
from datetime import datetime
from typing import Optional

_WEBHOOK_URL        = os.getenv("WEBHOOK_URL", "").strip()
_ALERT_BLOCKING_WAIT = float(os.getenv("ALERT_BLOCKING_WAIT_SEC", "30"))
_ALERT_DEADLOCK_MIN   = int(os.getenv("ALERT_DEADLOCK_COUNT",     "1"))
_ALERT_HEALTH_MIN     = int(os.getenv("ALERT_HEALTH_SCORE_MIN",   "50"))
_COOLDOWN_SEC         = int(os.getenv("ALERT_COOLDOWN_SEC",       "300"))
_TIMEOUT_SEC          = int(os.getenv("WEBHOOK_TIMEOUT_SEC",       "10"))

# ── Alert type constants ──────────────────────────────────────────────────────
TYPE_BLOCKING    = "blocking"
TYPE_DEADLOCK    = "deadlock"
TYPE_LOW_HEALTH  = "low_health"
TYPE_COLLECTION  = "collection_error"
TYPE_HIGH_CPU    = "high_cpu"
TYPE_HIGH_MEMORY = "high_memory"
TYPE_RATE_LIMIT  = "rate_limit_exceeded"


class _AlertCooldown:
    """Prevents duplicate alerts within cooldown window."""

    def __init__(self, cooldown_sec: int):
        self._cooldown = cooldown_sec
        self._lock     = threading.Lock()
        self._last: dict[str, float] = {}

    def can_fire(self, alert_type: str) -> bool:
        now = time.time()
        with self._lock:
            last = self._last.get(alert_type, 0)
            if now - last < self._cooldown:
                return False
            self._last[alert_type] = now
            return True

    def reset(self, alert_type: str):
        with self._lock:
            self._last.pop(alert_type, None)


_cooldown = _AlertCooldown(_COOLDOWN_SEC)


def dispatch_alert(
    alert_type: str,
    title: str,
    body: str,
    severity: str = "HIGH",
    metadata: dict = None,
    immediate: bool = False,
) -> bool:
    """
    Send an alert to WEBHOOK_URL.
    Returns True if sent, False if skipped (no URL, cooldown, or error).
    Set immediate=True to bypass cooldown.
    """
    if not _WEBHOOK_URL:
        return False

    if not immediate and not _cooldown.can_fire(alert_type):
        return False

    payload = {
        "timestamp":   datetime.utcnow().isoformat() + "Z",
        "alert_type":  alert_type,
        "title":       title,
        "body":        body,
        "severity":    severity,
        "source":      "dba_agent",
        "metadata":   metadata or {},
    }

    try:
        resp = requests.post(
            _WEBHOOK_URL,
            json=payload,
            timeout=_TIMEOUT_SEC,
            headers={"Content-Type": "application/json"},
        )
        return resp.status_code in {200, 201, 202, 204}
    except requests.RequestException:
        return False


def _severity_of(alert_type: str) -> str:
    if alert_type in {TYPE_DEADLOCK, TYPE_BLOCKING}:
        return "CRITICAL"
    if alert_type == TYPE_LOW_HEALTH:
        return "HIGH"
    return "MEDIUM"


def evaluate_and_alert(
    snapshot: dict,
    health_score: int = None,
    collection_errors: list = None,
) -> list[dict]:
    """
    Evaluate a snapshot and fire alerts for any critical conditions.
    Returns list of fired alert descriptors.
    """
    fired = []

    # ── Blocking ─────────────────────────────────────────────────────────────
    for bl in (snapshot.get("blocking_sessions") or []):
        wait = float(bl.get("wait_sec", 0) or 0)
        if wait >= _ALERT_BLOCKING_WAIT:
            ok = dispatch_alert(
                TYPE_BLOCKING,
                f"⚠️ Blocking Session Detected — wait {wait:.0f}s",
                f"Session {bl.get('session_id')} blocked by {bl.get('blocking_session_id')}\n"
                f"Wait type: {bl.get('wait_type', 'N/A')}\n"
                f"DB: {bl.get('db_name', 'N/A')}\n"
                f"Query: {str(bl.get('blocked_query', ''))[:200]}",
                severity="CRITICAL",
                metadata={
                    "session_id":         bl.get("session_id"),
                    "blocking_session_id": bl.get("blocking_session_id"),
                    "wait_sec":           wait,
                    "wait_type":          bl.get("wait_type"),
                    "db_name":            bl.get("db_name"),
                },
            )
            if ok:
                fired.append({"type": TYPE_BLOCKING, "session_id": bl.get("session_id")})

    # ── Deadlocks ────────────────────────────────────────────────────────────
    deadlocks = snapshot.get("recent_deadlocks") or []
    if len(deadlocks) >= _ALERT_DEADLOCK_MIN:
        ok = dispatch_alert(
            TYPE_DEADLOCK,
            f"🔴 Deadlock Detected — {len(deadlocks)} event(s)",
            f"Recent deadlocks: {len(deadlocks)}. Review system_health XE session.",
            severity="CRITICAL",
            metadata={"deadlock_count": len(deadlocks)},
        )
        if ok:
            fired.append({"type": TYPE_DEADLOCK, "count": len(deadlocks)})

    # ── Low health score ──────────────────────────────────────────────────────
    if health_score is not None and health_score < _ALERT_HEALTH_MIN:
        ok = dispatch_alert(
            TYPE_LOW_HEALTH,
            f"🔴 DBA Agent Health Score Low — {health_score}%",
            f"Health score dropped to {health_score}%. Threshold: {_ALERT_HEALTH_MIN}%.",
            severity="HIGH",
            metadata={"health_score": health_score, "threshold": _ALERT_HEALTH_MIN},
        )
        if ok:
            fired.append({"type": TYPE_LOW_HEALTH, "health_score": health_score})

    # ── Collection errors ─────────────────────────────────────────────────────
    errors = collection_errors or (snapshot.get("errors") or [])
    if len(errors) >= 3:
        ok = dispatch_alert(
            TYPE_COLLECTION,
            f"⚠️ Snapshot Collection Errors — {len(errors)} errors",
            f"Collection is incomplete: {'; '.join(errors[:5])}",
            severity="HIGH",
            metadata={"errors": errors[:5]},
        )
        if ok:
            fired.append({"type": TYPE_COLLECTION, "count": len(errors)})

    # ── Extended monitor alerts ───────��───────────────────────────────────────
    ext = snapshot.get("extended") or {}
    cpu_pct = ext.get("cpu_percent")
    if cpu_pct is not None and float(cpu_pct) >= 90:
        ok = dispatch_alert(
            TYPE_HIGH_CPU,
            f"⚠️ High CPU Usage — {cpu_pct}%",
            f"CPU pressure detected: {cpu_pct}%",
            severity="HIGH",
            metadata={"cpu_percent": cpu_pct},
        )
        if ok:
            fired.append({"type": TYPE_HIGH_CPU})

    mem_pct = ext.get("memory_percent")
    if mem_pct is not None and float(mem_pct) >= 90:
        ok = dispatch_alert(
            TYPE_HIGH_MEMORY,
            f"⚠️ High Memory Usage — {mem_pct}%",
            f"Memory pressure detected: {mem_pct}%",
            severity="HIGH",
            metadata={"memory_percent": mem_pct},
        )
        if ok:
            fired.append({"type": TYPE_HIGH_MEMORY})

    return fired


def setup_alert_monitor():
    """
    Called once at app startup to register cooldown.
    (Actual alert evaluation happens inside _run_collection in app.py)
    """
    pass


def webhook_status() -> dict:
    return {
        "webhook_url_configured": bool(_WEBHOOK_URL),
        "webhook_url_masked":     _WEBHOOK_URL[:20] + "..." if _WEBHOOK_URL else None,
        "alert_blocking_wait_sec": _ALERT_BLOCKING_WAIT,
        "alert_deadlock_min":       _ALERT_DEADLOCK_MIN,
        "alert_health_min":         _ALERT_HEALTH_MIN,
        "cooldown_sec":             _COOLDOWN_SEC,
    }