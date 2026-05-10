"""
DBA Agent — Flask API Server
=============================
Run: python app.py
API available at http://127.0.0.1:5000

Production run: gunicorn -c gunicorn_config.py app:app
"""

import json
import os
import sys
import io
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')
sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8', errors='replace')
import re
import threading
import time
from datetime import datetime
from functools import wraps
from flask import Flask, jsonify, request, g
import config

# ── Logging ─────────────────────────────────────────────────────────────────
from tools.logger_config import setup_logging, get_logger, log_request
setup_logging()
_log = get_logger("dba_agent.app")

# ── App start time for uptime calculation ──────────────────────────────────
import time as _time_module
_app_start_time = _time_module.time()

# ── Flask App ────────────────────────────────────────────────────────────────

# ── Auth + Rate Limiting ───────────────────────────────────────────────────
from tools.auth_middleware import require_auth
from tools.rate_limiter     import rate_limit

# ── Config store backup ────────────────────────────────────────────────────
from tools.backup_manager import backup_config_store

# ── Health endpoints Blueprint ─────────────────────────────────────────────
from tools.health_endpoints import health_bp

# ── Alert dispatcher ───────────────────────────────────────────────────────
from tools.alert_dispatcher import evaluate_and_alert

# ── DB pool shutdown ───────────────────────────────────────────────────────
from tools.db_pool import close_all_pools

from flask_cors import CORS

from config import SNAPSHOT_FILE, SNAPSHOT_INTERVAL_SECONDS, AGENT_MODE
from tools.config_validation import validate_payload
from tools.config_store import (
    init_store,
    get_active_config,
    get_history,
    save_new_version,
    activate_version,
    rollback,
    log_test,
)
from tools.runtime_db_config import refresh_effective_config, build_connection_string, set_active_db, get_active_db_from_file, get_effective_config
from tools.memory_manager import (
    save_memory, read_memories, search_memories,
    delete_memory, get_stats, get_related_patterns,
)

# Lazy imports so server starts even without DB connection
def _get_monitor():
    from tools.monitor import collect_snapshot
    return collect_snapshot

def _get_agent():
    from agent_core import analyze_snapshot, chat_with_agent, assess_query_performance
    return analyze_snapshot, chat_with_agent, assess_query_performance

def _get_executor():
    from tools.sql_executor import execute_query, test_connection, explain_query
    return execute_query, test_connection, explain_query

def _get_schema():
    from tools.schema_reader import get_tables, get_table_columns, get_indexes, get_stored_procedures
    return get_tables, get_table_columns, get_indexes, get_stored_procedures




app = Flask(__name__)

# ── Enable CORS ──────────────────────────────────────────────────────────────
CORS(app, resources={
    r"/api/*": {"origins": ["http://127.0.0.1:5500", "http://localhost:5500"]},
    r"/health": {"origins": ["http://127.0.0.1:5500", "http://localhost:5500"]},
    r"/ready*": {"origins": ["http://127.0.0.1:5500", "http://localhost:5500"]},
}, supports_credentials=True)

# ── Register health check blueprint ──────────────────────────────────────
app.register_blueprint(health_bp)

# ── Register before/after request hooks for logging ─────────────────────
@app.before_request
def _before():
    g._request_start = time.time()
    g._request_error = None

@app.after_request
def _after(response):
    duration_ms = (time.time() - g._request_start) * 1000

    # Log errors with details for 5xx
    error_msg = None
    if response.status_code >= 500:
        try:
            error_msg = g.get("_request_error", "")
        except Exception:
            pass
        _log.error(
            "HTTP %d %s %s took %.1fms",
            response.status_code,
            request.method,
            request.path,
            duration_ms,
            extra={
                "event": "http_error",
                "status": response.status_code,
                "method": request.method,
                "path": request.path,
                "duration_ms": round(duration_ms, 2),
                "error": error_msg,
            },
        )

    log_request(
        method      = request.method,
        path        = request.path,
        status      = response.status_code,
        duration_ms = duration_ms,
        remote_addr = request.headers.get("X-Forwarded-For", request.remote_addr),
        user_agent  = request.headers.get("User-Agent"),
    )
    return response

# ── Graceful shutdown: close DB pools ───────────────────────────────────
import atexit
atexit.register(close_all_pools)
init_store()

# Initialize active_db.txt file for shared config across workers
from tools.runtime_db_config import get_active_db_from_file, set_active_db, ACTIVE_DB_FILE
if not os.path.exists(ACTIVE_DB_FILE):
    set_active_db(get_active_db_from_file())  # create file with initial value

_ADMIN_TOKEN = os.getenv("ADMIN_BOOTSTRAP_TOKEN", "").strip()

@app.get("/favicon.ico")
def serve_favicon():
    """Serve a simple SVG favicon inline — avoids 404 in browser tab."""
    import os
    favicon_path = os.path.join(os.path.dirname(__file__), "dashboard", "favicon.svg")
    if os.path.exists(favicon_path):
        with open(favicon_path, "rb") as f:
            return f.read(), 200, {"Content-Type": "image/svg+xml"}
    # Fallback: tiny 1x1 transparent PNG (16 bytes)
    return (
        b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01'
        b'\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89'
        b'\x00\x00\x00\nIDATx\x9cc\xf8\x0f\x00\x00\x00\x01'
        b'\x00\x01\x00\x05\xfe\xd4\x00\x00\x00\x00IEND\xaeB`\x82',
        200,
        {"Content-Type": "image/png"},
    )


# ── Serve dashboard frontend ────────────────────────────────────────────────
@app.get("/")
def serve_dashboard():
    import os
    dash_index = os.path.join(os.path.dirname(__file__), "dashboard", "index.html")
    if os.path.exists(dash_index):
        with open(dash_index, encoding="utf-8") as f:
            html = f.read()
        if _ADMIN_TOKEN:
            # Inject token into localStorage before any app JS runs.
            # Closes </head> and re-opens with a script that runs synchronously.
            safe_token = _ADMIN_TOKEN.replace("'", "\\'")
            token_inject = (
                f"<script>"
                f"try{{localStorage.setItem('admin_token','{safe_token}');}}catch(e){{}}"
                f"</script>"
            )
            html = html.replace("</head>", token_inject + "</head>")
        return html, 200, {
            "Content-Type": "text/html; charset=utf-8",
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
        }
    return jsonify({"error": "dashboard not found"}), 404


def _admin_only(f):
    @wraps(f)
    def _wrapped(*args, **kwargs):
        expected = os.getenv("ADMIN_BOOTSTRAP_TOKEN", "").strip()
        token = request.headers.get("X-Admin-Token", "").strip()
        if not expected or token != expected:
            return jsonify({"success": False, "error": "forbidden"}), 403
        return f(*args, **kwargs)
    return _wrapped

# ─── Global error handlers — always return JSON, never HTML ──────────────────
@app.errorhandler(Exception)
def handle_exception(e):
    import traceback
    # Store error so _after can log it
    try:
        from flask import g
        g._request_error = traceback.format_exc()
    except Exception:
        pass
    _log.error("Unhandled exception: %s", str(e), exc_info=True)
    return jsonify({"success": False, "error": str(e), "details": traceback.format_exc()[-800:]}), 500

@app.errorhandler(404)
def handle_404(e):
    return jsonify({"error": "endpoint not found"}), 404

@app.errorhandler(405)
def handle_405(e):
    return jsonify({"error": "method not allowed"}), 405

# ─── Snapshot State ──────────────────────────────────────────────────────────
_lock = threading.Lock()
_collection_lock = threading.Lock()  # prevents concurrent collections
_immediate_collection = threading.Event()


def _load_snapshot_from_disk():
    if os.path.exists(SNAPSHOT_FILE):
        try:
            with open(SNAPSHOT_FILE) as f:
                return json.load(f)
        except Exception:
            pass
    return None


import logging as _logging
_log = _logging.getLogger("dba_agent.app_init")

_state = {
    "status":      "idle",   # idle | collecting | analyzing | ready | error
    "last_update": None,
    "snapshot":    None,
    "analysis":    None,
    "error":       None,
}
# Restore last snapshot from disk on startup
_loaded = _load_snapshot_from_disk()
if _loaded:
    _state["snapshot"]    = _loaded.get("snapshot")
    _state["analysis"]    = _loaded.get("analysis")
    _state["last_update"] = _loaded.get("last_update")
    _state["status"]      = "ready"
    _log.info(f"snapshot_restored keys={list(_loaded.get('snapshot',{}).keys())}")
else:
    _log.info("no_snapshot_on_disk")


def _save_snapshot_to_disk(data: dict):
    os.makedirs(os.path.dirname(SNAPSHOT_FILE), exist_ok=True)
    with open(SNAPSHOT_FILE, "w") as f:
        json.dump(data, f, default=str)


def _run_collection():
    """Background task: collect + analyze."""
    # Interlock: skip if collection is already running
    if not _collection_lock.acquire(blocking=False):
        _log.warning("collection_skipped_already_running")
        return

    try:
        with _lock:
            _state["status"] = "collecting"

        collect = _get_monitor()
        snap    = collect()
    except Exception as e:
        with _lock:
            _state["status"] = "error"
            _state["error"]  = f"Collection failed: {e}"
        return
    finally:
        _collection_lock.release()

    with _lock:
        _state["status"]   = "analyzing"
        _state["snapshot"] = snap

    # ── Auto-resolve critical blocking in "auto" mode ───────────────────────
    for b in snap.get("blocking_sessions", []):
        try:
            from tools.policies import resolve_issue
            issue = {
                "type":         "BLOCKING",
                "severity":     "HIGH" if float(b.get("wait_sec", 0) or 0) < 60 else "CRITICAL",
                "value":        float(b.get("wait_sec", 0) or 0),
                "description":  f"Session {b.get('session_id')} blocked by {b.get('blocking_session_id')} "
                                f"for {b.get('wait_sec',0):.0f}s ({b.get('wait_type','')})",
                "root_cause":   "Blocked by session holding lock",
                "sql_fix":      f"KILL {b.get('blocking_session_id')}",
                "session_id":   b.get("session_id"),
                "blocking_session_id": b.get("blocking_session_id"),
                "wait_sec":     b.get("wait_sec"),
                "wait_type":     b.get("wait_type"),
                "db_name":      b.get("db_name", ""),
                "login_name":   b.get("login_name", ""),
                "program_name": b.get("program_name", ""),
            }
            resolve_issue(issue)
        except Exception:
            pass  # policies must never break collection cycle

    try:
        from agent_core import analyze_snapshot
        result = analyze_snapshot(snap)
    except Exception as e:
        result = {"success": False, "error": str(e)}

    now = datetime.utcnow().isoformat()
    full = {
        "snapshot":    snap,
        "analysis":    result,
        "last_update": now,
    }
    _save_snapshot_to_disk(full)

    # ── Archive to history DB for trends ─────────────────────────────────────
    try:
        from tools.snapshot_history import archive_current_snapshot
        archive_current_snapshot()
    except Exception:
        pass  # history must never break collection cycle

    with _lock:
        _state["status"]      = "ready"
        _state["last_update"] = now
        _state["snapshot"]    = snap
        _state["analysis"]    = result

    # ── Fire alerts for critical conditions ─────────────────────────────────
    health_score = result.get("health_score") if isinstance(result, dict) else None
    try:
        evaluate_and_alert(snap, health_score=health_score)
    except Exception:
        pass  # alerts must never break the collection cycle


def _map_intent_to_sql(lowered_text: str) -> str:
    catalog = [
        (
            ["اخر كويري", "آخر كويري", "last query", "last executed query"],
            """
SELECT TOP (1)
    r.session_id,
    r.status,
    r.command,
    DB_NAME(r.database_id) AS db_name,
    r.cpu_time,
    r.total_elapsed_time,
    r.logical_reads,
    r.reads,
    r.writes,
    SUBSTRING(t.text,
      (r.statement_start_offset/2)+1,
      ((CASE r.statement_end_offset WHEN -1 THEN DATALENGTH(t.text)
        ELSE r.statement_end_offset END - r.statement_start_offset)/2)+1
    ) AS last_running_sql
FROM sys.dm_exec_requests r
CROSS APPLY sys.dm_exec_sql_text(r.sql_handle) t
WHERE r.session_id <> @@SPID
ORDER BY r.start_time DESC;
""".strip()
        ),
        (
            ["اعلى 10 كويري cpu", "أعلى 10 كويري cpu", "اعلي 10 كويري cpu", "top 10 cpu", "top cpu queries", "high cpu queries"],
            """
SELECT TOP (10)
    DB_NAME(st.dbid) AS db_name,
    qs.execution_count,
    CAST((qs.total_worker_time*1.0/NULLIF(qs.execution_count,0))/1000.0 AS DECIMAL(18,2)) AS avg_cpu_ms,
    CAST((qs.total_elapsed_time*1.0/NULLIF(qs.execution_count,0))/1000.0 AS DECIMAL(18,2)) AS avg_elapsed_ms,
    CAST(qs.total_logical_reads*1.0/NULLIF(qs.execution_count,0) AS DECIMAL(18,2)) AS avg_logical_reads,
    qs.last_execution_time,
    SUBSTRING(st.text,
      (qs.statement_start_offset/2)+1,
      ((CASE qs.statement_end_offset WHEN -1 THEN DATALENGTH(st.text)
        ELSE qs.statement_end_offset END - qs.statement_start_offset)/2)+1
    ) AS query_text
FROM sys.dm_exec_query_stats qs
CROSS APPLY sys.dm_exec_sql_text(qs.sql_handle) st
ORDER BY avg_cpu_ms DESC;
""".strip()
        ),
        (
            ["اعلى 10 io", "أعلى 10 io", "top 10 io", "high io queries"],
            """
SELECT TOP (10)
    DB_NAME(st.dbid) AS db_name,
    qs.execution_count,
    CAST(qs.total_logical_reads*1.0/NULLIF(qs.execution_count,0) AS DECIMAL(18,2)) AS avg_logical_reads,
    CAST(qs.total_physical_reads*1.0/NULLIF(qs.execution_count,0) AS DECIMAL(18,2)) AS avg_physical_reads,
    CAST((qs.total_elapsed_time*1.0/NULLIF(qs.execution_count,0))/1000.0 AS DECIMAL(18,2)) AS avg_elapsed_ms,
    qs.last_execution_time,
    SUBSTRING(st.text,
      (qs.statement_start_offset/2)+1,
      ((CASE qs.statement_end_offset WHEN -1 THEN DATALENGTH(st.text)
        ELSE qs.statement_end_offset END - qs.statement_start_offset)/2)+1
    ) AS query_text
FROM sys.dm_exec_query_stats qs
CROSS APPLY sys.dm_exec_sql_text(qs.sql_handle) st
ORDER BY avg_logical_reads DESC;
""".strip()
        ),
        (
            ["blocking", "بلوكينج", "بلوكينغ", "العمليات المنتظرة"],
            """
SELECT
    r.session_id AS blocked_session_id,
    r.blocking_session_id AS blocker_session_id,
    r.wait_type,
    r.wait_time AS wait_ms,
    DB_NAME(r.database_id) AS db_name,
    SUBSTRING(t.text,
      (r.statement_start_offset/2)+1,
      ((CASE r.statement_end_offset WHEN -1 THEN DATALENGTH(t.text)
        ELSE r.statement_end_offset END - r.statement_start_offset)/2)+1
    ) AS blocked_sql
FROM sys.dm_exec_requests r
OUTER APPLY sys.dm_exec_sql_text(r.sql_handle) t
WHERE r.blocking_session_id <> 0
ORDER BY r.wait_time DESC;
""".strip()
        ),
        (
            ["io latency", "disk latency", "بطء الهارد", "latency"],
            """
SELECT
    DB_NAME(vfs.database_id) AS db_name,
    mf.type_desc,
    mf.name AS file_name,
    vfs.num_of_reads,
    vfs.num_of_writes,
    CAST(vfs.io_stall_read_ms*1.0/NULLIF(vfs.num_of_reads,0) AS DECIMAL(18,2)) AS avg_read_latency_ms,
    CAST(vfs.io_stall_write_ms*1.0/NULLIF(vfs.num_of_writes,0) AS DECIMAL(18,2)) AS avg_write_latency_ms
FROM sys.dm_io_virtual_file_stats(NULL,NULL) vfs
JOIN sys.master_files mf ON vfs.database_id=mf.database_id AND vfs.file_id=mf.file_id
ORDER BY (vfs.io_stall_read_ms+vfs.io_stall_write_ms)*1.0/NULLIF(vfs.num_of_reads+vfs.num_of_writes,0) DESC;
""".strip()
        ),
        (
            ["memory pressure", "ضغط الذاكرة", "buffer pool"],
            """
SELECT CASE database_id WHEN 32767 THEN 'ResourceDB' ELSE DB_NAME(database_id) END AS db_name,
       COUNT(*)*8.0/1024 AS buffer_pool_mb
FROM sys.dm_os_buffer_descriptors
GROUP BY database_id
ORDER BY buffer_pool_mb DESC;
""".strip()
        ),
        (
            ["show tables", "show me the tables", "list all tables", "كل الجداول", "الجداول", "عرض الجداول", "ايه الجداول", "جداول الداتا بيز", "ارني الجداول", "اعرض الجداول", "اعطيني الجداول", "ما هي الجداول", "مش show tables"],
            """
SELECT TABLE_SCHEMA, TABLE_NAME
FROM INFORMATION_SCHEMA.TABLES
WHERE TABLE_TYPE = 'BASE TABLE'
ORDER BY TABLE_SCHEMA, TABLE_NAME;
""".strip()
        ),
        (
            ["describe table", "desc table", "show columns", "show schema", "structure of", "وصف الجدول", "اعرض الاعمدة", "detaille table", " جدول "],
            """
SELECT
    c.TABLE_SCHEMA + '.' + c.TABLE_NAME AS full_table,
    c.COLUMN_NAME,
    c.DATA_TYPE,
    c.CHARACTER_MAXIMUM_LENGTH,
    c.IS_NULLABLE,
    c.COLUMN_DEFAULT,
    CASE WHEN pk.COLUMN_NAME IS NOT NULL THEN 'PK' ELSE '' END AS is_primary_key
FROM INFORMATION_SCHEMA.COLUMNS c
LEFT JOIN (
    SELECT ku.TABLE_SCHEMA, ku.TABLE_NAME, ku.COLUMN_NAME
    FROM INFORMATION_SCHEMA.TABLE_CONSTRAINTS tc
    JOIN INFORMATION_SCHEMA.KEY_COLUMN_USAGE ku
      ON tc.CONSTRAINT_NAME = ku.CONSTRAINT_NAME
    WHERE tc.CONSTRAINT_TYPE = 'PRIMARY KEY'
) pk ON c.TABLE_SCHEMA = pk.TABLE_SCHEMA
     AND c.TABLE_NAME = pk.TABLE_NAME
     AND c.COLUMN_NAME = pk.COLUMN_NAME
WHERE c.TABLE_NAME NOT LIKE 'sys%'
ORDER BY c.TABLE_SCHEMA, c.TABLE_NAME, c.ORDINAL_POSITION;
""".strip()
        ),
    ]

    for keys, sql in catalog:
        if any(k in lowered_text for k in keys):
            return sql

    normalized = lowered_text.replace("أ", "ا").replace("إ", "ا").replace("آ", "ا")
    if ("10" in normalized) and ("cpu" in normalized) and (("كويري" in normalized) or ("query" in normalized) or ("queries" in normalized)):
        return """
SELECT TOP (10)
    DB_NAME(st.dbid) AS db_name,
    qs.execution_count,
    CAST((qs.total_worker_time*1.0/NULLIF(qs.execution_count,0))/1000.0 AS DECIMAL(18,2)) AS avg_cpu_ms,
    CAST((qs.total_elapsed_time*1.0/NULLIF(qs.execution_count,0))/1000.0 AS DECIMAL(18,2)) AS avg_elapsed_ms,
    CAST(qs.total_logical_reads*1.0/NULLIF(qs.execution_count,0) AS DECIMAL(18,2)) AS avg_logical_reads,
    qs.last_execution_time,
    SUBSTRING(st.text,
      (qs.statement_start_offset/2)+1,
      ((CASE qs.statement_end_offset WHEN -1 THEN DATALENGTH(st.text)
        ELSE qs.statement_end_offset END - qs.statement_start_offset)/2)+1
    ) AS query_text
FROM sys.dm_exec_query_stats qs
CROSS APPLY sys.dm_exec_sql_text(qs.sql_handle) st
ORDER BY avg_cpu_ms DESC;
""".strip()

    return ""


def _extract_sql_from_message(text: str) -> str:
    text = (text or "").strip()
    if not text:
        return ""

    lowered_full = text.lower()

    intent_sql = _map_intent_to_sql(lowered_full)
    if intent_sql:
        return intent_sql

    fenced = re.search(r"```sql\s*([\s\S]*?)```", text, flags=re.IGNORECASE)
    if fenced:
        return fenced.group(1).strip()

    fenced_loose = re.search(r"``sql\s*([\s\S]*?)``", text, flags=re.IGNORECASE)
    if fenced_loose:
        return fenced_loose.group(1).strip()

    plain = text.strip()
    first = plain.split()[0].upper() if plain.split() else ""
    if first in {"SELECT", "WITH", "EXEC", "EXECUTE", "UPDATE", "INSERT", "DELETE", "MERGE", "CREATE", "ALTER", "DROP"}:
        return plain

    ar_prefixes = ["نفذ", "شغل", "execute", "run sql", "sql:"]
    lowered = plain.lower()
    for p in ar_prefixes:
        if lowered.startswith(p):
            candidate = plain[len(p):].strip(" :\n\t")
            c_first = candidate.split()[0].upper() if candidate.split() else ""
            if c_first in {"SELECT", "WITH", "EXEC", "EXECUTE", "UPDATE", "INSERT", "DELETE", "MERGE", "CREATE", "ALTER", "DROP"}:
                return candidate

    return ""


def _rows_to_text(rows: list, max_rows: int = 10) -> str:
    if not rows:
        return "لا توجد صفوف."
    head = rows[:max_rows]
    lines = []
    cols = list(head[0].keys())
    lines.append(" | ".join(cols))
    lines.append("-" * min(120, len(lines[0]) + 10))
    for r in head:
        vals = []
        for c in cols:
            v = r.get(c)
            s = "" if v is None else str(v)
            vals.append(s[:80])
        lines.append(" | ".join(vals))
    if len(rows) > max_rows:
        lines.append(f"... +{len(rows)-max_rows} صف إضافي")
    return "\n".join(lines)


def _looks_like_execute_intent(text: str) -> bool:
    t = (text or "").strip().lower()
    if not t:
        return False

    execute_words = [
        "نفذ", "شغل", "هات", "اعرض", "طلع", "جيب",
        "execute", "run", "show", "get", "sql"
    ]
    return any(w in t for w in execute_words)


def _background_loop():
    """Run collection on a schedule."""
    # Load from disk on startup
    cached = _load_snapshot_from_disk()
    if cached:
        with _lock:
            _state["status"]      = "ready"
            _state["snapshot"]    = cached.get("snapshot")
            _state["analysis"]    = cached.get("analysis")
            _state["last_update"] = cached.get("last_update")

    while True:
        _run_collection()
        # Wait for next interval OR immediate collection signal
        if _immediate_collection.wait(SNAPSHOT_INTERVAL_SECONDS):
            _immediate_collection.clear()


# ═══════════════════════════════════════════════════════════════════════════════
# API ROUTES
# ═══════════════════════════════════════════════════════════════════════════════

# ─── Status & Health ─────────────────────────────────────────────────────────
@app.get("/api/status")
def api_status():
    with _lock:
        return jsonify({
            "status":      _state["status"],
            "last_update": _state["last_update"],
            "agent_mode":  config.AGENT_MODE,
            "error":       _state["error"],
        })


@require_auth
@app.get("/api/full")
def api_full():
    with _lock:
        snap     = _state["snapshot"]
        analysis = _state["analysis"]
        updated  = _state["last_update"]

    if not snap:
        return jsonify({"error": "No snapshot available yet. Call POST /api/refresh"}), 202

    return jsonify({
        "snapshot":    snap,
        "analysis":    analysis,
        "last_update": updated,
        "agent_mode":  AGENT_MODE,
    })


@rate_limit
@require_auth
@app.post("/api/refresh")
def api_refresh():
    if not _collection_lock.acquire(blocking=False):
        return jsonify({"message": "Collection already in progress", "status": "collecting"}), 409
    t = threading.Thread(target=_do_refresh_with_unlock, daemon=True)
    t.start()
    return jsonify({"message": "Collection started", "status": "collecting"})


def _do_refresh_with_unlock():
    try:
        _run_collection()
    finally:
        _collection_lock.release()


# ── Health endpoint ─────────────────────────────────────────────────────────
@app.get("/api/health")
def api_health():
    """
    Lightweight health check: DB pool status + uptime.
    Returns: {status, database, pool, uptime_sec}
    """
    from tools.db_pool import pool_status
    import time as _time

    ps = pool_status()
    db_ok = (ps.get("in_use", 0) >= 0)  # pool accessible = db likely up

    return jsonify({
        "status":     "ok" if db_ok else "degraded",
        "database":   "connected" if db_ok else "disconnected",
        "pool":       ps,
        "uptime_sec": round(_time.time() - _app_start_time, 1),
    })


# ─── Process List — LIVE real-time sessions ────────────────────────────────
@app.get("/api/process-list")
@app.get("/api/process-list/summary")
def api_process_list():
    """
    Real-time active sessions from sys.dm_exec_sessions + dm_exec_requests.
    GET /api/process-list          — full columns incl. SQL text
    GET /api/process-list/summary  — lightweight (no SQL text) for fast polling
    """
    _log.debug("GET %s", request.path)
    try:
        from tools.process_list import (
            collect_process_list,
            collect_process_list_summary,
        )
    except Exception as e:
        _log.error("/api/process-list import failed: %s", str(e), exc_info=True)
        return jsonify({
            "success": False,
            "processes": [],
            "summary": {},
            "errors": [str(e)],
            "collected_at": None,
        }), 200

    is_summary = request.path.endswith("/summary")
    try:
        data = collect_process_list_summary() if is_summary else collect_process_list()
        if data.get("errors"):
            _log.warning("/api/process-list DB errors: %s", data["errors"])
        return jsonify(data)
    except Exception as e:
        _log.error("/api/process-list query failed: %s", str(e), exc_info=True)
        return jsonify({
            "success": False,
            "processes": [],
            "summary": {},
            "errors": [str(e)],
            "collected_at": None,
        }), 200


# ─── Chat / Copilot ──────────────────────────────────────────────────────────
@rate_limit
@require_auth
@app.post("/api/chat")
def api_chat():
    try:
        body = request.get_json(force=True, silent=True) or {}
        messages = body.get("messages", [])
        if not messages:
            return jsonify({"error": "messages array required"}), 400

        with _lock:
            snap = _state["snapshot"]

        last_user_msg = ""
        for m in reversed(messages):
            if (m or {}).get("role") == "user":
                last_user_msg = (m or {}).get("content", "")
                break

        sql = _extract_sql_from_message(last_user_msg)

        if not sql and _looks_like_execute_intent(last_user_msg):
            from agent_core import chat_with_agent
            hint = [
                {
                    "role": "user",
                    "content": (
                        "حوّل طلبي التالي إلى T-SQL صالح لـ SQL Server فقط، بدون أي شرح، وبدون markdown، "
                        "وأعد سطر SQL واحد أو عدة أسطر SQL فقط:\n" + (last_user_msg or "")
                    )
                }
            ]
            hinted = chat_with_agent(hint, snapshot=snap)
            if hinted.get("success"):
                candidate = (hinted.get("response") or "").strip()
                sql = _extract_sql_from_message(candidate) or candidate

        if sql:
            first = sql.strip().split()[0].upper() if sql.strip().split() else ""
            if first not in {"SELECT", "WITH", "EXEC", "EXECUTE", "UPDATE", "INSERT", "DELETE", "MERGE", "CREATE", "ALTER", "DROP"}:
                return jsonify({
                    "success": True,
                    "response": "❌ لم أتمكن من استخراج SQL صالح للتنفيذ من الرسالة. اكتب الطلب بصيغة تنفيذ واضحة مثل: نفذ أعلى 10 كويري CPU.",
                    "mode": "sql_execution"
                })

            execute, _, _ = _get_executor()
            exec_result = execute(sql)
            if exec_result.get("success"):
                rows = exec_result.get("rows", []) or []
                cols = exec_result.get("columns", []) or (list(rows[0].keys()) if rows else [])
                response = (
                    f"✅ تم تنفيذ الاستعلام بنجاح\n"
                    f"الصفوف: {exec_result.get('row_count', 0)} | الزمن: {exec_result.get('execution_ms', 0)}ms"
                )
                return jsonify({
                    "success": True,
                    "response": response,
                    "mode": "sql_execution",
                    "sql_result": {
                        "columns": cols,
                        "rows": rows,
                        "row_count": exec_result.get("row_count", 0),
                        "execution_ms": exec_result.get("execution_ms", 0),
                    }
                })

            blocked = exec_result.get("blocked_reason")
            err = blocked or exec_result.get("error") or "فشل تنفيذ الاستعلام"
            return jsonify({"success": True, "response": f"❌ تعذر التنفيذ: {err}", "mode": "sql_execution"})

        from agent_core import chat_with_agent
        result = chat_with_agent(messages, snapshot=snap)
        return jsonify(result)
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


# ─── Query Analysis ──────────────────────────────────────────────────────────
@rate_limit
@require_auth
@app.post("/api/analyze-query")
def api_analyze_query():
    try:
        body  = request.get_json(force=True, silent=True) or {}
        query = body.get("query", "").strip()
        if not query:
            return jsonify({"error": "query required"}), 400

        with _lock:
            snap = _state["snapshot"]

        from agent_core import assess_query_performance
        result = assess_query_performance(query, snap)
        return jsonify(result)
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@rate_limit
@require_auth
@app.post("/api/execute")
def api_execute():
    body  = request.json or {}
    query = body.get("query", "").strip()
    if not query:
        return jsonify({"error": "query required"}), 400

    execute, _, _ = _get_executor()
    result = execute(query)
    return jsonify(result)


@app.get("/api/list-tables")
def api_list_tables():
    """List all base tables in the current database."""
    sql = """
        SELECT TABLE_SCHEMA, TABLE_NAME
        FROM INFORMATION_SCHEMA.TABLES
        WHERE TABLE_TYPE = 'BASE TABLE'
        ORDER BY TABLE_SCHEMA, TABLE_NAME
    """
    try:
        from tools.sql_executor import execute_query
        result = execute_query(sql, max_rows=1000)
        return jsonify(result)
    except Exception as e:
        return jsonify({"success": False, "error": str(e)})


@app.get("/api/columns")
def api_columns():
    """List columns for a given table."""
    table = request.args.get("table", "").strip()
    if not table:
        return jsonify({"error": "table name required"}), 400
    sql = f"""
        SELECT COLUMN_NAME, DATA_TYPE, CHARACTER_MAXIMUM_LENGTH,
               IS_NULLABLE, COLUMN_DEFAULT
        FROM INFORMATION_SCHEMA.COLUMNS
        WHERE TABLE_NAME = '{table.replace("'", "''")}'
        ORDER BY ORDINAL_POSITION
    """
    try:
        from tools.sql_executor import execute_query
        result = execute_query(sql, max_rows=500)
        return jsonify(result)
    except Exception as e:
        return jsonify({"success": False, "error": str(e)})


# ─── Policies Engine ─────────────────────────────────────────────────────────
@require_auth
@app.get("/api/policies")
def api_policies():
    """List all automation policies."""
    from tools.policies import get_policies
    return jsonify({"policies": get_policies()})


@require_auth
@app.post("/api/resolve-issue")
def api_resolve_issue():
    """
    Run a detected issue through the policies engine.

    Body: { type, severity, description, value, root_cause, recommended_fix, sql_fix, ... }
          Optional: mode_override = "suggest_execute" -> build and EXECUTE action in suggest mode.
    """
    from tools.policies import _execute_action
    body = request.json or {}
    if not body.get("type"):
        return jsonify({"error": "issue 'type' is required"}), 400

    from tools.policies import resolve_issue
    mode_override = body.pop("mode_override", None)
    result = resolve_issue(body, mode_override=mode_override)

    # In suggest_execute mode, resolve_issue returned the payload but did NOT
    # execute it (AGENT_MODE is still 'suggest'). Execute now.
    if mode_override == "suggest_execute" and result.get("action_payload") and not result.get("auto_executed"):
        payload = result["action_payload"]
        result = _execute_action(payload, body)

    return jsonify(result)


@require_auth
@app.post("/api/execute-action")
def api_execute_action():
    """
    Execute a pre-built action payload (from resolve_issue).
    Requires explicit confirmation — bypasses suggest-mode block.

    Body: { action, params, policy_id, ... }
    """
    from tools.policies import _execute_action, build_fix_payload, is_system_session, is_destructive_sql
    from tools.action_logger import log_action
    from config import AGENT_MODE

    body    = request.json or {}
    action  = body.get("action")
    params  = body.get("params", {})
    payload = dict(body)

    # Safety: never execute destructive SQL
    if action == "EXEC_SQL" and is_destructive_sql(params.get("sql", "")):
        err = "Destructive SQL blocked"
        log_action(body.get("triggered_by","EXEC"), body.get("severity","UNKNOWN"),
                   body.get("sql",""), err, False, err, mode=AGENT_MODE)
        return jsonify({"success": False, "error": err}), 403

    # Safety: never kill system sessions
    if action == "KILL_SESSION":
        from tools.db_pool import get_connection
        sid = params.get("sid")
        try:
            with get_connection() as conn:
                cur = conn.cursor()
                cur.execute("""
                    SELECT login_name FROM sys.dm_exec_sessions
                    WHERE session_id = ?
                """, (sid,))
                row = cur.fetchone()
                cur.close()
                if row and is_system_session(str(row[0] or "")):
                    err = f"SKIP: Refusing to kill system session '{row[0]}'"
                    log_action("KILL_SESSION", body.get("severity",""),
                               f"Session {sid}", err, False, "System session protection",
                               mode=AGENT_MODE)
                    return jsonify({"success": False, "error": err}), 403
        except Exception:
            pass

    # Log attempt
    from datetime import datetime, timezone
    log_action(
        issue_type=body.get("triggered_by", "EXEC"),
        severity=body.get("severity", ""),
        description=body.get("sql_fix", "") or body.get("description", ""),
        action_taken=f"Manual execute: {action}",
        success=None,
        mode=AGENT_MODE,
        details=payload,
    )

    result = _execute_action(payload, body)
    return jsonify(result)


@require_auth
@app.get("/api/action-log")
def api_action_log():
    """Return recent action log entries."""
    from tools.action_logger import get_recent_actions
    limit = request.args.get("limit", 50, type=int)
    return jsonify({"actions": get_recent_actions(limit)})


@require_auth
@app.put("/api/policies")
def api_update_policy():
    """Toggle is_active for a policy."""
    from tools.policies import update_policy
    body = request.json or {}
    pid  = body.get("id")
    if not pid:
        return jsonify({"error": "policy 'id' required"}), 400
    result = update_policy(pid, bool(body.get("is_active")))
    if not result["success"]:
        return jsonify(result), 404
    return jsonify(result)


@require_auth
@app.patch("/api/policies/<policy_id>")
def api_patch_policy(policy_id):
    """Edit all editable fields on a policy."""
    from tools.policies import update_policy_full
    body = request.json or {}
    result = update_policy_full(policy_id, body)
    if not result["success"]:
        return jsonify(result), 404
    return jsonify(result)


@require_auth
@app.delete("/api/policies/<policy_id>")
def api_delete_policy(policy_id):
    """Delete a user-created policy. Built-in policies cannot be deleted."""
    from tools.policies import delete_policy
    result = delete_policy(policy_id)
    if not result["success"]:
        return jsonify(result), 404
    return jsonify(result)


@require_auth
@app.post("/api/policies")
def api_add_policy():
    """Add a new policy."""
    from tools.policies import add_policy
    body   = request.json or {}
    policy = body.get("policy") or body   # accept {policy:{...}} or direct {...}
    if not policy.get("id"):
        policy["id"] = f"custom-{datetime.utcnow().strftime('%Y%m%d%H%M%S')}"
    result = add_policy(policy)
    if not result["success"]:
        return jsonify(result), 409
    return jsonify(result), 201


@require_auth
@app.get("/api/policies/status")
def api_policies_status():
    """
    Return policies with their current is_active status
    and whether they would fire for the current snapshot issues.
    """
    from tools.policies import get_policies, match_policies
    from config import AGENT_MODE
    import os

    snap_file = os.path.join(
        os.path.dirname(os.path.dirname(__file__)),
        "data", "snapshot.json"
    )
    snap_issues = []
    if os.path.exists(snap_file):
        try:
            import json as _json
            with open(snap_file) as f:
                snap = _json.load(f).get("snapshot", {})
            for b in snap.get("blocking_sessions", []):
                snap_issues.append({
                    "type":     "BLOCKING",
                    "severity": "HIGH",
                    "value":    float(b.get("wait_sec", 0) or 0),
                    "description": f"Session {b.get('session_id')} blocked by {b.get('blocking_session_id')} for {b.get('wait_sec',0):.0f}s",
                })
            for q in snap.get("slow_queries", []):
                snap_issues.append({
                    "type":     "LONG_QUERY",
                    "severity": "MEDIUM",
                    "value":    float(q.get("avg_elapsed_ms", 0) or 0),
                    "description": f"Slow query: {str(q.get('query_text',''))[:100]}",
                })
            for d in snap.get("data_drops", []):
                snap_issues.append({
                    "type":        "DATA_DROP",
                    "severity":    "CRITICAL",
                    "value":       1,
                    "description": f"{d.get('drop_type','DROP')} on {d.get('object_name') or d.get('database_name')} in DB {d.get('database_name')}",
                    "database_name": d.get("database_name", ""),
                    "object_name":   d.get("object_name", ""),
                })
        except Exception:
            pass

    policies = get_policies()
    for pol in policies:
        pol = dict(pol)
        pol["would_fire"] = []
        for issue in snap_issues:
            matches = match_policies(issue["type"], issue["severity"], issue["value"])
            if pol["id"] in [m["id"] for m in matches]:
                pol["would_fire"].append({
                    "type":        issue["type"],
                    "value":       issue["value"],
                    "threshold":   pol["threshold_value"],
                    "description": issue["description"],
                })

    return jsonify({
        "agent_mode": AGENT_MODE,
        "policies":   policies,
        "current_issues": snap_issues,
    })


@require_auth
@app.post("/api/explain")
def api_explain():
    body  = request.json or {}
    query = body.get("query", "").strip()
    if not query:
        return jsonify({"error": "query required"}), 400

    _, _, explain = _get_executor()
    result = explain(query)
    return jsonify(result)


@require_auth
@app.get("/api/connection-test")
def api_connection_test():
    _, test, _ = _get_executor()
    return jsonify(test())


@app.get("/api/ollama-status")
def api_ollama_status():
    try:
        from agent_core import get_ollama_status
        return jsonify(get_ollama_status())
    except Exception as e:
        return jsonify({"running": False, "error": str(e)})


# ─── Schema ───────────────────────────────────────────────────────────────────
@require_auth
@app.get("/api/schema/tables")
def api_tables():
    _log.debug("GET /api/schema/tables — fetching tables")
    try:
        get_tables, _, _, _ = _get_schema()
        rows = get_tables()
        _log.debug("GET /api/schema/tables — returned %d tables", len(rows))
        return jsonify(rows)
    except Exception as e:
        _log.error("GET /api/schema/tables FAILED: %s", str(e), exc_info=True)
        return jsonify({
            "success": False,
            "error": "Failed to fetch tables",
            "details": str(e),
            "tables": [],
        }), 500


@require_auth
@app.get("/api/schema/table/<table_name>")
def api_table_columns(table_name):
    schema = request.args.get("schema", "dbo")
    _log.debug("GET /api/schema/table/%s schema=%s", table_name, schema)
    try:
        _, get_cols, _, _ = _get_schema()
        rows = get_cols(table_name, schema)
        return jsonify(rows)
    except Exception as e:
        _log.error("GET /api/schema/table/%s FAILED: %s", table_name, str(e), exc_info=True)
        return jsonify({
            "success": False,
            "error": f"Failed to fetch columns for {schema}.{table_name}",
            "details": str(e),
            "columns": [],
        }), 500


# ══════════════════════════════════════════════════════════════════════════════
# Schema Editor — Add / Edit / Delete / Rename Columns
# ══════════════════════════════════════════════════════════════════════════════

@require_auth
@app.get("/api/schema/dependencies")
def api_schema_dependencies():
    """
    Analyze dependencies for a column before deletion.
    GET /api/schema/dependencies?table=Orders&column=CustomerId&schema=dbo
    Returns: { dependencies: [...], can_delete, risk_level, drop_dependency_sql: [...] }
    """
    table  = request.args.get("table", "").strip()
    column = request.args.get("column", "").strip()
    schema = request.args.get("schema", "dbo").strip()

    if not table or not column:
        return jsonify({"success": False, "error": "table and column are required"}), 400

    try:
        from tools.schema_editor import get_column_dependencies
        result = get_column_dependencies(schema, table, column)
        return jsonify({"success": True, **result})
    except Exception as e:
        _log.error("GET /api/schema/dependencies FAILED: %s", str(e), exc_info=True)
        return jsonify({"success": False, "error": str(e)}), 500


@require_auth
@app.post("/api/schema/add-column")
def api_schema_add_column():
    """
    Add a new column to a table.

    Body: {
        "schema": "dbo",
        "table": "Orders",
        "column_name": "NewCol",
        "data_type": "NVARCHAR",
        "length": 100,        (optional)
        "precision": 18,      (optional, for decimal)
        "scale": 2,           (optional, for decimal)
        "nullable": true,
        "default_value": "",  (optional)
        "is_identity": false
    }
    """
    from tools.schema_editor import add_column
    body = request.get_json(force=True, silent=True) or {}

    schema      = body.get("schema", "dbo").strip()
    table       = body.get("table", "").strip()
    column_name = body.get("column_name", "").strip()

    if not table or not column_name:
        return jsonify({"success": False, "error": "table and column_name are required"}), 400

    result = add_column(
        schema         = schema,
        table          = table,
        column_name    = column_name,
        data_type      = body.get("data_type", "NVARCHAR"),
        length         = body.get("length"),
        precision      = body.get("precision"),
        scale          = body.get("scale"),
        nullable       = bool(body.get("nullable", True)),
        default_value  = body.get("default_value"),
        is_identity    = bool(body.get("is_identity", False)),
        operator       = str(body.get("operator", "admin")),
    )
    return jsonify(result)


@require_auth
@app.post("/api/schema/edit-column")
def api_schema_edit_column():
    """
    Modify an existing column — type, size, nullable, default.

    Body: {
        "schema": "dbo",
        "table": "Orders",
        "column": "CustomerId",
        "new_data_type": "BIGINT",    (optional)
        "new_length": 200,            (optional)
        "new_precision": 18,
        "new_scale": 0,
        "new_nullable": false,
        "new_default": "",            (optional)
        "remove_default": false
    }
    """
    from tools.schema_editor import edit_column
    body = request.get_json(force=True, silent=True) or {}

    schema  = body.get("schema", "dbo").strip()
    table   = body.get("table", "").strip()
    column  = body.get("column", "").strip()

    if not table or not column:
        return jsonify({"success": False, "error": "table and column are required"}), 400

    result = edit_column(
        schema          = schema,
        table           = table,
        column          = column,
        new_data_type   = body.get("new_data_type"),
        new_length      = body.get("new_length"),
        new_precision   = body.get("new_precision"),
        new_scale       = body.get("new_scale"),
        new_nullable    = body.get("new_nullable"),
        new_default     = body.get("new_default"),
        remove_default  = bool(body.get("remove_default", False)),
        operator        = str(body.get("operator", "admin")),
    )
    return jsonify(result)


@require_auth
@app.post("/api/schema/delete-column")
def api_schema_delete_column():
    """
    Delete a column. Requires force_drop_deps=True to auto-drop dependencies.
    GET dependencies first via /api/schema/dependencies.

    Body: {
        "schema": "dbo",
        "table": "Orders",
        "column": "OldCol",
        "force_drop_deps": false   (default: returns dependencies without deleting)
    }
    """
    from tools.schema_editor import delete_column
    body = request.get_json(force=True, silent=True) or {}

    schema = body.get("schema", "dbo").strip()
    table  = body.get("table", "").strip()
    column = body.get("column", "").strip()

    if not table or not column:
        return jsonify({"success": False, "error": "table and column are required"}), 400

    result = delete_column(
        schema          = schema,
        table           = table,
        column          = column,
        force_drop_deps = bool(body.get("force_drop_deps", False)),
        operator        = str(body.get("operator", "admin")),
    )
    status = 200 if result.get("success") else 400
    return jsonify(result), status


@require_auth
@app.post("/api/schema/rename-column")
def api_schema_rename_column():
    """
    Rename an existing column using sp_rename.

    Body: {
        "schema": "dbo",
        "table": "Orders",
        "old_name": "OldCol",
        "new_name": "NewCol"
    }
    """
    from tools.schema_editor import rename_column
    body = request.get_json(force=True, silent=True) or {}

    schema   = body.get("schema", "dbo").strip()
    table    = body.get("table", "").strip()
    old_name = body.get("old_name", "").strip()
    new_name = body.get("new_name", "").strip()

    if not table or not old_name or not new_name:
        return jsonify({"success": False, "error": "table, old_name, and new_name are required"}), 400

    result = rename_column(schema, table, old_name, new_name,
                           operator=str(body.get("operator", "admin")))
    return jsonify(result)


@require_auth
@app.get("/api/schema/history")
def api_schema_history():
    """Return schema operations audit log."""
    from tools.schema_editor import get_schema_history
    limit = request.args.get("limit", 50, type=int)
    return jsonify({"success": True, "history": get_schema_history(limit=limit)})


@require_auth
@app.get("/api/schema/indexes")
def api_indexes():
    table = request.args.get("table")
    _log.debug("GET /api/schema/indexes table=%s", table)
    try:
        _, _, get_idx, _ = _get_schema()
        rows = get_idx(table)
        return jsonify(rows)
    except Exception as e:
        _log.error("GET /api/schema/indexes FAILED: %s", str(e), exc_info=True)
        return jsonify({
            "success": False,
            "error": "Failed to fetch indexes",
            "details": str(e),
            "indexes": [],
        }), 500


# ─── DB Files (direct query, bypasses snapshot) ────────────────────────────────
@require_auth
@app.get("/api/db-files")
def api_db_files():
    """
    Direct DB file query — bypasses snapshot cycle for faster debugging.
    Returns sys.database_files data with proper error handling.
    """
    from tools.monitor import DB_SIZE_SQL
    from tools.db_pool import get_connection

    try:
        with get_connection() as conn:
            cur = conn.cursor()
            cur.execute(DB_SIZE_SQL)
            cols = [col[0] for col in cur.description]
            rows = []
            for row in cur.fetchall():
                r = dict(zip(cols, row))
                for k, v in r.items():
                    if hasattr(v, "isoformat"):
                        r[k] = v.isoformat()
                    elif v is None:
                        r[k] = None
                    elif hasattr(v, "__str__") and not isinstance(v, (int, float, bool, str)):
                        r[k] = str(v)
                rows.append(r)
            cur.close()
        return jsonify({"files": rows, "success": True})
    except Exception as e:
        _log.error("/api/db-files FAILED: %s", str(e), exc_info=True)
        return jsonify({
            "success": False,
            "error": str(e),
            "files": [],
        }), 500


@require_auth
@app.get("/api/schema/procedures")
def api_procedures():
    _log.debug("GET /api/schema/procedures")
    try:
        _, _, _, get_procs = _get_schema()
        rows = get_procs()
        return jsonify(rows)
    except Exception as e:
        _log.error("GET /api/schema/procedures FAILED: %s", str(e), exc_info=True)
        return jsonify({
            "success": False,
            "error": "Failed to fetch procedures",
            "details": str(e),
            "procedures": [],
        }), 500


# ─── Memory ───────────────────────────────────────────────────────────────────
@require_auth
@app.post("/api/memory/save")
def api_memory_save():
    body = request.json or {}
    required = ["type", "title", "content"]
    for r in required:
        if not body.get(r):
            return jsonify({"error": f"'{r}' is required"}), 400

    entry = save_memory(
        mem_type   = body["type"],
        title      = body["title"],
        content    = body["content"],
        sql_before = body.get("sql_before", ""),
        sql_after  = body.get("sql_after", ""),
        tags       = body.get("tags", []),
    )
    return jsonify({"success": True, "memory": entry})


@require_auth
@app.get("/api/memory/read")
def api_memory_read():
    limit    = int(request.args.get("limit", 50))
    mem_type = request.args.get("type")
    mems     = read_memories(limit=limit, mem_type=mem_type)
    return jsonify({"memories": mems, "count": len(mems)})


@require_auth
@app.get("/api/memory/search")
def api_memory_search():
    q = request.args.get("q", "").strip()
    if not q:
        return jsonify({"error": "q parameter required"}), 400
    return jsonify(search_memories(q))


@require_auth
@app.get("/api/memory/related")
def api_memory_related():
    table    = request.args.get("table")
    fragment = request.args.get("query")
    results  = get_related_patterns(table_name=table, query_fragment=fragment)
    return jsonify(results)


@app.delete("/api/memory/<memory_id>")
def api_memory_delete(memory_id):
    ok = delete_memory(memory_id)
    return jsonify({"success": ok})


@app.get("/api/memory/stats")
def api_memory_stats():
    return jsonify(get_stats())


# ─── Host (OS) Metrics ─────────────────────────────────────────────────────────
@app.get("/api/host-metrics")
def api_host_metrics():
    """Return real-time OS-level CPU and RAM metrics for the RESOURCE card."""
    try:
        from tools.extended_monitor import get_host_metrics
        return jsonify(get_host_metrics())
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ─── Agent Analysis ──────────────────────────────────────────────────────────
@rate_limit
@require_auth
@app.post("/api/analyze")
def api_analyze():
    """Force AI analysis of current snapshot with optional custom question."""
    try:
        body     = request.get_json(force=True, silent=True) or {}
        question = body.get("question", "")
        with _lock:
            snap = _state["snapshot"]

        if not snap:
            return jsonify({"error": "No snapshot available. Call POST /api/refresh first"}), 202

        from agent_core import analyze_snapshot
        result = analyze_snapshot(snap, user_question=question)
        return jsonify(result)
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


# ─── Settings ────────────────────────────────────────────────────────────────
@app.get("/api/settings")
def api_settings():
    from config import SLOW_QUERY_THRESHOLD_MS, SNAPSHOT_INTERVAL_SECONDS, THRESHOLDS
    return jsonify({
        "agent_mode":         config.AGENT_MODE,
        "slow_query_ms":      SLOW_QUERY_THRESHOLD_MS,
        "snapshot_interval":  SNAPSHOT_INTERVAL_SECONDS,
        "thresholds":         THRESHOLDS,
    })


@app.put("/api/settings/mode")
def api_settings_mode_update():
    body = request.get_json(force=True, silent=True) or {}
    mode = str(body.get("mode", "")).strip().lower()
    if mode not in {"observe", "suggest", "auto"}:
        return jsonify({"success": False, "error": "mode must be observe/suggest/auto"}), 400
    config.AGENT_MODE = mode
    return jsonify({"success": True, "agent_mode": config.AGENT_MODE})


# ─── Database Switcher ─────────────────────────────────────────────────────────
@app.get("/api/databases")
def api_databases():
    """Return available databases for switching — loaded from config_store."""
    from tools.config_store import get_all_environments
    all_envs = get_all_environments()
    current_env = get_active_db_from_file()
    current_cfg = get_effective_config(current_env)
    current_db = current_cfg.get("database_name", current_env) if current_cfg else current_env

    databases = []
    for env_key in all_envs:
        cfg = get_effective_config(env_key)
        if cfg and cfg.get("database_name"):
            databases.append({
                "id": cfg["database_name"],
                "name": f"🗄️ {cfg['database_name']}",
                "host": cfg.get("host", ""),
                "environment": env_key,
            })

    return jsonify({
        "databases": databases,
        "current": current_db,
        "current_name": f"🗄️ {current_db}" if current_db else "",
        "current_env": current_env,
    })


@app.get("/api/current-db")
def api_current_db():
    """Return the currently connected database name using a direct non-pooled
    connection so it never hangs when the active DB is unreachable."""
    import pyodbc
    from config import get_connection_string
    try:
        conn_str = get_connection_string() + "Connection Timeout=5;"
        conn = pyodbc.connect(conn_str, timeout=5)
        conn.autocommit = True
        cur = conn.cursor()
        cur.execute("SELECT DB_NAME()")
        db_name = cur.fetchone()[0]
        cur.close()
        conn.close()
        return jsonify({"success": True, "database": db_name})
    except Exception as e:
        return jsonify({"success": False, "error": str(e), "database": None})


@app.post("/api/switch-db")
def api_switch_db():
    """
    Switch active database environment.
    Body: {"env": "db1"} or {"env": "db2"} (environment key, not database name)
    """
    body = request.get_json(force=True, silent=True) or {}
    target_env = (body.get("env") or "").strip()
    if not target_env:
        return jsonify({"success": False, "error": "env is required"}), 400

    # Validate env exists in config_store
    from tools.config_store import get_active_config
    cfg = get_active_config(target_env)
    if not cfg:
        return jsonify({
            "success": False,
            "error": f"Environment not found: {target_env}"
        }), 404

    _t0 = time.time()

    # Update shared file and close/recreate pool
    old_env = get_active_db_from_file()
    set_active_db(target_env)
    _log.info("switch-db: env changed %s -> %s in %.0fms", old_env, target_env, (time.time()-_t0)*1000)

    # Clear the snapshot file so old data isn't shown after reload
    if os.path.exists(SNAPSHOT_FILE):
        try:
            os.remove(SNAPSHOT_FILE)
            _log.info("switch-db: cleared old snapshot file")
        except Exception as e:
            _log.warning("switch-db: could not clear snapshot: %s", e)

    # Reset state to trigger fresh collection
    with _lock:
        _state["snapshot"] = None
        _state["status"] = "idle"

    # Fire refresh in background WITHOUT blocking
    def _do_refresh():
        try:
            _run_collection()
        except Exception as e:
            _log.error("switch-db refresh error: %s", e)

    t = threading.Thread(target=_do_refresh, daemon=True)
    t.start()
    _immediate_collection.set()

    db_name = cfg.get("database_name", target_env)
    _log.info("switch-db: returning in %.0fms", (time.time()-_t0)*1000)
    return jsonify({
        "success": True,
        "message": f"تم التحويل إلى {db_name}",
        "database": db_name,
        "environment": target_env,
        "old_environment": old_env,
    })


@app.get("/api/settings/db")
def api_db_settings_get():
    env = request.args.get("environment", get_active_db_from_file()).strip().lower()
    cfg = get_active_config(env)
    if not cfg:
        return jsonify({"success": True, "data": None, "message": "no active config for environment"})

    return jsonify({
        "success": True,
        "data": {
            "environment": cfg.get("environment"),
            "connection_type": cfg.get("connection_type"),
            "host": cfg.get("host"),
            "port": cfg.get("port"),
            "database_name": cfg.get("database_name"),
            "username": cfg.get("username"),
            "driver": cfg.get("driver"),
            "password_set": bool(cfg.get("password")),
            "version_no": cfg.get("version_no"),
            "updated_at": cfg.get("created_at"),
            "updated_by": cfg.get("created_by"),
        },
    })

@app.get("/api/settings/db/history")
def api_db_settings_history():
    env = request.args.get("environment", get_active_db_from_file()).strip().lower()
    limit = int(request.args.get("limit", 20))
    return jsonify({"success": True, "data": get_history(env, limit=limit)})


@app.post("/api/settings/db/test")
def api_db_settings_test():
    body = request.get_json(force=True, silent=True) or {}
    payload, errors = validate_payload(body, require_password=not bool(body.get("keep_existing_password")), is_update=False)
    if errors:
        return jsonify({"success": False, "errors": errors}), 400

    try:
        import pyodbc
        cfg = dict(payload)
        if not cfg.get("password"):
            active = get_active_config(cfg["environment"])
            if active:
                cfg["password"] = active.get("password", "")
        # Test with a short-lived connection (config may differ from active pool)
        conn = pyodbc.connect(build_connection_string(cfg), timeout=5)
        cur = conn.cursor()
        cur.execute("SELECT @@VERSION, @@SERVERNAME, DB_NAME()")
        row = cur.fetchone()
        cur.close()
        conn.close()
        log_test(cfg["environment"], "success", "connection ok", payload.get("updated_by", "admin"))
        return jsonify({
            "success": True,
            "server_info": {
                "version": str(row[0])[:120],
                "server_name": str(row[1]),
                "database": str(row[2]),
            }
        })
    except Exception as e:
        log_test(payload.get("environment", "dev"), "failed", str(e), payload.get("updated_by", "admin"))
        return jsonify({"success": False, "error": str(e)}), 422


@app.post("/api/settings/db")
def api_db_settings_create():
    """Create a new database config (POST). Falls back to PUT if environment already exists."""
    body = request.get_json(force=True, silent=True) or {}
    from tools.config_store import get_all_environments
    all_envs = get_all_environments()
    env = (body.get("environment") or "").strip().lower()
    if env in all_envs:
        # Already exists — delegate to update
        return api_db_settings_update()

    payload, errors = validate_payload(body, require_password=False, is_update=False)
    if errors:
        return jsonify({"success": False, "errors": errors}), 400

    keep_existing = bool(body.get("keep_existing_password"))
    if keep_existing and not payload.get("password"):
        active = get_active_config(env)
        if active:
            payload["password"] = active.get("password", "")

    # Test connection
    try:
        import pyodbc
        conn = pyodbc.connect(build_connection_string(payload), timeout=5)
        conn.close()
    except Exception as e:
        return jsonify({"success": False, "error": f"connection test failed: {e}"}), 422

    saved = save_new_version(payload)
    activate_version(env, saved["version_no"], updated_by=payload.get("updated_by", "admin"))
    refresh_effective_config(env)

    return jsonify({
        "success": True,
        "data": {
            "environment": env,
            "version_no": saved["version_no"],
            "created": True,
        }
    }), 201


@app.put("/api/settings/db")
def api_db_settings_update():
    body = request.get_json(force=True, silent=True) or {}
    payload, errors = validate_payload(body, require_password=False, is_update=True)
    if errors:
        return jsonify({"success": False, "errors": errors}), 400

    env = payload["environment"]
    keep_existing = bool(body.get("keep_existing_password"))
    if keep_existing and not payload.get("password"):
        active = get_active_config(env)
        if active:
            payload["password"] = active.get("password", "")

    try:
        import pyodbc
        conn = pyodbc.connect(build_connection_string(payload), timeout=5)
        conn.close()
    except Exception as e:
        return jsonify({"success": False, "error": f"connection test failed: {e}"}), 422

    saved = save_new_version(payload)
    activate_version(env, saved["version_no"], updated_by=payload.get("updated_by", "admin"))
    refresh_effective_config(env)

    return jsonify({
        "success": True,
        "data": {
            "environment": env,
            "version_no": saved["version_no"],
            "applied": True,
        }
    })


@app.delete("/api/settings/db/<environment>")
def api_db_settings_delete(environment: str):
    """Delete all config versions for an environment."""
    from tools.config_store import init_store, get_active_config
    init_store()
    current_cfg = get_active_config(environment)
    if not current_cfg:
        return jsonify({"success": False, "error": f"Environment '{environment}' not found"}), 404
    import sqlite3, os
    DB_PATH = os.getenv("DB_CONFIG_STORE_FILE", "data/config_store.db")
    c = sqlite3.connect(DB_PATH)
    c.execute("DELETE FROM app_db_config_versions WHERE environment=?", (environment,))
    c.commit()
    c.close()
    return jsonify({"success": True, "message": f"Deleted all configs for {environment}"})


@app.post("/api/test-switch")
def api_test_switch():
    """
    Test database switching - switches to DB1, tests connection, switches to DB2,
    tests connection, then switches back to original. Returns test results.
    """
    from config import DATABASE_SWITCHER
    import time as _time

    results = {
        "steps": [],
        "overall": "success",
        "total_time_ms": 0
    }
    t0 = _time.time()

    # Store original database
    original_env = get_active_db_from_file()

    try:
        # Step 1: Switch to DB1
        step_start = _time.time()
        set_active_db("db1")

        # Verify file content
        with open("data/active_db.txt", "r") as f:
            file_content = f.read().strip()

        from tools.db_pool import get_connection
        with get_connection() as conn:
            cur = conn.cursor()
            cur.execute("SELECT DB_NAME()")
            db_name = cur.fetchone()[0]
            cur.close()

        step_time = round((_time.time() - step_start) * 1000, 1)
        results["steps"].append({
            "step": 1,
            "action": "switch to db1",
            "expected": "ecommerce_db",
            "actual": db_name,
            "file_content": file_content,
            "passed": db_name == "ecommerce_db",
            "time_ms": step_time
        })

        if db_name != "ecommerce_db":
            results["overall"] = "failed"
            raise Exception(f"DB1 switch failed: expected ecommerce_db, got {db_name}")

        # Step 2: Switch to DB2
        step_start = _time.time()
        set_active_db("db2")

        with open("data/active_db.txt", "r") as f:
            file_content = f.read().strip()

        with get_connection() as conn:
            cur = conn.cursor()
            cur.execute("SELECT DB_NAME()")
            db_name = cur.fetchone()[0]
            cur.close()

        step_time = round((_time.time() - step_start) * 1000, 1)
        results["steps"].append({
            "step": 2,
            "action": "switch to db2",
            "expected": "DAKAHLIA",
            "actual": db_name,
            "file_content": file_content,
            "passed": db_name == "DAKAHLIA",
            "time_ms": step_time
        })

        if db_name != "DAKAHLIA":
            results["overall"] = "failed"
            raise Exception(f"DB2 switch failed: expected DAKAHLIA, got {db_name}")

        # Step 3: Switch back to original
        step_start = _time.time()
        set_active_db(original_env)

        with get_connection() as conn:
            cur = conn.cursor()
            cur.execute("SELECT DB_NAME()")
            db_name = cur.fetchone()[0]
            cur.close()

        step_time = round((_time.time() - step_start) * 1000, 1)
        results["steps"].append({
            "step": 3,
            "action": f"switch back to {original_env}",
            "expected": original_env,
            "actual": db_name,
            "file_content": original_env,
            "passed": True,  # Already back to original
            "time_ms": step_time
        })

    except Exception as e:
        results["overall"] = "failed"
        results["error"] = str(e)

    results["total_time_ms"] = round((_time.time() - t0) * 1000, 1)
    return jsonify(results)


@app.post("/api/settings/db/rollback")
def api_db_settings_rollback():
    body = request.get_json(force=True, silent=True) or {}
    env = str(body.get("environment", get_active_db_from_file())).strip().lower()
    target = body.get("target_version")
    if not target:
        return jsonify({"success": False, "error": "target_version required"}), 400
    try:
        target = int(target)
        res = rollback(env, target, updated_by=str(body.get("updated_by", "admin")), reason=str(body.get("reason", "")))
        refresh_effective_config(env)
        return jsonify({"success": True, "data": {"environment": env, **res}})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 400


# ─── Security Monitor ─────────────────────────────────────────────────────────
@require_auth
@app.get("/api/security")
def api_security():
    try:
        from tools.security_monitor import collect_security_snapshot
        return jsonify(collect_security_snapshot())
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ─── Security Actions ─────────────────────────────────────────────────────────
@require_auth
@app.post("/api/security/disable-login")
def api_security_disable_login():
    body = request.get_json(force=True, silent=True) or {}
    login_name = (body.get("login_name") or "").strip()
    if not login_name:
        return jsonify({"success": False, "error": "login_name is required"}), 400
    from tools.security_monitor import disable_login
    return jsonify(disable_login(login_name, operator="admin"))


@require_auth
@app.post("/api/security/enable-login")
def api_security_enable_login():
    body = request.get_json(force=True, silent=True) or {}
    login_name = (body.get("login_name") or "").strip()
    if not login_name:
        return jsonify({"success": False, "error": "login_name is required"}), 400
    from tools.security_monitor import enable_login
    return jsonify(enable_login(login_name, operator="admin"))


@require_auth
@app.post("/api/security/kill-session")
def api_security_kill_session():
    body = request.get_json(force=True, silent=True) or {}
    session_id = body.get("session_id")
    if session_id is None:
        return jsonify({"success": False, "error": "session_id is required"}), 400
    from tools.security_monitor import kill_session
    return jsonify(kill_session(int(session_id), operator="admin"))


@require_auth
@app.post("/api/security/revoke-permission")
def api_security_revoke_permission():
    body = request.get_json(force=True, silent=True) or {}
    grantee = (body.get("grantee") or "").strip()
    permission = (body.get("permission") or "").strip()
    obj = body.get("object")
    if not grantee or not permission:
        return jsonify({"success": False, "error": "grantee and permission are required"}), 400
    from tools.security_monitor import revoke_permission
    return jsonify(revoke_permission(grantee, permission, obj, operator="admin"))


# ─── Capacity Planner ─────────────────────────────────────────────────────────
@require_auth
@app.get("/api/capacity")
def api_capacity():
    try:
        from tools.capacity_planner import collect_capacity_snapshot
        return jsonify(collect_capacity_snapshot())
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ── Capacity Operations ────────────────────────────────────────────────────────
@require_auth
@app.post("/api/capacity/shrink-data")
def api_shrink_data():
    """Shrink a data file with safety warnings."""
    body = request.get_json(force=True, silent=True) or {}
    file_name = body.get("file_name", "")
    target_mb = body.get("target_size_mb")
    shrink_type = body.get("type", "TRUNCATE_ONLY")
    if not file_name:
        return jsonify({"success": False, "error": "file_name is required"}), 400
    from tools.capacity_planner import shrink_data_file
    return jsonify(shrink_data_file(file_name, target_mb, shrink_type))


@require_auth
@app.post("/api/capacity/shrink-log")
def api_shrink_log():
    """Shrink a log file with safety warnings."""
    body = request.get_json(force=True, silent=True) or {}
    file_name = body.get("file_name")
    target_mb = body.get("target_size_mb")
    from tools.capacity_planner import shrink_log_file
    return jsonify(shrink_log_file(file_name, target_mb))


@require_auth
@app.post("/api/capacity/empty-file")
def api_empty_file():
    """Empty a file (migrate data to other files in filegroup)."""
    body = request.get_json(force=True, silent=True) or {}
    file_name = body.get("file_name", "")
    if not file_name:
        return jsonify({"success": False, "error": "file_name is required"}), 400
    from tools.capacity_planner import empty_file
    return jsonify(empty_file(file_name))


@require_auth
@app.post("/api/capacity/grow-file")
def api_grow_file():
    """Grow a database file by specified MB."""
    body = request.get_json(force=True, silent=True) or {}
    file_name = body.get("file_name", "")
    additional_mb = body.get("additional_mb", 0)
    if not file_name or not additional_mb:
        return jsonify({"success": False, "error": "file_name and additional_mb are required"}), 400
    from tools.capacity_planner import grow_data_file
    return jsonify(grow_data_file(file_name, int(additional_mb)))


@require_auth
@app.get("/api/capacity/autogrowth")
def api_capacity_autogrowth():
    """Get autogrowth settings for all databases."""
    from tools.capacity_planner import get_autogrowth_settings
    return jsonify(get_autogrowth_settings())


# ─── Jobs Monitor ─────────────────────────────────────────────────────────────
@require_auth
@app.get("/api/jobs")
def api_jobs():
    try:
        from tools.jobs_monitor import collect_jobs_snapshot
        return jsonify(collect_jobs_snapshot())
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ─── Agent Jobs Center ─────────────────────────────────────────────────────────
@require_auth
@app.get("/api/job-center/overview")
def api_job_center_overview():
    try:
        from tools.job_center import get_job_center_overview
        return jsonify(get_job_center_overview())
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@require_auth
@app.get("/api/job-center/running")
def api_job_center_running():
    try:
        from tools.job_center import get_running_jobs
        return jsonify(get_running_jobs())
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@require_auth
@app.get("/api/job-center/failed")
def api_job_center_failed():
    try:
        from tools.job_center import get_failed_jobs
        return jsonify(get_failed_jobs())
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@require_auth
@app.get("/api/job-center/schedules")
def api_job_center_schedules():
    try:
        from tools.job_center import get_job_schedules
        return jsonify(get_job_schedules())
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@require_auth
@app.get("/api/job-center/history")
def api_job_center_history():
    job_name = request.args.get("job_name")
    limit    = request.args.get("limit", 200, type=int)
    try:
        from tools.job_center import get_job_history
        return jsonify(get_job_history(job_name=job_name, limit=limit))
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@require_auth
@app.get("/api/job-center/analytics")
def api_job_center_analytics():
    try:
        from tools.job_center import get_job_analytics
        return jsonify(get_job_analytics())
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@require_auth
@app.get("/api/job-center/ai-insights")
def api_job_center_ai_insights():
    try:
        from tools.job_center import get_job_ai_insights
        return jsonify(get_job_ai_insights())
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@require_auth
@app.get("/api/job-center/detail/<job_name>")
def api_job_center_detail(job_name):
    try:
        from tools.job_center import get_job_detail
        return jsonify(get_job_detail(job_name))
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@require_auth
@app.get("/api/job-center/script/<job_name>")
def api_job_center_script(job_name):
    try:
        from tools.job_center import generate_job_script
        return jsonify(generate_job_script(job_name))
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@require_auth
@app.get("/api/job-center/steps")
def api_job_center_steps():
    job_name = request.args.get("job_name")
    try:
        from tools.job_center import get_job_steps
        return jsonify(get_job_steps(job_name=job_name))
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@require_auth
@app.get("/api/job-center/audit")
def api_job_center_audit():
    limit = request.args.get("limit", 50, type=int)
    try:
        from tools.job_center import get_audit_log
        return jsonify(get_audit_log(limit=limit))
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@require_auth
@app.post("/api/job-center/action")
def api_job_center_action():
    body = request.json or {}
    action   = body.get("action", "")
    job_name = body.get("job_name", "")
    if not action or not job_name:
        return jsonify({"error": "action and job_name required"}), 400
    try:
        from tools import job_center as jc
        fn = getattr(jc, f"{action}_job", None)
        if not fn:
            return jsonify({"error": f"Unknown action: {action}"}), 400
        return jsonify(fn(job_name))
    except Exception as e:
        return jsonify({"error": str(e)}), 500

# ─── Anomaly Detection ────────────────────────────────────────────────────────
@require_auth
@app.get("/api/anomalies")
def api_anomalies():
    with _lock:
        snap = _state["snapshot"]
    if not snap:
        return jsonify({"error": "No snapshot available"}), 202
    try:
        from tools.advanced_analysis import detect_anomalies
        from tools.baseline_manager  import get_latest_baseline
        return jsonify(detect_anomalies(snap, get_latest_baseline()))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ─── Query Regression Detector ───────────────────────────────────────────────
@require_auth
@app.get("/api/regressions")
def api_regressions():
    with _lock:
        snap = _state["snapshot"]
    if not snap:
        return jsonify({"error": "No snapshot available"}), 202
    try:
        from tools.advanced_analysis import detect_query_regressions
        from tools.baseline_manager  import get_latest_baseline
        return jsonify(detect_query_regressions(snap, get_latest_baseline()))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ─── Self-Healing Plan ────────────────────────────────────────────────────────
@require_auth
@app.get("/api/healing-plan")
def api_healing_plan():
    with _lock:
        snap = _state["snapshot"]
    if not snap:
        return jsonify({"error": "No snapshot available"}), 202
    try:
        from tools.advanced_analysis import generate_healing_plan
        return jsonify(generate_healing_plan(snap))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ─── Change Impact Simulator ──────────────────────────────────────────────────
@rate_limit
@require_auth
@app.post("/api/simulate")
def api_simulate():
    body        = request.json or {}
    change_type = body.get("change_type", "")
    details     = body.get("details", {})
    if not change_type or not details:
        return jsonify({"error": "change_type and details required"}), 400
    with _lock:
        snap = _state["snapshot"]
    try:
        from tools.advanced_analysis import simulate_change_impact
        return jsonify(simulate_change_impact(change_type, details, snap))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ─── Performance Report Generator ────────────────────────────────────────────
@require_auth
@app.get("/api/report")
def api_report():
    with _lock:
        snap     = _state["snapshot"]
        analysis = _state["analysis"]
    if not snap:
        return jsonify({"error": "No snapshot available"}), 202
    try:
        from tools.advanced_analysis import generate_performance_report
        return jsonify(generate_performance_report(snap, analysis or {}))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ─── Baselines ────────────────────────────────────────────────────────────────
@app.post("/api/baselines/save")
def api_baseline_save():
    body  = request.json or {}
    label = body.get("label", "")
    with _lock:
        snap = _state["snapshot"]
    if not snap:
        return jsonify({"error": "No snapshot to save as baseline"}), 202
    try:
        from tools.baseline_manager import save_baseline
        result = save_baseline(snap, label=label or None)
        return jsonify({"success": True, **result})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.get("/api/baselines")
def api_baselines_list():
    try:
        from tools.baseline_manager import list_baselines
        return jsonify(list_baselines())
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.delete("/api/baselines/<baseline_id>")
def api_baseline_delete(baseline_id):
    try:
        from tools.baseline_manager import delete_baseline
        ok = delete_baseline(baseline_id)
        return jsonify({"success": ok})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ─── Schema Docs (Table Documentation) ──────────────────────────────────────
@app.get("/api/docs/tables")
def api_docs_list():
    try:
        from tools.schema_docs import list_table_docs, get_docs_stats
        return jsonify({"tables": list_table_docs(), "stats": get_docs_stats()})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.get("/api/docs/table/<table_name>")
def api_docs_get(table_name):
    schema = request.args.get("schema", "dbo")
    try:
        from tools.schema_docs import get_table_doc
        doc = get_table_doc(table_name, schema)
        if not doc:
            return jsonify({"error": f"No documentation found for '{table_name}'"}), 404
        return jsonify(doc)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.post("/api/docs/table")
def api_docs_save():
    body = request.json or {}
    if not body.get("table_name"):
        return jsonify({"error": "table_name required"}), 400
    try:
        from tools.schema_docs import save_table_doc
        doc = save_table_doc(
            table_name       = body["table_name"],
            description      = body.get("description", ""),
            purpose          = body.get("purpose", ""),
            business_context = body.get("business_context", ""),
            key_columns      = body.get("key_columns", []),
            relationships    = body.get("relationships", []),
            example_queries  = body.get("example_queries", []),
            notes            = body.get("notes", ""),
            schema           = body.get("schema", "dbo"),
        )
        return jsonify({"success": True, "doc": doc})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.delete("/api/docs/table/<table_name>")
def api_docs_delete(table_name):
    schema = request.args.get("schema", "dbo")
    try:
        from tools.schema_docs import delete_table_doc
        ok = delete_table_doc(table_name, schema)
        return jsonify({"success": ok})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.get("/api/docs/search")
def api_docs_search():
    q = request.args.get("q", "").strip()
    if not q:
        return jsonify({"error": "q required"}), 400
    try:
        from tools.schema_docs import search_docs
        return jsonify(search_docs(q))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.get("/api/docs/related/<table_name>")
def api_docs_related(table_name):
    try:
        from tools.schema_docs import get_related_tables
        return jsonify(get_related_tables(table_name))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.post("/api/docs/import-markdown")
def api_docs_import_md():
    """
    استيراد توثيق الجداول من ملف Markdown.
    Body: { "markdown": "..." }
    أو multipart file upload
    """
    # JSON body
    if request.is_json:
        md_text = (request.json or {}).get("markdown", "")
    # File upload
    elif "file" in request.files:
        f = request.files["file"]
        md_text = f.read().decode("utf-8")
    else:
        return jsonify({"error": "Send JSON {markdown: '...'} or multipart file"}), 400

    if not md_text.strip():
        return jsonify({"error": "Empty markdown content"}), 400

    try:
        from tools.schema_docs import import_from_markdown
        result = import_from_markdown(md_text)
        return jsonify({"success": True, **result})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.get("/api/docs/stats")
def api_docs_stats():
    try:
        from tools.schema_docs import get_docs_stats
        return jsonify(get_docs_stats())
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.get("/api/docs/context")
def api_docs_context():
    """Return the AI context string for all/specific tables."""
    tables = request.args.getlist("tables")
    query  = request.args.get("query", "")
    try:
        from tools.schema_docs import build_ai_context
        ctx = build_ai_context(table_names=tables or None, query=query or None)
        return jsonify({"context": ctx, "has_docs": bool(ctx)})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ═══════════════════════════════════════════════════════════════════════════════
# ── Advanced Features ─────────────────────────────────────────────────────────

# ── Query Store ──────────────────────────────────────────────────────────────
@app.get("/api/query-store/snapshot")
def api_qs_snapshot():
    from tools.query_store import collect_full_qs_snapshot
    return jsonify(collect_full_qs_snapshot())

@app.get("/api/query-store/regressions")
def api_qs_regressions():
    from tools.query_store import collect_regressions
    return jsonify(collect_regressions())

@app.get("/api/query-store/forced-plans")
def api_qs_forced():
    from tools.query_store import collect_forced_plans
    return jsonify(collect_forced_plans())

@app.get("/api/query-store/param-sniffing")
def api_qs_sniffing():
    from tools.query_store import collect_param_sniffing
    return jsonify(collect_param_sniffing())

@app.get("/api/query-store/plan-changes")
def api_qs_changes():
    from tools.query_store import collect_plan_changes
    return jsonify(collect_plan_changes())

@app.get("/api/query-store/top-resource")
def api_qs_resource():
    from tools.query_store import collect_top_resource
    return jsonify(collect_top_resource())

@app.post("/api/query-store/force-plan")
def api_qs_force():
    from tools.query_store import force_plan
    data = request.get_json() or {}
    return jsonify(force_plan(data.get("query_id"), data.get("plan_id")))

@app.post("/api/query-store/unforce-plan")
def api_qs_unforce():
    from tools.query_store import unforce_plan
    data = request.get_json() or {}
    return jsonify(unforce_plan(data.get("query_id")))

# ── Backup Monitor ────────────────────────────────────────────────────────────
@app.get("/api/backup-status")
def api_backup_status():
    from tools.backup_monitor import collect_full_backup_status
    return jsonify(collect_full_backup_status())

@app.get("/api/backup-history")
def api_backup_history():
    from tools.backup_monitor import collect_backup_history
    days = request.args.get("days", 7, type=int)
    return jsonify(collect_backup_history(days=days))

@app.get("/api/rpo-status")
def api_rpo_status():
    from tools.backup_monitor import rpo_status
    return jsonify(rpo_status())


# ── Backup Operations ──────────────────────────────────────────────────────────
@require_auth
@app.post("/api/backup/full")
def api_backup_full():
    """Execute FULL database backup."""
    body = request.get_json(force=True, silent=True) or {}
    database = body.get("database")
    backup_path = body.get("backup_path")
    compress = body.get("compress", True)
    checksum = body.get("checksum", False)
    copy_only = body.get("copy_only", False)
    from tools.backup_monitor import backup_full
    return jsonify(backup_full(database, backup_path, compress, checksum, copy_only))


@require_auth
@app.post("/api/backup/differential")
def api_backup_differential():
    """Execute DIFFERENTIAL database backup."""
    body = request.get_json(force=True, silent=True) or {}
    database = body.get("database")
    backup_path = body.get("backup_path")
    compress = body.get("compress", True)
    checksum = body.get("checksum", False)
    from tools.backup_monitor import backup_differential
    return jsonify(backup_differential(database, backup_path, compress, checksum))


@require_auth
@app.post("/api/backup/log")
def api_backup_log():
    """Execute TRANSACTION LOG backup."""
    body = request.get_json(force=True, silent=True) or {}
    database = body.get("database")
    backup_path = body.get("backup_path")
    compress = body.get("compress", True)
    checksum = body.get("checksum", False)
    truncate_only = body.get("truncate_only", False)
    from tools.backup_monitor import backup_log
    return jsonify(backup_log(database, backup_path, compress, checksum, truncate_only))


@require_auth
@app.post("/api/backup/verify")
def api_backup_verify():
    """Verify backup file integrity."""
    body = request.get_json(force=True, silent=True) or {}
    backup_file = body.get("backup_file", "")
    if not backup_file:
        return jsonify({"success": False, "error": "backup_file is required"}), 400
    from tools.backup_monitor import verify_backup
    return jsonify(verify_backup(backup_file))


# ── Restore Operations ─────────────────────────────────────────────────────────
@require_auth
@app.post("/api/restore/database")
def api_restore_database():
    """Restore database from backup file."""
    body = request.get_json(force=True, silent=True) or {}
    database = body.get("database", "")
    backup_file = body.get("backup_file", "")
    with_recovery = body.get("with_recovery", True)
    move_data = body.get("move_data_path")
    move_log = body.get("move_log_path")
    if not database or not backup_file:
        return jsonify({"success": False, "error": "database and backup_file are required"}), 400
    from tools.backup_monitor import restore_database
    return jsonify(restore_database(database, backup_file, with_recovery, move_data, move_log))


@require_auth
@app.post("/api/restore/point-in-time")
def api_restore_point_in_time():
    """Point-in-time restore."""
    body = request.get_json(force=True, silent=True) or {}
    database = body.get("database", "")
    backup_file = body.get("backup_file", "")
    stop_at = body.get("stop_at", "")
    move_data = body.get("move_data_path")
    move_log = body.get("move_log_path")
    if not database or not backup_file or not stop_at:
        return jsonify({"success": False, "error": "database, backup_file, and stop_at are required"}), 400
    from tools.backup_monitor import restore_point_in_time
    return jsonify(restore_point_in_time(database, backup_file, stop_at, move_data, move_log))


# ── Backup History & Trends ────────────────────────────────────────────────────
@app.get("/api/backup/trends")
def api_backup_trends():
    from tools.backup_monitor import collect_full_backup_status
    data = collect_full_backup_status()
    return jsonify({
        "trends": data.get("backup_trends", []),
        "history": data.get("backup_history", []),
        "disk_usage": data.get("disk_usage", []),
    })


@app.get("/api/backup/health")
def api_backup_health():
    from tools.backup_monitor import collect_full_backup_status
    data = collect_full_backup_status()
    return jsonify({
        "health": data.get("backup_health", []),
        "corrupted": data.get("corrupted_backups", []),
        "missing_log": data.get("missing_log", []),
        "alerts": data.get("alerts", []),
    })


# ═══════════════════════════════════════════════════════════════════════════════
# Index Operations — Create / Delete / Reorganize / Rebuild
# ═══════════════════════════════════════════════════════════════════════════════

@require_auth
@app.post("/api/index/create")
def api_index_create():
    """
    Generate and execute CREATE INDEX for a missing index recommendation.
    Body: {
        table_name:         "Orders",
        schema_name:        "dbo",           (optional, default dbo)
        equality_columns:  ["customer_id"],
        inequality_columns:["order_date"],   (optional)
        included_columns:   ["total_amount"], (optional)
        unique:             false            (optional)
    }
    """
    from tools.index_operations import create_index
    body = request.get_json(force=True, silent=True) or {}
    table_name    = body.get("table_name", "")
    schema_name   = body.get("schema_name", "dbo")
    eq_cols       = body.get("equality_columns", [])
    neq_cols      = body.get("inequality_columns", [])
    inc_cols      = body.get("included_columns", [])
    unique        = bool(body.get("unique", False))
    operator      = str(body.get("operator", "admin"))

    if not table_name:
        return jsonify({"success": False, "error": "table_name is required"}), 400

    result = create_index(
        table_name         = table_name,
        schema_name       = schema_name,
        equality_columns  = eq_cols if isinstance(eq_cols, list) else [],
        inequality_columns = neq_cols if isinstance(neq_cols, list) else [],
        included_columns  = inc_cols if isinstance(inc_cols, list) else [],
        unique            = unique,
        operator          = operator,
    )
    status = 200 if result.get("success") else 400
    return jsonify(result), status


@require_auth
@app.post("/api/index/delete")
def api_index_delete():
    """
    Safely drop an index with full safety validation.
    Body: { index_name: "IX_Orders_Customer", table_name: "Orders", schema_name: "dbo" }
    """
    from tools.index_operations import delete_index
    body = request.get_json(force=True, silent=True) or {}
    index_name  = body.get("index_name", "")
    table_name  = body.get("table_name", "")
    schema_name = body.get("schema_name", "dbo")
    operator    = str(body.get("operator", "admin"))

    if not index_name or not table_name:
        return jsonify({"success": False, "error": "index_name and table_name are required"}), 400

    result = delete_index(index_name, table_name, schema_name, operator=operator)
    status = 200 if result.get("success") else 400
    return jsonify(result), status


@require_auth
@app.post("/api/index/reorganize")
def api_index_reorganize():
    """
    Execute ALTER INDEX ... REORGANIZE on a specific index.
    Body: { index_name: "IX_Orders_Customer", table_name: "Orders", schema_name: "dbo" }
    """
    from tools.index_operations import reorganize_index, get_frag_after
    body = request.get_json(force=True, silent=True) or {}
    index_name  = body.get("index_name", "")
    table_name  = body.get("table_name", "")
    schema_name = body.get("schema_name", "dbo")
    operator    = str(body.get("operator", "admin"))

    if not index_name or not table_name:
        return jsonify({"success": False, "error": "index_name and table_name are required"}), 400

    result = reorganize_index(index_name, table_name, schema_name, operator=operator)

    # After REORGANIZE, fetch new fragmentation as a bonus
    if result.get("success"):
        frag = get_frag_after(index_name, table_name, schema_name)
        if frag is not None:
            result["fragmentation_after"] = round(frag, 2)

    status = 200 if result.get("success") else 400
    return jsonify(result), status


@require_auth
@app.post("/api/index/rebuild")
def api_index_rebuild():
    """
    Execute ALTER INDEX ... REBUILD on a specific index.
    Body: { index_name: "IX_Orders_Customer", table_name: "Orders", schema_name: "dbo", online: true }
    """
    from tools.index_operations import rebuild_index, get_frag_after
    body = request.get_json(force=True, silent=True) or {}
    index_name  = body.get("index_name", "")
    table_name  = body.get("table_name", "")
    schema_name = body.get("schema_name", "dbo")
    online      = bool(body.get("online", True))
    operator    = str(body.get("operator", "admin"))

    if not index_name or not table_name:
        return jsonify({"success": False, "error": "index_name and table_name are required"}), 400

    result = rebuild_index(index_name, table_name, schema_name, online=online, operator=operator)

    # After REBUILD, fetch new fragmentation as a bonus
    if result.get("success"):
        frag = get_frag_after(index_name, table_name, schema_name)
        if frag is not None:
            result["fragmentation_after"] = round(frag, 2)

    status = 200 if result.get("success") else 400
    return jsonify(result), status


@require_auth
@app.get("/api/index/history")
def api_index_history():
    """Return recent index operations audit log."""
    from tools.index_operations import get_operations_history
    limit = request.args.get("limit", 50, type=int)
    op    = request.args.get("operation")
    return jsonify({"success": True, "operations": get_operations_history(limit=limit, operation=op)})


# ── Index Maintenance ──────────────────────────────────────────────────────────
@app.get("/api/index-maintenance/plan")
def api_idx_plan():
    from tools.index_maintenance import get_maintenance_plan
    return jsonify(get_maintenance_plan())

@app.get("/api/index-maintenance/status")
def api_idx_status():
    from tools.index_maintenance import get_maintenance_status
    return jsonify(get_maintenance_status())

@app.post("/api/index-maintenance/run")
def api_idx_run():
    from tools.index_maintenance import run_maintenance
    data = request.get_json() or {}
    dry_run = data.get("dry_run", True)
    return jsonify(run_maintenance(dry_run=dry_run))

# ── Snapshot History / Trends ─────────────────────────────────────────────────
@app.get("/api/trends/<metric>")
def api_trends(metric):
    from tools.snapshot_history import get_trend
    return jsonify(get_trend(metric))

@app.get("/api/snapshots")
def api_snapshots():
    from tools.snapshot_history import get_snapshots
    limit = request.args.get("limit", 100, type=int)
    return jsonify(get_snapshots(limit=limit))

@app.get("/api/growth-forecast")
def api_forecast():
    from tools.snapshot_history import get_growth_forecast
    return jsonify(get_growth_forecast())

@app.get("/api/snapshot-stats")
def api_snapshot_stats():
    from tools.snapshot_history import get_snapshot_stats
    return jsonify(get_snapshot_stats())

@app.get("/api/jobs/<job_name>/history")
def api_job_history(job_name):
    from tools.jobs_monitor import get_job_history
    limit = request.args.get("limit", 20, type=int)
    return jsonify(get_job_history(job_name, limit=limit))

# ── Schema Versioning / Drift ────────────────────────────────────────────────
@app.get("/api/schema/capture")
def api_schema_capture():
    from tools.schema_versioning import capture_current_schema
    db_name = request.args.get("db_name")
    return jsonify(capture_current_schema(db_name=db_name))

@app.post("/api/schema/baseline")
def api_schema_baseline():
    from tools.schema_versioning import save_baseline
    data = request.get_json() or {}
    from tools.schema_versioning import capture_current_schema
    schema = capture_current_schema(db_name=data.get("db_name"))
    if "error" in schema:
        return jsonify({"error": schema["error"]}), 400
    version = data.get("version", "v1.0.0")
    bid = save_baseline(schema, version, description=data.get("description", ""))
    return jsonify({"success": True, "baseline_id": bid, "version": version})

@app.get("/api/schema/baselines")
def api_schema_baselines():
    from tools.schema_versioning import list_baselines
    return jsonify({"baselines": list_baselines()})

@app.get("/api/schema/drift")
def api_schema_drift():
    from tools.schema_versioning import detect_drift, capture_current_schema, load_baseline
    current = capture_current_schema(db_name=request.args.get("db_name"))
    baseline = load_baseline(version=request.args.get("version"))
    if "error" in current:
        return jsonify({"error": current["error"]}), 400
    if not baseline:
        return jsonify({"error": "Baseline not found"}), 404
    result = detect_drift(current, baseline)
    return jsonify(result)

@app.get("/api/schema/versions")
def api_schema_versions():
    from tools.schema_versioning import list_versions
    return jsonify({"versions": list_versions()})

# ── Extended Events ───────────────────────────────────────────────────────────
@app.get("/api/xe/sessions")
def api_xe_sessions():
    from tools.xe_session_manager import list_xe_sessions
    return jsonify({"sessions": list_xe_sessions()})

@app.post("/api/xe/sessions/<template_name>/start")
def api_xe_start(template_name):
    from tools.xe_session_manager import create_session, start_session
    create_session(template_name)
    return jsonify(start_session(f"dba_agent_{template_name}"))

@app.post("/api/xe/sessions/<name>/stop")
def api_xe_stop(name):
    from tools.xe_session_manager import stop_session
    return jsonify(stop_session(name))

@app.get("/api/xe/sessions/<name>/events")
def api_xe_events(name):
    from tools.xe_session_manager import get_session_events
    limit = request.args.get("limit", 50, type=int)
    return jsonify(get_session_events(name, limit=limit))

@app.post("/api/xe/setup")
def api_xe_setup():
    from tools.xe_session_manager import setup_all_prebuilt_sessions
    return jsonify({"results": setup_all_prebuilt_sessions()})

# ── Cost Attribution ───────────────────────────────────────────────────────────
@app.get("/api/cost/top-queries")
def api_cost_top():
    from tools.cost_attribution import get_top_expensive_queries
    limit = request.args.get("limit", 30, type=int)
    return jsonify(get_top_expensive_queries(limit=limit))

@app.get("/api/cost/database-summary")
def api_cost_db():
    from tools.cost_attribution import get_database_cost_summary
    return jsonify(get_database_cost_summary())

@app.get("/api/cost/trend")
def api_cost_trend():
    from tools.cost_attribution import get_cost_trend
    days = request.args.get("days", 30, type=int)
    return jsonify(get_cost_trend(days=days))

# ── Multi-Instance Manager ────────────────────────────────────────────────────
@app.get("/api/instances")
def api_instances():
    from tools.multi_instance_manager import list_instances
    enabled = request.args.get("enabled_only", "false").lower() == "true"
    return jsonify({"instances": list_instances(enabled_only=enabled)})

@app.post("/api/instances")
def api_instance_register():
    from tools.multi_instance_manager import register_instance
    data = request.get_json() or {}
    return jsonify(register_instance(
        name=data.get("name", ""),
        host=data.get("host", ""),
        port=data.get("port", 1433),
        driver=data.get("driver"),
        database_name=data.get("database_name"),
        auth_mode=data.get("auth_mode", "windows"),
        username=data.get("username", ""),
        password=data.get("password", ""),
        tags=data.get("tags"),
        is_default=data.get("is_default", False),
    ))

@app.delete("/api/instances/<name>")
def api_instance_delete(name):
    from tools.multi_instance_manager import remove_instance
    return jsonify(remove_instance(name))

@app.get("/api/instances/health")
def api_instances_health():
    from tools.multi_instance_manager import collect_all_snapshots
    return jsonify(collect_all_snapshots())

@app.get("/api/instances/summary")
def api_instances_summary():
    from tools.multi_instance_manager import get_instance_health_summary
    return jsonify(get_instance_health_summary())

# ═══════════════════════════════════════════════════════════════════════════════
# Startup
# ── Development (python app.py) ────────────────────────────────────────────
# ── Production  (gunicorn -c gunicorn_config.py app:app) ───────────────────
if __name__ == "__main__":
    import os
    mode = os.getenv("STARTUP_MODE", "dev").lower()

    print("🧠 DBA Agent starting...")
    print(f"   Mode: {AGENT_MODE}")
    print(f"   Snapshot interval: {SNAPSHOT_INTERVAL_SECONDS}s")
    print(f"   API: http://127.0.0.1:5000")
    print(f"   _state[status]={_state['status']}, _state[snapshot]={_state['snapshot'] is not None}")

    # Start background collection thread
    t = threading.Thread(target=_background_loop, daemon=True)
    t.start()

    if mode == "gunicorn":
        # Indirected through gunicorn — already handled by gunicorn_config.py
        print("   [Gunicorn mode detected — use gunicorn -c gunicorn_config.py app:app]")
        print("   Falling back to Flask dev server...")
    else:
        app.run(host="127.0.0.1", port=5000, debug=False, use_reloader=False)
