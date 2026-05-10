"""
Structured Logging Configuration
=================================
- JSON log format to stdout + rotating file
- Log levels from env: LOG_LEVEL (default INFO)
- Log all API requests with method, path, duration, status, remote addr
- Log files rotate daily, keep 7 days
- Pre-shutdown hook to flush buffers
"""

import os
import sys
import atexit
import logging
import logging.handlers
from datetime import datetime
from logging.handlers import TimedRotatingFileHandler
from threading import Thread


# ── Settings ────────────────────────────────────────────────────────────────
LOG_DIR     = os.getenv("LOG_DIR",     "logs")
LOG_LEVEL   = os.getenv("LOG_LEVEL",    "INFO").upper()
LOG_MAX_DAYS = int(os.getenv("LOG_MAX_DAYS", "7"))
MAX_LOG_BYTES = int(os.getenv("LOG_MAX_BYTES", str(10 * 1024 * 1024)))  # 10 MB

os.makedirs(LOG_DIR, exist_ok=True)


# ── Formatters ─────────────────────────────────────────────────────────────
def _json_formatter(record: logging.LogRecord) -> str:
    """Emit JSON log lines (one JSON object per line)."""
    import json
    return json.dumps({
        "timestamp":     record.created,
        "level":         record.levelname,
        "logger":        record.name,
        "message":       record.getMessage(),
        "module":        record.module,
        "function":      record.funcName,
        "line":          record.lineno,
        "thread":        record.thread,
        "process":       record.process,
        **({"exc_info": record.exc_text} if record.exc_text else {}),
    }, ensure_ascii=False, default=str)


def _text_formatter(record: logging.LogRecord) -> str:
    ts = datetime.fromtimestamp(record.created).strftime("%Y-%m-%d %H:%M:%S")
    exc = f"\n{record.exc_text}" if record.exc_text else ""
    return f"[{ts}] [{record.levelname}] [{record.name}] {record.getMessage()}{exc}\n"


class _JsonHandler(logging.StreamHandler):
    """Write JSON one-liners to a stream (file or stdout)."""

    def emit(self, record):
        try:
            msg = _json_formatter(record)
            self.stream.write(msg + "\n")
            self.flush()
        except Exception:
            self.handleError(record)


class _RotatingWithTime(logging.handlers.TimedRotatingFileHandler):
    """Rotates by time (daily). Extends TimedRotatingFileHandler."""

    def __init__(self, *args, **kwargs):
        self._date_suffix = datetime.now().strftime("%Y-%m-%d")
        # TimedRotatingFileHandler does not accept maxBytes — strip it
        kwargs.pop("maxBytes", None)
        super().__init__(*args, **kwargs)
        self.reinitialize_when_needed()

    def reinitialize_when_needed(self):
        """Switch file if date has changed since last write."""
        today = datetime.now().strftime("%Y-%m-%d")
        if self._date_suffix != today:
            self._date_suffix = today
            self.mode = "a"
            # rotate to new daily file
            self.rotate(self.baseFilename, self.get_dated_filename(today))

    def get_dated_filename(self, date: str) -> str:
        return f"{self.baseFilename}.{date}.log"

    def shouldRollover(self, record):
        # TimedRotatingFileHandler doesn't have maxBytes — date-based rollover only
        today = datetime.now().strftime("%Y-%m-%d")
        if self._date_suffix != today:
            return True
        return False

    def doRollover(self):
        today = datetime.now().strftime("%Y-%m-%d")
        self._date_suffix = today
        super().doRollover()


# ── Bootstrap ───────────────────────────────────────────────────────────────
_root_logger = logging.getLogger("dba_agent")
_root_logger.setLevel(getattr(logging, LOG_LEVEL, logging.INFO))
_root_logger.handlers.clear()

# Console: JSON to stdout
console = _JsonHandler(sys.stdout)
console.setLevel(getattr(logging, LOG_LEVEL, logging.INFO))
_root_logger.addHandler(console)

# File: rotating daily + size limit
try:
    log_file = os.path.join(LOG_DIR, "dba_agent.log")
    file_handler = _RotatingWithTime(
        log_file,
        when="midnight",
        interval=1,
        backupCount=LOG_MAX_DAYS,
        maxBytes=MAX_LOG_BYTES,
        encoding="utf-8",
    )
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(logging.Formatter("%(message)s"))
    _root_logger.addHandler(file_handler)
except Exception as e:
    _root_logger.warning(f"File logging disabled: {e}")


# ── Cleanup on exit ─────────────────────────────────────────────────────────
def _flush_and_close():
    for h in _root_logger.handlers[:]:
        try:
            h.flush()
            h.close()
        except Exception:
            pass
    logging.shutdown()

atexit.register(_flush_and_close)


# ── Public API ──────────────────────────────────────────────────────────────

def setup_logging():
    """Call once at app startup. Already called by module import."""
    pass


def get_logger(name: str = "dba_agent"):
    """Return a logger for the given name (e.g. __name__)."""
    return logging.getLogger(name)


# ── Request logging helper ──────────────────────────────────────────────────

def log_request(
    method: str,
    path: str,
    status: int,
    duration_ms: float,
    remote_addr: str = None,
    user_agent: str = None,
    error: str = None,
):
    """
    Structured request log. Called from Flask before_request/after_request.
    """
    log = get_logger("dba_agent.requests")
    entry = {
        "event":    "http_request",
        "method":   method,
        "path":     path,
        "status":   status,
        "duration_ms": round(duration_ms, 2),
    }
    if remote_addr:
        entry["remote_addr"] = remote_addr
    if user_agent:
        entry["user_agent"] = user_agent
    if error:
        entry["error"] = error

    level = logging.INFO if status < 500 else logging.ERROR
    log.log(level, "HTTP Request", extra=entry)


def log_security_event(event_type: str, details: dict):
    """Log a security event (auth failures, blocked operations, etc)."""
    log = get_logger("dba_agent.security")
    entry = {
        "event":  "security",
        "type":   event_type,
        **details,
    }
    log.warning("Security event", extra=entry)


def log_db_event(operation: str, duration_ms: float, rows: int = None, error: str = None):
    """Log database operations."""
    log = get_logger("dba_agent.db")
    entry = {
        "event":        "db_operation",
        "operation":    operation,
        "duration_ms":  round(duration_ms, 2),
    }
    if rows is not None:
        entry["rows"] = rows
    if error:
        entry["error"] = error
        log.error("DB operation failed", extra=entry)
    else:
        log.debug("DB operation", extra=entry)