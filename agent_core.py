"""
DBA Agent Core
==============
موديل واحد: dba_agent:latest
يشتغل على كل حاجة: analysis, chat, query tuning, simulation
"""

import json
import requests
from datetime import datetime

from config import (
    OLLAMA_URL, OLLAMA_CHAT_URL, OLLAMA_TAGS_URL,
    OLLAMA_MODEL, OLLAMA_TIMEOUT,
    AGENT_MODE,
)
from tools.memory_manager import get_related_patterns, read_memories
from tools.health_scoring import compute_health


# ═══════════════════════════════════════════════════════════════════════════════
# Ollama helpers
# ═══════════════════════════════════════════════════════════════════════════════

def _generate(prompt: str) -> str:
    """Single-turn generation — /api/generate"""
    resp = requests.post(
        OLLAMA_URL,
        json={
            "model":  OLLAMA_MODEL,
            "prompt": prompt,
            "stream": False,
            "options": {"temperature": 0.1, "num_predict": 2048},
        },
        timeout=OLLAMA_TIMEOUT,
    )
    resp.raise_for_status()
    data = resp.json()
    response = data.get("response", "").strip()

    if not response:
        raise ValueError("Ollama returned empty response")

    # If Ollama returned JSON, parse it and generate readable text
    if response.startswith("["):
        try:
            items = json.loads(response)
            if items and isinstance(items, list):
                parts = []
                for item in items[:5]:
                    if isinstance(item, dict):
                        t = item.get("title") or item.get("type") or item.get("name") or str(item)
                        sev = item.get("severity", "").upper()
                        parts.append(f"[{sev}] {t}")
                return "مشاكل محددة:\n" + "\n".join(parts)
        except Exception:
            pass

    if response.startswith("{"):
        try:
            obj = json.loads(response)
            # Try common keys for structured data
            for key in ("analysis", "result", "output", "summary", "diagnosis"):
                if key in obj and obj[key]:
                    return str(obj[key])
            # Fall back: dump all string values
            lines = []
            for k, v in obj.items():
                if v and isinstance(v, (str, int, float)):
                    lines.append(f"{k}: {v}")
            if lines:
                return "\n".join(lines)
        except Exception:
            pass

    # Check if response is still JSON-like but wasn't parseable
    if response.startswith("[") or response.startswith("{"):
        raise ValueError(f"Ollama returned unparseable data format: {response[:100]}")

    return response


def _chat(messages: list) -> str:
    """Multi-turn chat — /api/chat"""
    resp = requests.post(
        OLLAMA_CHAT_URL,
        json={
            "model":    OLLAMA_MODEL,
            "messages": messages,
            "stream":   False,
            "options": {"temperature": 0.1, "num_predict": 2048},
        },
        timeout=OLLAMA_TIMEOUT,
    )
    resp.raise_for_status()
    return resp.json().get("message", {}).get("content", "").strip()


def _err(msg: str) -> dict:
    return {"success": False, "error": msg}


# ═══════════════════════════════════════════════════════════════════════════════
# Safe float helper
# ═══════════════════════════════════════════════════════════════════════════════

def _f(v, default: float = 0.0) -> float:
    """Handles None / Decimal-as-string / int / float safely."""
    if v is None:
        return default
    try:
        return float(v)
    except (ValueError, TypeError):
        return default


# ═══════════════════════════════════════════════════════════════════════════════
# Snapshot → text
# ═══════════════════════════════════════════════════════════════════════════════

def _fmt_snapshot(snap: dict) -> str:
    lines = []

    sq = snap.get("slow_queries", [])
    if sq:
        lines.append(f"\n## Slow Queries ({len(sq)})")
        for q in sq[:6]:
            lines.append(
                f"- avg {_f(q.get('avg_elapsed_ms')):.0f}ms"
                f" | cpu {_f(q.get('avg_cpu_ms')):.0f}ms"
                f" | reads {_f(q.get('avg_logical_reads')):.0f}"
                f" | exec×{q.get('execution_count', 0)}"
                f" | db:{q.get('db_name', '')}"
                f" | {str(q.get('query_text', ''))[:200]}"
            )

    mi = snap.get("missing_indexes", [])
    if mi:
        lines.append(f"\n## Missing Indexes ({len(mi)})")
        for idx in mi[:6]:
            lines.append(
                f"- score {_f(idx.get('improvement_score')):.0f}"
                f" | impact {_f(idx.get('avg_user_impact')):.0f}%"
                f" | {idx.get('table_name', '')}"
                f" | {str(idx.get('create_index_sql', ''))[:160]}"
            )

    bl = snap.get("blocking_sessions", [])
    if bl:
        lines.append(f"\n## ⚠️ BLOCKING ({len(bl)} sessions)")
        for b in bl:
            lines.append(
                f"- session {b.get('session_id')} blocked by {b.get('blocking_session_id')}"
                f" | wait {_f(b.get('wait_sec')):.1f}s"
                f" | {b.get('wait_type', '')}"
                f" | {str(b.get('blocked_query', ''))[:130]}"
            )

    ws = snap.get("wait_stats", [])
    if ws:
        lines.append("\n## Top Wait Stats")
        for w in ws[:6]:
            lines.append(f"- {w.get('wait_type','')}: {_f(w.get('pct')):.1f}%")

    ui = snap.get("unused_indexes", [])
    if ui:
        lines.append(f"\n## Unused Indexes ({len(ui)})")
        for u in ui[:4]:
            lines.append(
                f"- {u.get('table_name','')}.{u.get('index_name','')}"
                f" | writes:{u.get('total_writes', 0)}"
            )

    db = snap.get("db_size_info", [])
    if db:
        lines.append("\n## DB Files")
        for dbf in db:
            lines.append(
                f"- [{dbf.get('type_desc','')}] {dbf.get('file_name','')}"
                f" {_f(dbf.get('size_mb')):.0f}MB used:{_f(dbf.get('used_pct')):.0f}%"
            )

    frag = snap.get("index_fragmentation", [])
    if frag:
        lines.append(f"\n## Index Fragmentation ({len(frag)} fragmented)")
        for fr in frag[:4]:
            lines.append(
                f"- {fr.get('table_name','')}.{fr.get('index_name','')}"
                f" | frag:{_f(fr.get('avg_fragmentation_in_percent')):.0f}%"
                f" | {fr.get('recommendation','')}"
            )

    dead = snap.get("recent_deadlocks", [])
    if dead:
        lines.append(f"\n## Recent Deadlocks ({len(dead)})")

    err = snap.get("errors", [])
    if err:
        lines.append(f"\n## Collection Errors: {err}")

    return "\n".join(lines) if lines else "No significant issues detected."


def _fmt_memories(memories: list) -> str:
    if not memories:
        return ""
    lines = ["## Learned Patterns & Past Fixes"]
    for m in memories[:8]:
        fix = f" → FIX: {m['sql_after'][:200]}" if m.get("sql_after") else ""
        lines.append(f"[{m['type'].upper()}] {m['title']}: {m['content'][:250]}{fix}")
    return "\n".join(lines)


def _schema_ctx(query: str = None) -> str:
    try:
        from tools.schema_docs import build_ai_context
        return build_ai_context(query=query) or ""
    except Exception:
        return ""


# ═══════════════════════════════════════════════════════════════════════════════
# System context
# ═══════════════════════════════════════════════════════════════════════════════

MODE_DESC = {
    "observe": "READ-ONLY — analysis only, no changes",
    "suggest": "SUGGEST — recommendations only, no execution",
    "auto":    "AUTO — can apply safe maintenance actions",
}

HEALTH_WEIGHTS = {
    "performance": 0.30,
    "blocking": 0.20,
    "deadlocks": 0.15,
    "waits": 0.15,
    "indexes": 0.15,
    "data_quality": 0.05,
}

HEALTH_LIMITS = {
    "slow_query_count_warn": 3,
    "slow_query_count_crit": 10,
    "query_latency_ms_warn": 1000,
    "query_latency_ms_crit": 5000,
    "query_cpu_ms_warn": 500,
    "query_cpu_ms_crit": 3000,
    "blocking_count_warn": 1,
    "blocking_count_crit": 4,
    "blocking_wait_sec_warn": 5,
    "blocking_wait_sec_crit": 30,
    "deadlocks_warn": 1,
    "deadlocks_crit": 3,
    "wait_pct_warn": 15,
    "wait_pct_crit": 35,
    "missing_index_count_warn": 3,
    "missing_index_count_crit": 10,
    "frag_pct_warn": 20,
    "frag_pct_crit": 40,
    "unused_index_count_warn": 5,
    "unused_index_count_crit": 15,
    "collection_errors_crit": 3,
}

HEALTH_PENALTIES = {
    "deadlock_each": 3,
    "deadlock_cap": 15,
    "blocking_burst": 8,
    "collection_error_each": 2,
    "collection_error_cap": 10,
    "missing_component_each": 2,
    "missing_component_cap": 10,
}


def _health_label_ar(score: int) -> str:
    if score >= 85:
        return "ممتاز"
    if score >= 70:
        return "جيد"
    if score >= 50:
        return "متوسط"
    return "حرج"


def _format_analysis_ar(health: dict, ai_text: str = "") -> str:
    score = int(health.get("health_score", 0))
    issues = health.get("top_issues", []) or []
    dq = health.get("data_quality", {}) or {}

    lines = []
    lines.append(f"🩺 الحالة العامة: {score}% ({_health_label_ar(score)})")
    lines.append("")
    lines.append("📌 الملخص:")
    if not issues:
        lines.append("- لا توجد مؤشرات حرجة حاليًا، مع ضرورة الاستمرار في المراقبة الدورية.")
    else:
        for i, issue in enumerate(issues[:4], 1):
            lines.append(f"- {i}) {issue.get('summary_ar', 'مشكلة تحتاج مراجعة')}")

    lines.append("")
    lines.append("🔍 السبب المحتمل:")
    if issues:
        top = issues[0]
        lines.append(f"- السبب الأعلى تأثيرًا مرتبط بـ {top.get('key', 'المؤشرات التشغيلية')} (شدة: {top.get('severity', 'unknown')}).")
    else:
        lines.append("- لا يوجد سبب ضاغط واضح في البيانات الحالية.")

    lines.append("")
    lines.append("✅ التوصيات العملية:")
    if issues:
        for rec in issues[:4]:
            lines.append(f"- {rec.get('recommendation_ar', 'راجِع المؤشر ونفّذ تحسينًا تدريجيًا.')}")
    else:
        lines.append("- الاستمرار على نفس الإعدادات مع مراجعة أسبوعية للـ wait stats و slow queries.")

    lines.append("")
    lines.append("📊 جودة البيانات:")
    lines.append(
        f"- الثقة: {dq.get('confidence', 'unknown')} | "
        f"coverage: {dq.get('coverage_pct', 0)}% | "
        f"errors: {dq.get('collection_errors', 0)}"
    )

    return "\n".join(lines)


DBA_SYSTEM = f"""You are an expert SQL Server DBA.
Server: hydro-i\\MSSQLSERVER01
Database: ecommerce_db
Agent Mode: {AGENT_MODE} ({MODE_DESC.get(AGENT_MODE, '')})

Rules:
- Quote actual numbers from the data
- Priority: BLOCKING > DEADLOCKS > SLOW QUERIES > MISSING INDEXES > FRAGMENTATION
- Always give exact T-SQL fix commands
- Estimate improvement % for every recommendation
- Reference past patterns from memory when relevant
"""


# ═══════════════════════════════════════════════════════════════════════════════
# Public API
# ═══════════════════════════════════════════════════════════════════════════════

def analyze_snapshot(snapshot: dict, user_question: str = None) -> dict:
    """Full snapshot analysis."""
    snapshot = snapshot or {}
    memories = read_memories(limit=15)
    mem_text = _fmt_memories(memories)
    snap_text = _fmt_snapshot(snapshot)
    schema = _schema_ctx()

    health = compute_health(
        snapshot=snapshot,
        weights=HEALTH_WEIGHTS,
        limits=HEALTH_LIMITS,
        penalties_cfg=HEALTH_PENALTIES,
    )

    prompt = f"""{DBA_SYSTEM}

{mem_text}

{schema}

--- CURRENT SNAPSHOT ---
{snap_text}

--- TASK ---
{user_question or 'Explain top bottlenecks, probable root causes, and exact T-SQL fixes with impact estimate. Do not output JSON.'}

Format:
Critical Issues:
Analysis:
Fixes (T-SQL):
Impact Estimate:
"""
    try:
        ai_text = _generate(prompt)
        analysis_ar = _format_analysis_ar(health, ai_text)
        score = int(health.get("health_score", 0))

        return {
            "success": True,
            "analysis": analysis_ar,
            "analysis_raw_en": ai_text,
            "health_score": score,
            "health_percent": float(score),
            "score_breakdown": health.get("score_breakdown", {}),
            "top_issues": health.get("top_issues", []),
            "data_quality": health.get("data_quality", {}),
            "model": OLLAMA_MODEL,
            "timestamp": datetime.utcnow().isoformat(),
        }

    except requests.exceptions.ConnectionError:
        return _err(f"Ollama غير متاح على {OLLAMA_URL} — تأكد إن Ollama شغال و'{OLLAMA_MODEL}' متحمّل")
    except requests.exceptions.Timeout:
        return _err(f"Timeout بعد {OLLAMA_TIMEOUT}s — زوّد OLLAMA_TIMEOUT في .env")
    except Exception as e:
        return _err(str(e))


def chat_with_agent(messages: list, snapshot: dict = None) -> dict:
    """Multi-turn DBA copilot."""
    system_parts = [DBA_SYSTEM]

    if snapshot:
        system_parts.append("\n--- CURRENT SNAPSHOT ---\n" + _fmt_snapshot(snapshot))

    schema = _schema_ctx()
    if schema:
        system_parts.append(schema)

    memories = read_memories(limit=10)
    mem_text = _fmt_memories(memories)
    if mem_text:
        system_parts.append(mem_text)

    ollama_messages = [
        {"role": "system", "content": "\n\n".join(system_parts)},
        *messages,
    ]

    try:
        reply = _chat(ollama_messages)
        return {"success": True, "response": reply, "model": OLLAMA_MODEL}
    except requests.exceptions.ConnectionError:
        return _err(f"Ollama غير متاح — تأكد إن Ollama شغال و'{OLLAMA_MODEL}' متحمّل")
    except requests.exceptions.Timeout:
        return _err(f"Timeout بعد {OLLAMA_TIMEOUT}s — زوّد OLLAMA_TIMEOUT في .env")
    except Exception as e:
        return _err(str(e))


def assess_query_performance(query: str, snapshot: dict = None) -> dict:
    """Analyze a specific SQL query for performance issues."""
    related     = get_related_patterns(query_fragment=query)
    schema_hint = _schema_ctx(query=query)
    mem_hint    = ""
    if related:
        mem_hint = "\nRELATED PAST FIXES:\n" + "\n".join(
            f"- {m['title']}: {m['content'][:200]}" for m in related[:3]
        )

    prompt = f"""{DBA_SYSTEM}

{schema_hint}
{mem_hint}

حلّل استعلام T-SQL التالي من ناحية الأداء بشكل عملي:

```sql
{query}
```

المطلوب:
1) مشاكل الأداء المكتشفة (إن وجدت)
2) السبب الجذري لكل مشكلة
3) الإصلاح المقترح بـ T-SQL بشكل مباشر
4) تقدير التحسن المتوقع بالنسبة المئوية

اكتب النتيجة باللغة العربية وبشكل واضح للمطور/DBA.
إذا كان الاستعلام جيدًا، اذكر بوضوح أنه لا توجد مشكلة أداء حرجة.
"""
    try:
        text = _generate(prompt)
        return {"success": True, "analysis": text}
    except requests.exceptions.ConnectionError:
        return _err("Ollama غير متاح")
    except requests.exceptions.Timeout:
        return _err(f"Timeout — زوّد OLLAMA_TIMEOUT (الحالي: {OLLAMA_TIMEOUT}s)")
    except Exception as e:
        return _err(str(e))


def generate_index_recommendation(table: str, query: str) -> dict:
    prompt = f"""{DBA_SYSTEM}

Generate optimal index strategy for:
Table: {table}
Query:
```sql
{query}
```

Include:
1. CREATE INDEX T-SQL (with INCLUDE if needed)
2. Expected read improvement %
3. Write overhead estimate
4. Composite vs covering index recommendation
5. Any alternatives (filtered index, indexed view)
"""
    try:
        text = _generate(prompt)
        return {"success": True, "recommendation": text}
    except Exception as e:
        return _err(str(e))


def simulate_change_impact_ai(change_type: str, details: dict, snapshot: dict = None) -> dict:
    context = ""
    if snapshot:
        table    = details.get("table", "")
        relevant = [
            q for q in snapshot.get("slow_queries", [])
            if table.lower() in str(q.get("query_text", "")).lower()
        ]
        if relevant:
            context = "\nAffected slow queries:\n" + "\n".join(
                f"- avg {_f(q.get('avg_elapsed_ms')):.0f}ms: {str(q.get('query_text',''))[:150]}"
                for q in relevant[:3]
            )

    prompt = f"""{DBA_SYSTEM}

Impact simulation for proposed change:
Type: {change_type}
Details: {json.dumps(details, indent=2)}
{context}

Analyze:
## Read Performance: expected improvement %
## Write Overhead: INSERT/UPDATE/DELETE impact %
## Storage: estimated additional space
## Risk: LOW / MEDIUM / HIGH + rollback T-SQL
## Recommendation: YES / NO / CONDITIONAL + best time to apply
"""
    try:
        text = _generate(prompt)
        return {
            "success":      True,
            "change_type":  change_type,
            "details":      details,
            "simulation":   text,
            "simulated_at": datetime.utcnow().isoformat(),
        }
    except Exception as e:
        return _err(str(e))


def get_ollama_status() -> dict:
    try:
        r      = requests.get(OLLAMA_TAGS_URL, timeout=5)
        models = [m["name"] for m in r.json().get("models", [])]
        ready  = any(OLLAMA_MODEL in m for m in models)
        return {
            "running":     True,
            "model":       OLLAMA_MODEL,
            "model_ready": ready,
            "all_models":  models,
        }
    except Exception as e:
        return {"running": False, "error": str(e)}
