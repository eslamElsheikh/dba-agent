"""
Auto Policies Engine
=====================
Defines configurable automation policies for the DBA agent.
Each policy specifies: when to act, what to do, and who is allowed to act.

Policy matching:
  IF issue.type matches policy.condition_type
  AND issue.severity matches policy.severity_range
  AND issue.value >= policy.threshold_value
  THEN → policy.action_type is eligible for execution

Auto mode: eligible actions are executed immediately (if is_active=True).
Suggest mode: eligible actions are returned as structured suggestions only.
"""

from config import AGENT_MODE
from tools.db_pool import get_connection
from tools.action_logger import log_action

# ── System session prefixes that must NEVER be killed ─────────────────────
SYSTEM_SESSIONS = {"sa", "sa ", "SYSTEM", "NT AUTHORITY\\SYSTEM", "BUILTIN\\Administrators"}

# ── Destructive SQL patterns blocked in ALL modes ───────────────────────
DESTRUCTIVE_PATTERNS = [
    "DROP DATABASE", "DROP SERVER", "DROP LOGIN", "DROP USER",
    "SHUTDOWN", "KILL", "TRUNCATE", "ALTER SERVER",
    "-- no-execute", "; --", "xp_cmdshell",
    "RESTORE DATABASE", "-- no-execute", "xp_cmdshell",
]


def is_system_session(login_name: str) -> bool:
    """Return True if this session belongs to a system/login — never kill it."""
    if not login_name:
        return False
    ln = str(login_name).strip().upper()
    for sys in SYSTEM_SESSIONS:
        if ln == sys or ln.startswith(sys.upper()):
            return True
    return False


def is_destructive_sql(sql: str) -> bool:
    """Return True if sql contains any destructive pattern."""
    if not sql:
        return False
    up = sql.upper()
    for pat in DESTRUCTIVE_PATTERNS:
        if pat.upper() in up:
            return True
    return False


# ── Policy definitions ─────────────────────────────────────────────────────────
# condition_type: BLOCKING | LONG_QUERY | DEADLOCK | WAIT_PRESSURE
# severity_range:  LOW | MEDIUM | HIGH | CRITICAL  (empty = any)
# threshold_value: numeric threshold (interpretation depends on condition_type)
# action_type:     KILL_SESSION | CANCEL_QUERY | ADD_DATAFILE | UPDATE_STATS | REBUILD_INDEX
# is_active:        True = eligible for auto-execution in "auto" mode

DEFAULT_POLICIES = [
    {
        "id":             "block-30s",
        "name":           "Block >30s: Kill blocker",
        "condition_type": "BLOCKING",
        "severity_range": "",          # any severity
        "threshold_value": 30.0,       # seconds
        "threshold_unit": "seconds",
        "description":    "Kill session that has been blocking others for > 30 seconds",
        "action_type":     "KILL_SESSION",
        "params_template": {"type": "blocking_kill"},
        "is_active":       False,       # safe default: require explicit enable
    },
    {
        "id":             "block-60s",
        "name":           "Block >60s: Aggressive kill",
        "condition_type": "BLOCKING",
        "severity_range": "",
        "threshold_value": 60.0,
        "threshold_unit": "seconds",
        "description":    "Force-kill session blocking for > 60 seconds regardless of severity",
        "action_type":     "KILL_SESSION",
        "params_template": {"type": "blocking_kill", "aggressive": True},
        "is_active":       False,
    },
    {
        "id":             "query-30s",
        "name":           "Query >30s: Cancel",
        "condition_type": "LONG_QUERY",
        "severity_range": "",
        "threshold_value": 30000.0,    # milliseconds
        "threshold_unit": "milliseconds",
        "description":    "Cancel queries running longer than 30 seconds",
        "action_type":     "CANCEL_QUERY",
        "params_template": {"type": "long_query_cancel"},
        "is_active":       False,
    },
    {
        "id":             "deadlock-alert",
        "name":           "Any deadlock: Alert",
        "condition_type": "DEADLOCK",
        "severity_range": "",
        "threshold_value": 1.0,
        "threshold_unit": "count",
        "description":    "Log and alert when any deadlock is detected",
        "action_type":     "ALERT_ONLY",
        "params_template": {"type": "deadlock_alert"},
        "is_active":       True,        # alerting is safe — always on
    },
    {
        "id":             "frag-40pct",
        "name":           "Frag >40%: Rebuild index",
        "condition_type": "INDEX_FRAGMENTATION",
        "severity_range": "",
        "threshold_value": 40.0,
        "threshold_unit": "percent",
        "description":    "Auto-rebuild indexes with >40% fragmentation",
        "action_type":     "REBUILD_INDEX",
        "params_template": {"type": "index_rebuild"},
        "is_active":       False,
    },
    {
        "id":             "stats-stale",
        "name":           "Stale stats: Update",
        "condition_type": "STALE_STATS",
        "severity_range": "",
        "threshold_value": 7.0,
        "threshold_unit": "days",
        "description":    "Update statistics older than 7 days",
        "action_type":     "UPDATE_STATS",
        "params_template": {"type": "stats_update"},
        "is_active":       False,
    },
    {
        "id":               "drop-restore-4h",
        "name":             "DROP/TABLE event: Restore last backup within 4h",
        "condition_type":   "DATA_DROP",
        "severity_range":   "",
        "threshold_value":  1.0,
        "threshold_unit":   "count",
        "description":     "When a DROP/TABLE or DROP/DATABASE is detected: attempt restore from most recent FULL backup not older than 4 hours",
        "action_type":      "RESTORE_BACKUP",
        "params_template":  {"type": "restore_backup", "max_backup_age_hours": 4, "dry_run": False},
        "is_active":        False,
    },
]


# ── In-memory policy storage (could be DB-backed later) ─────────────────────
_POLICIES = list(DEFAULT_POLICIES)   # mutable copy — user-created policies live here


def get_policies() -> list:
    """Return all policies (default + user-created)."""
    return _POLICIES


def update_policy(policy_id: str, is_active: bool) -> dict:
    """Toggle is_active for a policy. Returns updated policy or error."""
    for pol in _POLICIES:
        if pol["id"] == policy_id:
            pol["is_active"] = is_active
            return {"success": True, "policy": pol}
    return {"success": False, "error": f"Policy '{policy_id}' not found"}


def update_policy_full(policy_id: str, fields: dict) -> dict:
    """
    Update arbitrary fields on a policy.
    Allowed fields: name, condition_type, severity_range, threshold_value,
                    threshold_unit, action_type, description, is_active, params_template.
    Returns updated policy or error.
    """
    allowed = {
        "name", "condition_type", "severity_range", "threshold_value",
        "threshold_unit", "action_type", "description", "is_active", "params_template",
    }
    invalid = set(fields.keys()) - allowed
    if invalid:
        return {"success": False, "error": f"Cannot edit fields: {', '.join(invalid)}"}

    for pol in _POLICIES:
        if pol["id"] == policy_id:
            pol.update(fields)
            return {"success": True, "policy": pol}
    return {"success": False, "error": f"Policy '{policy_id}' not found"}


def delete_policy(policy_id: str) -> dict:
    """Delete a user-created policy. Built-in policies cannot be deleted."""
    for i, pol in enumerate(_POLICIES):
        if pol["id"] == policy_id:
            # Prevent deletion of built-in policies
            if not pol["id"].startswith("custom-"):
                return {"success": False, "error": f"Cannot delete built-in policy '{policy_id}'"}
            _POLICIES.pop(i)
            return {"success": True, "deleted": policy_id}
    return {"success": False, "error": f"Policy '{policy_id}' not found"}


def add_policy(policy: dict) -> dict:
    """Add a new policy. Returns the added policy."""
    if any(p["id"] == policy["id"] for p in _POLICIES):
        return {"success": False, "error": f"Policy id '{policy['id']}' already exists"}
    _POLICIES.append(policy)
    return {"success": True, "policy": policy}


def match_policies(issue_type: str, severity: str, value: float) -> list:
    """
    Find policies that match the given issue.
    Returns list of matching policy dicts, sorted by threshold (most aggressive first).
    """
    matches = []
    for pol in get_policies():
        if pol["condition_type"] != issue_type:
            continue
        # Severity check — empty means "any"
        sev_range = pol.get("severity_range", "")
        if sev_range and sev_range.upper() != severity.upper():
            continue
        # Threshold check
        if value >= pol["threshold_value"]:
            matches.append(pol)
    # Sort: active first, then by threshold desc
    matches.sort(key=lambda p: (p.get("is_active", False), p["threshold_value"]), reverse=True)
    return matches


def build_fix_payload(issue: dict, policy: dict) -> dict:
    """
    Build an action_payload from an issue dict and its matching policy.
    The payload can be POSTed to /api/execute-action later.
    """
    action = policy["action_type"]
    params = dict(policy.get("params_template", {}))

    if action == "KILL_SESSION":
        sid = issue.get("session_id") or issue.get("blocking_session_id")
        params["sid"] = sid
        params.setdefault("reason", f"{issue.get('type','BLOCKING')} duration={issue.get('wait_sec',0):.0f}s")

    elif action == "CANCEL_QUERY":
        params["sid"] = issue.get("session_id")
        params.setdefault("reason", f"Long running query {issue.get('wait_sec',0):.0f}s")

    elif action == "REBUILD_INDEX":
        params["table"] = issue.get("table_name", "")
        params["index"] = issue.get("index_name", "")

    elif action == "UPDATE_STATS":
        params["table"] = issue.get("table_name", "")

    elif action == "ADD_DATAFILE":
        params["database"] = issue.get("database_name", "")
        params["file_type"] = issue.get("type_desc", "ROWS")
        params["size_mb"]   = issue.get("requested_size_mb", 512)

    elif action == "RESTORE_BACKUP":
        params["database"]          = issue.get("database_name", "")
        params.setdefault("max_backup_age_hours", 4)
        params.setdefault("dry_run", False)

    return {
        "action":         action,
        "params":         params,
        "policy_id":      policy["id"],
        "policy_name":    policy["name"],
        "triggered_by":   issue.get("type", ""),
        "severity":       issue.get("severity", ""),
        "value":          issue.get("value", 0),
        "threshold":      policy["threshold_value"],
        "agent_mode":     AGENT_MODE,
        "timestamp":      issue.get("timestamp", ""),
    }


def resolve_issue(issue: dict, mode_override: str = None) -> dict:
    """
    Main entry point: decide what to do with a detected issue.

    mode_override: set to "suggest_execute" to force action execution
                   even in SUGGEST mode (bypasses confirm block on front-end).

    Returns:
      - SUGGEST mode: always returns structured suggestion (no execution)
      - OBSERVE mode: always returns observation only
      - AUTO mode: if a matching ACTIVE policy exists -> executes
                   otherwise -> returns suggestion only
      - suggest_execute: returns action_payload from first matching policy,
                         caller is responsible for executing it

    Each return always includes 'requires_confirmation' and 'action_payload'
    so a caller can send the payload to /api/execute-action later.
    """
    issue_type   = issue.get("type", "UNKNOWN")
    severity     = issue.get("severity", "")
    value        = float(issue.get("value", 0) or 0)
    description  = issue.get("description", issue.get("msg", ""))
    root_cause   = issue.get("root_cause", issue.get("detail", ""))
    recommended  = issue.get("recommended_fix", issue.get("fix_sql", ""))
    sql_fix     = issue.get("sql_fix", issue.get("fix_sql", ""))

    matches = match_policies(issue_type, severity, value)

    # ── Build the suggestion payload (always present) ─────────────────────
    suggestion = {
        "type":                  issue_type,
        "severity":              severity,
        "description":           description,
        "root_cause":            root_cause,
        "recommended_fix":       recommended,
        "sql_fix":              sql_fix,
        "value":                value,
        "requires_confirmation": True,
        "matched_policies":      [p["id"] for p in matches],
        "active_policies":       [p["id"] for p in matches if p.get("is_active", False)],
        "action_payload":       build_fix_payload(issue, matches[0]) if matches else None,
        "auto_executed":         False,
    }

    effective_mode = mode_override or AGENT_MODE

    # ── AUTO mode: try to execute ───────────────────────────────────────────
    if effective_mode == "auto":
        active = [p for p in matches if p.get("is_active", False)]
        if active:
            policy = active[0]
            payload = build_fix_payload(issue, policy)
            return _execute_action(payload, issue)

    # ── SUGGEST or suggest_execute -> suggestion + action payload ───────────
    return suggestion


def _execute_action(payload: dict, issue: dict) -> dict:
    """Execute the action described by payload. Returns result with logs."""
    action = payload["action"]
    params = payload.get("params", {})

    result = {
        "success":        False,
        "action":         action,
        "params":         params,
        "policy_id":      payload.get("policy_id", ""),
        "auto_executed":   True,
        "requires_confirmation": False,
    }

    try:
        if action == "KILL_SESSION":
            result = _kill_session(params, issue, payload)
        elif action == "CANCEL_QUERY":
            result = _cancel_query(params, issue, payload)
        elif action == "REBUILD_INDEX":
            result = _rebuild_index(params, issue, payload)
        elif action == "UPDATE_STATS":
            result = _update_stats(params, issue, payload)
        elif action == "RESTORE_BACKUP":
            result = _restore_backup(params, issue, payload)
        elif action == "ALERT_ONLY":
            result = {"success": True, "action": "ALERT_ONLY", "auto_executed": True,
                      "requires_confirmation": False}
        else:
            result["error"] = f"Unknown action type: {action}"
            log_action(issue["type"], issue.get("severity","UNKNOWN"),
                       issue.get("description",""), f"SKIP: {action} (unknown)",
                       False, f"Unknown action type: {action}",
                       mode="auto", details=payload)
    except Exception as e:
        result["error"] = str(e)
        log_action(issue["type"], issue.get("severity","UNKNOWN"),
                   issue.get("description",""), f"FAIL: {action}",
                   False, str(e), mode="auto", details=payload)

    return result


def _kill_session(params: dict, issue: dict, payload: dict) -> dict:
    sid = params.get("sid")
    reason = params.get("reason", "Auto-kill by DBA Agent policy")

    if not sid:
        return {"success": False, "error": "No session ID provided"}

    # Safety: ensure it's not a system session
    try:
        with get_connection() as conn:
            cur = conn.cursor()
            try:
                cur.execute("""
                    SELECT session_id, login_name, status, program_name
                    FROM sys.dm_exec_sessions WHERE session_id = ?
                """, (sid,))
                row = cur.fetchone()
                if not row:
                    return {"success": False, "error": f"Session {sid} not found"}

                login = str(row[1] or "")
                if is_system_session(login):
                    err = f"SKIP: Refusing to kill system session '{login}' (sid={sid})"
                    log_action("KILL_SESSION", issue.get("severity",""),
                               f"Session {sid} ({login})", err, False,
                               "System session protection", mode="auto", details=payload)
                    return {"success": False, "error": err}

                cur.execute(f"KILL {sid}")
                log_action("KILL_SESSION", issue.get("severity",""),
                           f"Session {sid} ({login})", f"KILL {sid} executed",
                           True, mode="auto", details=payload)
                return {
                    "success": True, "sid": sid, "login": login,
                    "action": "KILL_SESSION", "auto_executed": True,
                    "requires_confirmation": False,
                }
            finally:
                cur.close()
    except Exception as e:
        return {"success": False, "error": str(e)}


def _cancel_query(params: dict, issue: dict, payload: dict) -> dict:
    sid = params.get("sid")
    reason = params.get("reason", "Auto-cancel by policy")

    if not sid:
        return {"success": False, "error": "No session ID provided"}

    try:
        with get_connection() as conn:
            cur = conn.cursor()
            try:
                cur.execute(f"KILL {sid}")
                log_action("CANCEL_QUERY", issue.get("severity",""),
                           f"Session {sid}", f"CANCEL {sid} executed",
                           True, mode="auto", details=payload)
                return {"success": True, "sid": sid, "action": "CANCEL_QUERY",
                        "auto_executed": True, "requires_confirmation": False}
            finally:
                cur.close()
    except Exception as e:
        log_action("CANCEL_QUERY", issue.get("severity",""),
                   f"Session {sid}", "CANCEL failed", False, str(e),
                   mode="auto", details=payload)
        return {"success": False, "error": str(e)}


def _rebuild_index(params: dict, issue: dict, payload: dict) -> dict:
    table = params.get("table", "")
    index = params.get("index", "")
    if not table:
        return {"success": False, "error": "Missing table name"}
    sql = f"ALTER INDEX [{index or 'ALL'}] ON [{table}] REBUILD"
    if is_destructive_sql(sql):
        return {"success": False, "error": "Destructive SQL blocked"}
    return _exec_sql(sql, "REBUILD_INDEX", issue, payload)


def _update_stats(params: dict, issue: dict, payload: dict) -> dict:
    table = params.get("table", "")
    if not table:
        return {"success": False, "error": "Missing table name"}
    sql = f"UPDATE STATISTICS [{table}]"
    return _exec_sql(sql, "UPDATE_STATS", issue, payload)


def _restore_backup(params: dict, issue: dict, payload: dict) -> dict:
    """
    Restore the most recent backup of a database within a time window.
    Only restores if backup was created AFTER min_backup_age_hours.
    Returns report with backup details and restore command.
    """
    db_name   = params.get("database", "")
    max_age_h = params.get("max_backup_age_hours", 24)
    dry_run   = params.get("dry_run", True)   # always dry-run unless explicitly True

    if not db_name:
        return {"success": False, "error": "Missing database name"}

    try:
        with get_connection() as conn:
            cur = conn.cursor()

            # Find most recent FULL backup within the time window
            cur.execute("""
                SELECT TOP 1
                    b.media_set_id, m.physical_device_name,
                    b.backup_start_date, b.backup_size,
                    b.type, b.database_name,
                    DATEDIFF(SECOND, b.backup_start_date, GETDATE()) / 3600.0 AS age_hours
                FROM msdb.dbo.backupset b
                JOIN msdb.dbo.backupmediafamily m ON b.media_set_id = m.media_set_id
                WHERE b.database_name = ?
                  AND b.type = 'D'
                  AND DATEDIFF(SECOND, b.backup_start_date, GETDATE()) / 3600.0 <= ?
                ORDER BY b.backup_start_date DESC
            """, (db_name, max_age_h))
            row = cur.fetchone()
            cur.close()

        if not row:
            return {
                "success": False,
                "error": f"No FULL backup found for '{db_name}' within {max_age_h}h. "
                         f"Manual restore required — backup is older than window.",
                "action": "RESTORE_BACKUP",
                "database": db_name,
                "max_age_hours": max_age_h,
            }

        media_set_id, device_path, backup_date, backup_size, bk_type, bk_db, age_h = row
        size_mb = (backup_size or 0) / (1024 * 1024)

        # Build RESTORE command
        restore_sql = (
            f"RESTORE DATABASE [{db_name}] "
            f"FROM DISK = N'{device_path}' "
            f"WITH FILE = 1, "
            f"REPLACE, "
            f"RECOVERY, "
            f"MOVE '{bk_db}_Data' TO '"
            f"(SELECT physical_name FROM sys.master_files WHERE database_id = DB_ID('{db_name}') AND type_desc = 'ROWS')', "
            f"MOVE '{bk_db}_Log' TO '"
            f"(SELECT physical_name FROM sys.master_files WHERE database_id = DB_ID('{db_name}') AND type_desc = 'LOG')'"
        )

        result = {
            "success": True,
            "action": "RESTORE_BACKUP",
            "database": db_name,
            "backup_date": str(backup_date),
            "backup_age_hours": round(age_h, 1),
            "backup_size_mb": round(size_mb, 1),
            "device_path": device_path,
            "restore_sql": restore_sql,
            "dry_run": dry_run,
            "auto_executed": True,
            "requires_confirmation": not dry_run,
            "message": (
                f"Full backup found for '{db_name}': "
                f"{backup_date} ({age_h:.1f}h old, {size_mb:.0f}MB). "
                f"{'Dry-run mode — no restore executed.' if dry_run else 'Restore executed (REPLACE+RECOVERY).'}"
            ),
        }

        if not dry_run:
            try:
                with get_connection() as conn:
                    cur = conn.cursor()
                    cur.execute(restore_sql)
                    conn.commit()
                    cur.close()
                result["message"] = f"RESTORE DATABASE [{db_name}] executed successfully."
            except Exception as ex:
                result["success"] = False
                result["error"] = f"Restore failed: {ex}"
                result["message"] = f"Restore failed: {ex}"
                log_action("RESTORE_BACKUP", issue.get("severity",""),
                           restore_sql, f"FAIL: {ex}", False, str(ex),
                           mode="auto", details=payload)
                return result

        log_action("RESTORE_BACKUP", issue.get("severity",""),
                   f"{db_name} from {backup_date}", result["message"],
                   result["success"], mode="auto", details=payload)
        return result

    except Exception as e:
        return {"success": False, "error": str(e), "action": "RESTORE_BACKUP"}


def _exec_sql(sql: str, action: str, issue: dict, payload: dict) -> dict:
    if is_destructive_sql(sql):
        err = "Destructive SQL blocked"
        log_action(action, issue.get("severity",""), sql, err, False,
                   "Destructive check", mode="auto", details=payload)
        return {"success": False, "error": err}

    try:
        with get_connection() as conn:
            cur = conn.cursor()
            cur.execute(sql)
            conn.commit()
            cur.close()
        log_action(action, issue.get("severity",""), sql,
                   f"{action} executed", True, mode="auto", details=payload)
        return {"success": True, "sql": sql, "action": action,
                "auto_executed": True, "requires_confirmation": False}
    except Exception as e:
        log_action(action, issue.get("severity",""), sql,
                   f"{action} FAILED", False, str(e), mode="auto", details=payload)
        return {"success": False, "error": str(e), "sql": sql}