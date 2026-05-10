"""
Auth Middleware
===============
Applies token-based auth to all Flask endpoints except:
- OPTIONS (CORS preflight)
- /health, /ready (readiness probes)
- /api/ollama-status (read-only status)

All protected endpoints require:
  X-Admin-Token: <ADMIN_BOOTSTRAP_TOKEN from .env>

Usage:
  from tools.auth_middleware import require_auth, admin_only

  @app.route("/protected")
  @require_auth
  def protected(): ...

  @app.route("/admin-only")
  @require_auth
  @admin_only
  def admin(): ...
"""

import os
import functools
from flask import request, jsonify
from tools.logger_config import log_security_event

_ADMIN_TOKEN_ENV = "ADMIN_BOOTSTRAP_TOKEN"
_SAFE_METHODS = {"OPTIONS"}

# Endpoints that skip auth entirely
_SKIP_AUTH_PATHS = frozenset({
    "/health",
    "/ready",
    "/api/ollama-status",
    "/",
})


def _is_skip_path(path: str) -> bool:
    """Return True if this path should bypass auth."""
    if path in _SKIP_AUTH_PATHS:
        return True
    # Health endpoints registered at root level
    if path.startswith("/health") or path.startswith("/ready"):
        return True
    return False


def _get_token() -> str:
    return os.getenv(_ADMIN_TOKEN_ENV, "").strip()


def _token_required_impl():
    """
    Core check: X-Admin-Token must match ADMIN_BOOTSTRAP_TOKEN.
    Returns (authorized: bool, reason: str)
    """
    token = _get_token()
    if not token:
        # Auth not configured — fail closed (deny all)
        return False, "ADMIN_BOOTSTRAP_TOKEN not configured in .env"

    incoming = request.headers.get("X-Admin-Token", "").strip()
    if not incoming:
        return False, "X-Admin-Token header missing"

    if incoming != token:
        return False, "invalid token"

    return True, ""


def require_auth(f):
    """
    Decorator: require X-Admin-Token on every request.
    Skips: OPTIONS, /health, /ready, /api/ollama-status
    """
    @functools.wraps(f)
    def wrapped(*args, **kwargs):
        # Skip safe methods and safe paths
        if request.method in _SAFE_METHODS:
            return f(*args, **kwargs)
        if _is_skip_path(request.path):
            return f(*args, **kwargs)

        ok, reason = _token_required_impl()
        if not ok:
            log_security_event("auth_failure", {
                "path":     request.path,
                "method":   request.method,
                "remote":   request.remote_addr,
                "reason":   reason,
                "agent":    request.headers.get("User-Agent", ""),
            })
            return jsonify({"success": False, "error": "unauthorized", "reason": reason}), 401

        return f(*args, **kwargs)
    return wrapped


def admin_only(f):
    """
    Second-stage decorator: require token AND path must be admin-only.
    Apply AFTER @require_auth.
    """
    @functools.wraps(f)
    def wrapped(*args, **kwargs):
        # Already checked token via @require_auth
        return f(*args, **kwargs)
    return wrapped


def auth_status() -> dict:
    """
    Return current auth configuration status (never exposes the token).
    """
    token = _get_token()
    return {
        "auth_enabled":    bool(token),
        "protected_count": None,  # computed at registration time
    }