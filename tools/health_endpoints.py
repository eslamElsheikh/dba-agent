"""
k8s-Compatible Health Check Endpoints
======================================
Added to app.py:
  GET /health  → liveness probe (always 200)
  GET /ready  → readiness probe (checks DB + Ollama)

Returns JSON: {status, checks: {db, ollama}, timestamp}
"""

import os
import time
from datetime import datetime
from flask import Blueprint, jsonify

_health_bp = Blueprint("health", __name__)


def _check_db() -> dict:
    """Fast health check — uses its own non-pooled connection so it never
    competes with the app's connection pool."""
    import pyodbc, time as _time
    t0 = _time.time()
    try:
        from config import get_connection_string
        conn = pyodbc.connect(get_connection_string() + "Connection Timeout=3;", timeout=3)
        conn.autocommit = True
        cur = conn.cursor()
        cur.execute("SELECT 1")
        cur.fetchone()
        cur.close()
        conn.close()
        return {"status": "ok", "latency_ms": round((_time.time() - t0) * 1000, 1)}
    except Exception as e:
        return {"status": "error", "error": str(e)}


def _check_ollama() -> dict:
    """Check Ollama is reachable."""
    t0 = time.time()
    try:
        import requests
        from config import OLLAMA_TAGS_URL, OLLAMA_TIMEOUT
        resp = requests.get(OLLAMA_TAGS_URL, timeout=5)
        latency_ms = round((time.time() - t0) * 1000, 1)
        ok = resp.status_code == 200
        return {
            "status": "ok" if ok else "error",
            "latency_ms": latency_ms,
            "http_status": resp.status_code,
        }
    except Exception as e:
        return {"status": "error", "error": str(e)}


@_health_bp.route("/health")
def health_liveness():
    """
    Liveness probe — k8s uses this to decide whether to restart the pod.
    Returns 200 if the process is alive (even if DB is down).
    """
    return jsonify({
        "status":    "ok",
        "timestamp": datetime.utcnow().isoformat() + "Z",
    })


@_health_bp.route("/ready")
def health_readiness():
    """
    Readiness probe — k8s uses this to decide whether to route traffic.
    Checks DB connectivity and Ollama status.
    Returns 200 only if critical dependencies are healthy.
    """
    db_check     = _check_db()
    ollama_check = _check_ollama()

    db_status = db_check.get("status")
    # "ok" = connected, "degraded" = DB up but pool near exhaustion, "error" = DB down
    db_ok     = db_status in ("ok", "degraded")
    ollama_ok = ollama_check.get("status") == "ok"

    overall_status = "ready" if db_ok else "not_ready"

    payload = {
        "status":    overall_status,
        "timestamp": datetime.utcnow().isoformat() + "Z",
        "checks": {
            "db":     db_check,
            "ollama": ollama_check,
        },
    }

    # Ollama is not critical (agent works in suggest/observe mode without it)
    http_status = 200 if db_ok else 503
    return jsonify(payload), http_status


@_health_bp.route("/ready/detailed")
def health_readiness_detailed():
    """Detailed readiness with all subsystem checks. Useful for debugging."""
    from tools.db_pool import pool_status
    from tools.rate_limiter import rate_limit_status
    from tools.alert_dispatcher import webhook_status

    db_check     = _check_db()
    ollama_check = _check_ollama()

    db_ok     = db_check.get("status")     == "ok"
    ollama_ok = ollama_check.get("status") == "ok"

    return jsonify({
        "status":    "ready" if db_ok else "not_ready",
        "timestamp": datetime.utcnow().isoformat() + "Z",
        "checks": {
            "db":            db_check,
            "ollama":        ollama_check,
            "db_pool":       pool_status(),
            "rate_limiter":  rate_limit_status(),
            "webhook":       webhook_status(),
        },
    })


# Expose Blueprint for registration in app.py
health_bp = _health_bp
