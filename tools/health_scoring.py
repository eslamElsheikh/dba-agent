"""
Deterministic Health Scoring
============================
Compute a stable 0..100 health score from snapshot metrics.
"""

from __future__ import annotations

from typing import Dict, List, Tuple


def _f(v, default: float = 0.0) -> float:
    if v is None:
        return default
    try:
        return float(v)
    except (ValueError, TypeError):
        return default


def _clamp(v: float, lo: float = 0.0, hi: float = 100.0) -> float:
    return max(lo, min(hi, v))


def _safe_avg(values: List[float]) -> float:
    if not values:
        return 0.0
    return sum(values) / len(values)


def _linear_ratio(value: float, warn: float, crit: float) -> float:
    """
    Normalize metric to 0..1 badness.
    <= warn => 0 (good), >= crit => 1 (critical), linear in-between.
    """
    if crit <= warn:
        return 1.0 if value > warn else 0.0
    if value <= warn:
        return 0.0
    if value >= crit:
        return 1.0
    return (value - warn) / (crit - warn)


def _score_from_badness(badness: float) -> float:
    return _clamp(100.0 * (1.0 - badness))


def _build_issue(key: str, severity: str, summary_ar: str, value, recommendation_ar: str) -> dict:
    return {
        "key": key,
        "severity": severity,
        "summary_ar": summary_ar,
        "value": value,
        "recommendation_ar": recommendation_ar,
    }


def _score_performance(snapshot: dict, limits: dict) -> Tuple[float, List[dict], bool]:
    sq = snapshot.get("slow_queries", []) or []
    if not isinstance(sq, list):
        return 50.0, [], False

    count = len(sq)
    avg_ms_vals = [_f(q.get("avg_elapsed_ms")) for q in sq]
    cpu_ms_vals = [_f(q.get("avg_cpu_ms")) for q in sq]
    worst_ms = max(avg_ms_vals) if avg_ms_vals else 0.0
    avg_ms = _safe_avg(avg_ms_vals)
    avg_cpu = _safe_avg(cpu_ms_vals)

    count_bad = _linear_ratio(count, limits["slow_query_count_warn"], limits["slow_query_count_crit"])
    latency_bad = _linear_ratio(worst_ms, limits["query_latency_ms_warn"], limits["query_latency_ms_crit"])
    cpu_bad = _linear_ratio(avg_cpu, limits["query_cpu_ms_warn"], limits["query_cpu_ms_crit"])

    badness = 0.45 * count_bad + 0.45 * latency_bad + 0.10 * cpu_bad
    score = _score_from_badness(badness)

    issues = []
    if count > limits["slow_query_count_warn"]:
        sev = "critical" if count >= limits["slow_query_count_crit"] else "high"
        issues.append(_build_issue(
            "slow_queries",
            sev,
            f"عدد الاستعلامات البطيئة مرتفع ({count}).",
            count,
            "راجع أعلى الاستعلامات زمنًا ونفّذ فهارس مفقودة وتحسينات WHERE/JOIN."
        ))
    if worst_ms > limits["query_latency_ms_warn"]:
        sev = "critical" if worst_ms >= limits["query_latency_ms_crit"] else "high"
        issues.append(_build_issue(
            "query_latency",
            sev,
            f"زمن أبطأ استعلام مرتفع ({worst_ms:.0f}ms).",
            round(worst_ms, 1),
            "حلّل خطة التنفيذ، عالج table scans، وفعّل tuning تدريجي."
        ))

    return score, issues, True


def _score_blocking(snapshot: dict, limits: dict) -> Tuple[float, List[dict], bool]:
    blocking = snapshot.get("blocking_sessions", []) or []
    if not isinstance(blocking, list):
        return 50.0, [], False

    count = len(blocking)
    waits = [_f(b.get("wait_sec")) for b in blocking]
    max_wait = max(waits) if waits else 0.0

    count_bad = _linear_ratio(count, limits["blocking_count_warn"], limits["blocking_count_crit"])
    wait_bad = _linear_ratio(max_wait, limits["blocking_wait_sec_warn"], limits["blocking_wait_sec_crit"])
    badness = 0.7 * count_bad + 0.3 * wait_bad
    score = _score_from_badness(badness)

    issues = []
    if count > 0:
        sev = "critical" if count >= limits["blocking_count_crit"] else "high"
        issues.append(_build_issue(
            "blocking_sessions",
            sev,
            f"يوجد جلسات blocking نشطة ({count}).",
            count,
            "حدّد الجلسة المسببة، قصّر المعاملات الطويلة، وقلل lock contention."
        ))

    return score, issues, True


def _score_deadlocks(snapshot: dict, limits: dict) -> Tuple[float, List[dict], bool]:
    deadlocks = snapshot.get("recent_deadlocks", []) or []
    if not isinstance(deadlocks, list):
        return 50.0, [], False

    count = len(deadlocks)
    badness = _linear_ratio(count, limits["deadlocks_warn"], limits["deadlocks_crit"])
    score = _score_from_badness(badness)

    issues = []
    if count > 0:
        sev = "critical" if count >= limits["deadlocks_crit"] else "high"
        issues.append(_build_issue(
            "deadlocks",
            sev,
            f"تم رصد deadlocks حديثة ({count}).",
            count,
            "وحّد ترتيب الوصول للجداول، أضف فهارس داعمة، وراجع مستوى العزل."
        ))

    return score, issues, True


def _score_waits(snapshot: dict, limits: dict) -> Tuple[float, List[dict], bool]:
    waits = snapshot.get("wait_stats", []) or []
    if not isinstance(waits, list):
        return 50.0, [], False

    if not waits:
        return 85.0, [], True

    top_wait = waits[0] if waits else {}
    top_wait_type = top_wait.get("wait_type", "UNKNOWN")
    top_pct = _f(top_wait.get("pct_of_total") or top_wait.get("pct"))

    high_waits = [w for w in waits if _f(w.get("pct_of_total") or w.get("pct")) >= limits["wait_pct_warn"]]
    count_bad = _linear_ratio(len(high_waits), 1, 4)
    top_bad = _linear_ratio(top_pct, limits["wait_pct_warn"], limits["wait_pct_crit"])
    badness = 0.4 * count_bad + 0.6 * top_bad
    score = _score_from_badness(badness)

    issues = []
    if top_pct >= limits["wait_pct_warn"]:
        sev = "critical" if top_pct >= limits["wait_pct_crit"] else "high"
        issues.append(_build_issue(
            "wait_stats",
            sev,
            f"ضغط الانتظار مرتفع: {top_wait_type} بنسبة {top_pct:.1f}%.",
            round(top_pct, 2),
            "عالج نوع الانتظار الأعلى أولًا (I/O أو locking أو log throughput) قبل أي tuning عام."
        ))

    return score, issues, True


def _score_index_health(snapshot: dict, limits: dict) -> Tuple[float, List[dict], bool]:
    missing = snapshot.get("missing_indexes", []) or []
    frag = snapshot.get("index_fragmentation", []) or []
    unused = snapshot.get("unused_indexes", []) or []

    if not isinstance(missing, list) or not isinstance(frag, list) or not isinstance(unused, list):
        return 50.0, [], False

    missing_count = len(missing)
    frag_vals = [_f(i.get("avg_fragmentation_in_percent")) for i in frag]
    frag_avg = _safe_avg(frag_vals)
    unused_count = len(unused)

    missing_bad = _linear_ratio(missing_count, limits["missing_index_count_warn"], limits["missing_index_count_crit"])
    frag_bad = _linear_ratio(frag_avg, limits["frag_pct_warn"], limits["frag_pct_crit"])
    unused_bad = _linear_ratio(unused_count, limits["unused_index_count_warn"], limits["unused_index_count_crit"])

    badness = 0.55 * missing_bad + 0.35 * frag_bad + 0.10 * unused_bad
    score = _score_from_badness(badness)

    issues = []
    if missing_count > limits["missing_index_count_warn"]:
        sev = "high" if missing_count < limits["missing_index_count_crit"] else "critical"
        issues.append(_build_issue(
            "missing_indexes",
            sev,
            f"عدد الفهارس المفقودة مرتفع ({missing_count}).",
            missing_count,
            "نفّذ أهم الفهارس حسب improvement_score تدريجيًا مع قياس أثر كل تغيير."
        ))

    if frag_avg > limits["frag_pct_warn"]:
        sev = "high" if frag_avg < limits["frag_pct_crit"] else "critical"
        issues.append(_build_issue(
            "index_fragmentation",
            sev,
            f"متوسط تجزئة الفهارس مرتفع ({frag_avg:.1f}%).",
            round(frag_avg, 2),
            "نفّذ REORGANIZE أو REBUILD وفق مستوى التجزئة وحجم الصفحات."
        ))

    return score, issues, True


def _score_data_quality(snapshot: dict, limits: dict) -> Tuple[float, List[str], str, List[str], bool]:
    required = [
        "slow_queries",
        "blocking_sessions",
        "recent_deadlocks",
        "wait_stats",
        "missing_indexes",
        "index_fragmentation",
    ]

    available = 0
    missing_components = []
    for key in required:
        v = snapshot.get(key, None)
        if isinstance(v, list):
            available += 1
        else:
            missing_components.append(key)

    coverage_pct = (available / len(required)) * 100.0
    error_count = len(snapshot.get("errors", []) or [])

    coverage_bad = _linear_ratio(100.0 - coverage_pct, 10.0, 50.0)
    error_bad = _linear_ratio(error_count, 1, limits["collection_errors_crit"])
    badness = 0.7 * coverage_bad + 0.3 * error_bad

    score = _score_from_badness(badness)

    confidence = "high"
    if coverage_pct < 85 or error_count >= 1:
        confidence = "medium"
    if coverage_pct < 65 or error_count >= limits["collection_errors_crit"]:
        confidence = "low"

    reasons = []
    if missing_components:
        reasons.append(f"missing: {', '.join(missing_components)}")
    if error_count:
        reasons.append(f"collection_errors: {error_count}")

    return score, reasons, confidence, missing_components, True


def compute_health(snapshot: dict, weights: dict, limits: dict, penalties_cfg: dict) -> Dict:
    snapshot = snapshot or {}

    perf_score, perf_issues, perf_valid = _score_performance(snapshot, limits)
    block_score, block_issues, block_valid = _score_blocking(snapshot, limits)
    dead_score, dead_issues, dead_valid = _score_deadlocks(snapshot, limits)
    wait_score, wait_issues, wait_valid = _score_waits(snapshot, limits)
    index_score, index_issues, index_valid = _score_index_health(snapshot, limits)
    dq_score, dq_reasons, confidence, missing_components, dq_valid = _score_data_quality(snapshot, limits)

    components = [
        {
            "name": "performance",
            "weight": weights["performance"],
            "score": round(perf_score, 2),
            "weighted": round(perf_score * weights["performance"], 2),
            "valid": perf_valid,
        },
        {
            "name": "blocking",
            "weight": weights["blocking"],
            "score": round(block_score, 2),
            "weighted": round(block_score * weights["blocking"], 2),
            "valid": block_valid,
        },
        {
            "name": "deadlocks",
            "weight": weights["deadlocks"],
            "score": round(dead_score, 2),
            "weighted": round(dead_score * weights["deadlocks"], 2),
            "valid": dead_valid,
        },
        {
            "name": "waits",
            "weight": weights["waits"],
            "score": round(wait_score, 2),
            "weighted": round(wait_score * weights["waits"], 2),
            "valid": wait_valid,
        },
        {
            "name": "indexes",
            "weight": weights["indexes"],
            "score": round(index_score, 2),
            "weighted": round(index_score * weights["indexes"], 2),
            "valid": index_valid,
        },
        {
            "name": "data_quality",
            "weight": weights["data_quality"],
            "score": round(dq_score, 2),
            "weighted": round(dq_score * weights["data_quality"], 2),
            "valid": dq_valid,
            "reasons": dq_reasons,
        },
    ]

    pre_penalty = sum(c["weighted"] for c in components)

    deadlock_count = len(snapshot.get("recent_deadlocks", []) or [])
    blocking_count = len(snapshot.get("blocking_sessions", []) or [])
    error_count = len(snapshot.get("errors", []) or [])

    penalties = []
    if deadlock_count > 0:
        points = min(deadlock_count * penalties_cfg["deadlock_each"], penalties_cfg["deadlock_cap"])
        penalties.append({
            "name": "deadlocks",
            "points": points,
            "reason": f"{deadlock_count} deadlock(s)",
        })

    if blocking_count >= limits["blocking_count_crit"]:
        penalties.append({
            "name": "blocking_burst",
            "points": penalties_cfg["blocking_burst"],
            "reason": f"blocking sessions reached {blocking_count}",
        })

    if error_count > 0:
        points = min(error_count * penalties_cfg["collection_error_each"], penalties_cfg["collection_error_cap"])
        penalties.append({
            "name": "collection_errors",
            "points": points,
            "reason": f"{error_count} collection error(s)",
        })

    if missing_components:
        points = min(len(missing_components) * penalties_cfg["missing_component_each"], penalties_cfg["missing_component_cap"])
        penalties.append({
            "name": "missing_components",
            "points": points,
            "reason": ", ".join(missing_components),
        })

    penalty_sum = sum(p["points"] for p in penalties)
    final_score = int(round(_clamp(pre_penalty - penalty_sum, 0, 100)))

    all_issues = perf_issues + block_issues + dead_issues + wait_issues + index_issues
    severity_rank = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    all_issues.sort(key=lambda x: severity_rank.get(x.get("severity", "low"), 9))

    return {
        "health_score": final_score,
        "score_breakdown": {
            "components": components,
            "pre_penalty_score": round(pre_penalty, 2),
            "penalties": penalties,
            "penalty_sum": round(penalty_sum, 2),
            "final_score": final_score,
        },
        "data_quality": {
            "coverage_pct": round((len([c for c in components if c.get("valid")]) / len(components)) * 100.0, 1),
            "confidence": confidence,
            "missing_components": missing_components,
            "collection_errors": error_count,
            "error_list": snapshot.get("errors", []) or [],  # pass through from snapshot
        },
        "top_issues": all_issues[:6],
    }
