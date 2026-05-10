"""
Extended Events Session Manager
=================================
Programmatic XE session CRUD with pre-built templates.
Requires: SQL Server 2012+ (XE is enterprise feature in 2008R2 and below).

Pre-built sessions:
  - long_running_queries   (capture queries > N seconds)
  - deadlock_graph        (capture deadlock XML)
  - blocked_process        (capture blocked processes)
  - query_compilation     (capture compile events + reasons)
  - lock_escalation        (capture lock escalation events)
"""

from datetime import datetime
from tools.db_pool import get_connection

# ── Pre-built XE Session Templates ──────────────────────────────────────────

XE_TEMPLATES = {
    "long_running_queries": {
        "description": "Tracks queries exceeding threshold duration",
        "max_duration_sec": 30,
        "sql": """
CREATE EVENT SESSION [dba_agent_long_running] ON SERVER
ADD EVENT sqlserver.rpc_completed (
    ACTION (sqlserver.client_hostname, sqlserver.database_name, sqlserver.username,
            sqlserver.sql_text, sqlserver.query_hash, sqlserver.plan_handle)
    WHERE [duration] > {threshold_us}
),
ADD EVENT sqlserver.sql_statement_completed (
    ACTION (sqlserver.client_hostname, sqlserver.database_name, sqlserver.username,
            sqlserver.sql_text, sqlserver.query_hash, sqlserver.plan_handle)
    WHERE [duration] > {threshold_us}
)
ADD TARGET package0.ring_buffer (
    SET max_buffer_size = 10
)
WITH (MAX_DISPATCH_LATENCY = 5 SECONDS, TRACK_CAUSALITY = ON)
""".strip(),
    },
    "deadlock_graph": {
        "description": "Captures deadlock XML events",
        "sql": """
CREATE EVENT SESSION [dba_agent_deadlock] ON SERVER
ADD EVENT sqlserver.xml_deadlock_report (
    ACTION (sqlserver.client_hostname, sqlserver.database_name, sqlserver.username)
),
ADD EVENT sqlserver.database_xml_deadlock_report (
    ACTION (sqlserver.client_hostname, sqlserver.database_name, sqlserver.username)
)
ADD TARGET package0.ring_buffer (
    SET max_buffer_size = 5
)
WITH (MAX_DISPATCH_LATENCY = 1 SECONDS)
""".strip(),
    },
    "blocked_process": {
        "description": "Captures blocked processes threshold exceeded",
        "sql": """
CREATE EVENT SESSION [dba_agent_blocked] ON SERVER
ADD EVENT sqlserver.blocked_process_report (
    ACTION (sqlserver.client_hostname, sqlserver.database_name, sqlserver.username,
            sqlserver.session_id)
    WHERE ([blocked_process_threshold] > 0)
)
ADD TARGET package0.ring_buffer (
    SET max_buffer_size = 5
)
WITH (MAX_DISPATCH_LATENCY = 1 SECONDS)
""".strip(),
    },
    "query_compilation": {
        "description": "Tracks query compilation, recompiles, and cache eviction",
        "sql": """
CREATE EVENT SESSION [dba_agent_compilation] ON SERVER
ADD EVENT sqlserver.sql_statement_starting (
    ACTION (sqlserver.database_name, sqlserver.username, sqlserver.sql_text,
            sqlserver.query_hash)
    WHERE [sqlserver.is_system] = 0
),
ADD EVENT sqlserver.sql_statement_completed (
    ACTION (sqlserver.database_name, sqlserver.username, sqlserver.sql_text,
            sqlserver.query_hash, sqlserver.plan_handle)
    WHERE [sqlserver.is_system] = 0
),
ADD EVENT sqlserver.sql_cache_remove_entry (
    ACTION (sqlserver.database_name, sqlserver.sql_text, sqlserver.query_hash)
)
ADD TARGET package0.ring_buffer (
    SET max_buffer_size = 5
)
WITH (MAX_DISPATCH_LATENCY = 5 SECONDS, TRACK_CAUSALITY = ON)
""".strip(),
    },
    "lock_escalation": {
        "description": "Captures lock escalation events",
        "sql": """
CREATE EVENT SESSION [dba_agent_lock_esc] ON SERVER
ADD EVENT sqlserver.lock_escalation (
    ACTION (sqlserver.client_hostname, sqlserver.database_name, sqlserver.username,
            sqlserver.session_id, sqlserver.transaction_id)
    WHERE [sqlserver.is_system] = 0
)
ADD TARGET package0.ring_buffer (
    SET max_buffer_size = 5
)
WITH (MAX_DISPATCH_LATENCY = 2 SECONDS)
""".strip(),
    },
}


def _q(sql: str, params: list = None) -> list:
    try:
        with get_connection() as conn:
            conn.autocommit = True
            cur = conn.cursor()
            cur.execute(sql, params or [])
            if cur.description:
                cols = [d[0] for d in cur.description]
                rows = []
                for r in cur.fetchall():
                    row = {}
                    for k, v in zip(cols, r):
                        row[k] = v.isoformat() if hasattr(v, "isoformat") else v
                    rows.append(row)
                cur.close()
                return rows
            cur.close()
            return []
    except Exception as e:
        return [{"error": str(e), "sql_state": "ERROR"}]


def _exec_no_tx(sql: str, params: list = None) -> None:
    """Execute DDL/DCL statements that can't run inside a user transaction."""
    with get_connection() as conn:
        conn.autocommit = True
        cur = conn.cursor()
        cur.execute(sql, params or [])
        cur.close()


# ── Session CRUD ──────────────────────────────────────────────────────────────

def list_xe_sessions() -> list:
    # Query from master DB — XE sessions are server-scoped
    return _q("""
        SELECT
            s.name                           AS session_name,
            s.event_session_id               AS session_id,
            s.startup_state                   AS is_enabled,
            s.max_memory,
            s.event_retention_mode_desc,
            CAST(s.max_dispatch_latency / 1000 AS int) AS max_dispatch_sec,
            s.track_causality,
            CASE WHEN lx.name IS NOT NULL THEN 1 ELSE 0 END AS is_running,
            (SELECT STRING_AGG(e.event_name, ', ')
             FROM sys.dm_xe_session_events e
             WHERE e.event_session_address = s.event_session_id) AS events,
            (SELECT STRING_AGG(t.target_name, ', ')
             FROM sys.dm_xe_session_targets t
             WHERE t.event_session_address = s.event_session_id) AS targets
        FROM sys.server_event_sessions s
        LEFT JOIN sys.dm_xe_sessions lx ON s.name = lx.name
        WHERE s.name LIKE 'dba_agent_%'
           OR s.name IN ('long_running_queries', 'deadlock_graph', 'blocked_process',
                         'query_compilation', 'lock_escalation')
        ORDER BY s.name;
    """)


def _canonical_name(template_name: str) -> str:
    """Map template key → SQL session name."""
    return {
        "long_running_queries": "dba_agent_long_running",
        "deadlock_graph":       "dba_agent_deadlock",
        "blocked_process":      "dba_agent_blocked",
        "query_compilation":    "dba_agent_compilation",
        "lock_escalation":      "dba_agent_lock_esc",
    }.get(template_name, f"dba_agent_{template_name}")


def create_session(template_name: str, custom_threshold_sec: int = None) -> dict:
    if template_name not in XE_TEMPLATES:
        return {"success": False, "error": f"Unknown template: {template_name}"}

    template = XE_TEMPLATES[template_name]
    sql = template["sql"]

    session_name = _canonical_name(template_name)
    threshold_us = (custom_threshold_sec or template.get("max_duration_sec", 30)) * 1_000_000

    sql = sql.replace("{threshold_us}", str(threshold_us))
    sql = sql.replace("$(LOG_PATH)", "C:\\Program Files\\Microsoft SQL Server\\MSSQL\\Log\\XE\\")

    try:
        _exec_no_tx(f"""
            IF EXISTS (SELECT * FROM sys.server_event_sessions WHERE name = ?)
                DROP EVENT SESSION ?;
        """, (session_name, session_name))
        _exec_no_tx(sql)
        _exec_no_tx(f"ALTER EVENT SESSION [{session_name}] ON SERVER STATE = START;")
        return {"success": True, "session_name": session_name, "template": template_name}
    except Exception as e:
        return {"success": False, "error": str(e)}


def start_session(session_name: str) -> dict:
    try:
        _exec_no_tx(f"ALTER EVENT SESSION {session_name} ON SERVER STATE = START;")
        return {"success": True, "session_name": session_name, "state": "started"}
    except Exception as e:
        return {"success": False, "error": str(e)}


def stop_session(session_name: str) -> dict:
    try:
        _exec_no_tx(f"ALTER EVENT SESSION {session_name} ON SERVER STATE = STOP;")
        return {"success": True, "session_name": session_name, "state": "stopped"}
    except Exception as e:
        return {"success": False, "error": str(e)}


def drop_session(session_name: str) -> dict:
    try:
        _exec_no_tx(f"DROP EVENT SESSION {session_name} ON SERVER;")
        return {"success": True, "session_name": session_name}
    except Exception as e:
        return {"success": False, "error": str(e)}


def get_session_events(session_name: str, limit: int = 50) -> dict:
    """Read recent events from a session's target files."""
    return _q(f"""
        SELECT TOP {limit}
            event_data.value('(/event/@timestamp)[1]', 'datetime2') AS event_time,
            event_data.value('(/event/data[@name=''duration'']/value)[1]', 'bigint') AS duration_us,
            event_data.value('(/event/data[@name=''cpu_time'']/value)[1]', 'bigint') AS cpu_us,
            event_data.value('(/event/data[@name=''logical_reads'']/value)[1]', 'bigint') AS logical_reads,
            event_data.value('(/event/action[@name=''sql_text''])[1]', 'nvarchar(max)') AS sql_text,
            event_data.value('(/event/action[@name=''client_hostname''])[1]', 'nvarchar(128)') AS client_hostname,
            event_data.value('(/event/action[@name=''database_name''])[1]', 'nvarchar(128)') AS db_name,
            event_data.value('(/event/action[@name=''session_id''])[1]', 'int') AS session_id,
            event_data.value('(/event/action[@name=''blocking_session_id''])[1]', 'int') AS blocking_session_id
        FROM (SELECT target_data = CAST(target_data AS XML)
              FROM sys.dm_xe_session_target_targets t
              JOIN sys.dm_xe_sessions s ON t.event_session_address = s.address
              WHERE s.name = ?) events
        CROSS APPLY events.target_data.nodes('/event') AS event_data(event_data)
        ORDER BY event_time DESC;
    """, (session_name,))


def setup_all_prebuilt_sessions() -> list:
    """Create and start all pre-built XE sessions."""
    results = []
    for tmpl in XE_TEMPLATES:
        r = create_session(tmpl)
        results.append({"template": tmpl, **r})
    return results


def session_status_summary() -> dict:
    sessions = list_xe_sessions()
    return {
        "total_dba_agent_sessions": len(sessions),
        "running":    sum(1 for s in sessions if s.get("is_running") or s.get("is_running") == 1),
        "stopped":    sum(1 for s in sessions if not s.get("is_running") or s.get("is_running") == 0),
        "sessions":   sessions,
        "templates":  list(XE_TEMPLATES.keys()),
    }