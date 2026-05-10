"""
Advanced Analysis Tools
========================
1. Anomaly Detector       — unusual patterns, sudden table growth, abnormal DML
2. Query Regression Detector — compare query performance today vs baseline
3. Self-Healing Engine    — suggest + optionally auto-apply safe fixes
4. Change Impact Simulator — estimate impact before applying changes
"""

import json
import os
from datetime import datetime, timedelta
from config import SNAPSHOT_FILE, AGENT_MODE


# ══════════════════════════════════════════════════════════════════════════════
# 1. ANOMALY DETECTOR
# ══════════════════════════════════════════════════════════════════════════════

def detect_anomalies(current_snapshot: dict, previous_snapshot: dict = None) -> dict:
    """
    Compare current snapshot to previous baseline to find anomalies.
    If no previous snapshot, load from disk history.
    """
    anomalies = []

    if previous_snapshot is None:
        # Try to load saved history
        if os.path.exists(SNAPSHOT_FILE):
            try:
                with open(SNAPSHOT_FILE) as f:
                    saved = json.load(f)
                    previous_snapshot = saved.get("snapshot")
            except Exception:
                pass

    if not previous_snapshot:
        return {"anomalies": [], "message": "No baseline available for comparison"}

    curr = current_snapshot
    prev = previous_snapshot

    # ── Slow query count spike ───────────────────────────────────────────────
    curr_slow = len(curr.get("slow_queries", []))
    prev_slow = len(prev.get("slow_queries", []))
    if prev_slow > 0 and curr_slow > prev_slow * 1.5:
        anomalies.append({
            "type":     "QUERY_SPIKE",
            "severity": "HIGH",
            "msg":      f"Slow queries jumped from {prev_slow} to {curr_slow} (+{int((curr_slow/prev_slow-1)*100)}%)",
            "detail":   "Recent deployment or data growth may be the cause",
        })

    # ── New blocking that didn't exist before ────────────────────────────────
    curr_block = len(curr.get("blocking_sessions", []))
    prev_block = len(prev.get("blocking_sessions", []))
    if curr_block > 0 and prev_block == 0:
        anomalies.append({
            "type":     "NEW_BLOCKING",
            "severity": "CRITICAL",
            "msg":      f"New blocking detected: {curr_block} session(s) blocked",
            "detail":   "Run blocking analysis immediately",
        })

    # ── Missing indexes explosion ─────────────────────────────────────────────
    curr_idx = len(curr.get("missing_indexes", []))
    prev_idx = len(prev.get("missing_indexes", []))
    if curr_idx > prev_idx + 5:
        anomalies.append({
            "type":     "INDEX_DEGRADATION",
            "severity": "MEDIUM",
            "msg":      f"Missing indexes increased by {curr_idx - prev_idx} (was {prev_idx}, now {curr_idx})",
            "detail":   "New queries or schema changes may have introduced new access patterns",
        })

    # ── Wait stat anomaly ─────────────────────────────────────────────────────
    curr_waits = {w["wait_type"]: w for w in curr.get("wait_stats", [])}
    prev_waits = {w["wait_type"]: w for w in prev.get("wait_stats", [])}

    for wtype, wdata in curr_waits.items():
        curr_pct = float(wdata.get("pct", 0) or 0)
        prev_pct = float(prev_waits.get(wtype, {}).get("pct", 0) or 0)
        if curr_pct > 20 and curr_pct > prev_pct * 2:
            anomalies.append({
                "type":     "WAIT_STAT_SPIKE",
                "severity": "HIGH",
                "msg":      f"{wtype} wait spiked: {prev_pct:.1f}% → {curr_pct:.1f}%",
                "detail":   f"Possible resource contention or configuration issue",
            })

    return {
        "anomalies": anomalies,
        "compared_at": datetime.utcnow().isoformat(),
        "total_found": len(anomalies),
    }


# ══════════════════════════════════════════════════════════════════════════════
# 2. QUERY REGRESSION DETECTOR
# ══════════════════════════════════════════════════════════════════════════════

def detect_query_regressions(current_snapshot: dict, baseline_snapshot: dict = None) -> dict:
    """
    Find queries that degraded in performance between two snapshots.
    Matches by query text prefix (first 100 chars).
    """
    if not baseline_snapshot:
        if os.path.exists(SNAPSHOT_FILE):
            try:
                with open(SNAPSHOT_FILE) as f:
                    saved = json.load(f)
                    baseline_snapshot = saved.get("snapshot")
            except Exception:
                pass

    if not baseline_snapshot:
        return {"regressions": [], "message": "No baseline for comparison"}

    curr_queries = {
        str(q.get("query_text", ""))[:100]: q
        for q in current_snapshot.get("slow_queries", [])
    }
    base_queries = {
        str(q.get("query_text", ""))[:100]: q
        for q in baseline_snapshot.get("slow_queries", [])
    }

    regressions = []
    for key, curr_q in curr_queries.items():
        if key in base_queries:
            base_q    = base_queries[key]
            curr_ms   = float(curr_q.get("avg_elapsed_ms", 0) or 0)
            base_ms   = float(base_q.get("avg_elapsed_ms", 0) or 0)
            curr_reads = float(curr_q.get("avg_logical_reads", 0) or 0)
            base_reads = float(base_q.get("avg_logical_reads", 0) or 0)

            if base_ms > 0:
                elapsed_change = (curr_ms - base_ms) / base_ms * 100
                reads_change   = (curr_reads - base_reads) / max(base_reads, 1) * 100

                if elapsed_change > 50 or reads_change > 100:
                    regressions.append({
                        "query_preview":   key[:80],
                        "db_name":         curr_q.get("db_name"),
                        "baseline_ms":     round(base_ms, 0),
                        "current_ms":      round(curr_ms, 0),
                        "elapsed_change_pct": round(elapsed_change, 1),
                        "baseline_reads":  round(base_reads, 0),
                        "current_reads":   round(curr_reads, 0),
                        "reads_change_pct": round(reads_change, 1),
                        "severity":        "CRITICAL" if elapsed_change > 200 else "HIGH" if elapsed_change > 100 else "MEDIUM",
                    })

    regressions.sort(key=lambda x: x["elapsed_change_pct"], reverse=True)
    return {
        "regressions":  regressions,
        "total_found":  len(regressions),
        "compared_at":  datetime.utcnow().isoformat(),
    }


# ══════════════════════════════════════════════════════════════════════════════
# 3. SELF-HEALING ENGINE
# ══════════════════════════════════════════════════════════════════════════════

SAFE_AUTO_ACTIONS = {
    "UPDATE_STATISTICS":    "UPDATE STATISTICS {table}",
    "REORGANIZE_INDEX":     "ALTER INDEX {index} ON {table} REORGANIZE",
    "REBUILD_INDEX":        "ALTER INDEX {index} ON {table} REBUILD",
}

REQUIRES_APPROVAL = {
    "CREATE_INDEX": "CREATE INDEX ...",
    "DROP_INDEX":   "DROP INDEX ...",
    "SHRINK_LOG":   "DBCC SHRINKFILE ...",
}


def generate_healing_plan(snapshot: dict) -> dict:
    """
    Analyze snapshot and generate a self-healing action plan.
    Returns: list of actions with risk level, expected impact, SQL.
    """
    actions     = []
    auto_safe   = []
    needs_approval = []

    # ── Missing index recommendations ─────────────────────────────────────────
    for idx in snapshot.get("missing_indexes", [])[:5]:
        score = float(idx.get("improvement_score", 0) or 0)
        impact = float(idx.get("avg_user_impact", 0) or 0)
        action = {
            "type":             "CREATE_INDEX",
            "risk":             "MEDIUM",
            "expected_improvement": f"~{impact:.0f}% query speed improvement",
            "sql":              idx.get("create_index_sql", ""),
            "table":            idx.get("table_name", ""),
            "score":            score,
            "requires_approval": True,
            "reason":           f"Missing index with score {score:.0f} (impact {impact:.0f}%)",
        }
        actions.append(action)
        needs_approval.append(action)

    # ── Fragmented index recommendations ─────────────────────────────────────
    for frag in snapshot.get("index_fragmentation", []):
        frag_pct = float(frag.get("avg_fragmentation_in_percent", 0) or 0)
        rec = frag.get("recommendation", "OK")
        if rec != "OK":
            risk = "LOW" if "REORGANIZE" in rec else "MEDIUM"
            action = {
                "type":              "REBUILD_INDEX" if "REBUILD" in rec else "REORGANIZE_INDEX",
                "risk":              risk,
                "expected_improvement": f"Reduce fragmentation from {frag_pct:.0f}%",
                "sql":               rec,
                "table":             frag.get("table_name", ""),
                "index":             frag.get("index_name", ""),
                "requires_approval": AGENT_MODE != "auto",
            }
            actions.append(action)
            if AGENT_MODE == "auto":
                auto_safe.append(action)
            else:
                needs_approval.append(action)

    # ── Unused index cleanup suggestions ─────────────────────────────────────
    for unused in snapshot.get("unused_indexes", [])[:3]:
        writes = int(unused.get("total_writes", 0) or 0)
        action = {
            "type":              "DROP_INDEX",
            "risk":              "HIGH",
            "expected_improvement": f"Reduce write overhead ({writes:,} unnecessary writes)",
            "sql":               unused.get("drop_sql", ""),
            "table":             unused.get("table_name", ""),
            "index":             unused.get("index_name", ""),
            "requires_approval": True,
            "reason":            f"Index has {writes:,} writes but 0 reads",
        }
        actions.append(action)
        needs_approval.append(action)

    return {
        "total_actions":     len(actions),
        "auto_safe_count":   len(auto_safe),
        "needs_approval":    len(needs_approval),
        "agent_mode":        AGENT_MODE,
        "actions":           actions,
        "auto_safe":         auto_safe,
        "approval_required": needs_approval,
        "generated_at":      datetime.utcnow().isoformat(),
    }


# ══════════════════════════════════════════════════════════════════════════════
# 4. CHANGE IMPACT SIMULATOR
# ══════════════════════════════════════════════════════════════════════════════

def simulate_change_impact(change_type: str, details: dict, snapshot: dict = None) -> dict:
    """
    Estimate the impact of a proposed change using Ollama AI + heuristics.
    """
    from agent_core import simulate_change_impact_ai
    return simulate_change_impact_ai(change_type, details, snapshot)


# ══════════════════════════════════════════════════════════════════════════════
# 5. AUTO DOCUMENTATION GENERATOR
# ══════════════════════════════════════════════════════════════════════════════

def _f(v, default: float = 0.0) -> float:
    """Safe float — handles None, Decimal-strings, int, float."""
    if v is None:
        return default
    try:
        return float(v)
    except (ValueError, TypeError):
        return default


def generate_performance_report(snapshot: dict, analysis: dict) -> dict:
    """
    Auto-generate a formatted performance report from snapshot + AI analysis.
    """
    now   = datetime.utcnow()
    score = analysis.get("health_score", "N/A")
    snap  = snapshot or {}

    lines = [
        f"# SQL Server Performance Report",
        f"**Generated:** {now.strftime('%Y-%m-%d %H:%M UTC')}",
        f"**Health Score:** {score}/100",
        "",
        "---",
        "",
        "## Executive Summary",
        analysis.get("analysis", "No AI analysis available.")[:500],
        "",
        "---",
        "",
        "## Slow Queries",
        f"Found **{len(snap.get('slow_queries', []))}** slow queries.",
    ]

    for i, q in enumerate(snap.get("slow_queries", [])[:5], 1):
        lines += [
            f"\n### {i}. {q.get('db_name','?')} — avg {_f(q.get('avg_elapsed_ms')):.0f}ms",
            f"```sql",
            str(q.get("query_text",""))[:300],
            "```",
        ]

    lines += [
        "",
        "---",
        "",
        "## Missing Indexes",
        f"Found **{len(snap.get('missing_indexes', []))}** missing index opportunities.",
    ]

    for idx in snap.get("missing_indexes", [])[:3]:
        lines += [
            f"\n- **Score {_f(idx.get('improvement_score')):.0f}** | Table: `{idx.get('table_name','?')}`",
            f"  ```sql",
            f"  {idx.get('create_index_sql','')[:200]}",
            f"  ```",
        ]

    lines += [
        "",
        "---",
        "",
        "## Blocking & Deadlocks",
        f"- Active blocking sessions: **{len(snap.get('blocking_sessions', []))}**",
        f"- Recent deadlocks: **{len(snap.get('recent_deadlocks', []))}**",
        "",
        "---",
        "",
        "## Top Wait Types",
    ]

    for w in snap.get("wait_stats", [])[:5]:
        lines.append(f"- `{w.get('wait_type','')}` — {_f(w.get('pct')):.1f}%")

    lines += [
        "",
        "---",
        "",
        "## Database File Usage",
    ]
    for dbf in snap.get("db_size_info", []):
        lines.append(
            f"- **{dbf.get('file_name','')}** ({dbf.get('type_desc','')}) — "
            f"{_f(dbf.get('size_mb')):.0f} MB / {_f(dbf.get('used_pct')):.0f}% used"
        )

    lines += ["", "---", "", "*Report generated by DBA Agent*"]

    return {
        "success":    True,
        "report_md":  "\n".join(lines),
        "generated":  now.isoformat(),
        "score":      score,
    }
