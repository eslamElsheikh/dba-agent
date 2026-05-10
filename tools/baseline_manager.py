"""
Baseline Manager
================
يحفظ snapshots كـ baselines للمقارنة لاحقاً.
يُستخدم في: Query Regression Detector، Anomaly Detector.
"""

import json
import os
from datetime import datetime

BASELINES_FILE = "data/baselines.json"
MAX_BASELINES  = 10   # احتفظ بآخر 10 baselines


def _load() -> dict:
    if not os.path.exists(BASELINES_FILE):
        os.makedirs("data", exist_ok=True)
        return {"baselines": []}
    with open(BASELINES_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def _save(data: dict):
    os.makedirs("data", exist_ok=True)
    with open(BASELINES_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, default=str)


def save_baseline(snapshot: dict, label: str = None) -> dict:
    """
    حفظ snapshot كـ baseline مع label اختياري.
    مثال: save_baseline(snap, "before_deploy_v2.3")
    """
    data = _load()
    entry = {
        "id":         datetime.utcnow().strftime("%Y%m%d_%H%M%S"),
        "label":      label or f"baseline_{datetime.utcnow().strftime('%Y-%m-%d %H:%M')}",
        "saved_at":   datetime.utcnow().isoformat(),
        "snapshot":   {
            # نحتفظ بالبيانات المهمة فقط لتوفير المساحة
            "slow_queries":    snapshot.get("slow_queries", [])[:20],
            "missing_indexes": snapshot.get("missing_indexes", [])[:10],
            "wait_stats":      snapshot.get("wait_stats", [])[:15],
            "blocking_sessions": snapshot.get("blocking_sessions", []),
        },
        "summary": {
            "slow_queries_count":    len(snapshot.get("slow_queries", [])),
            "missing_indexes_count": len(snapshot.get("missing_indexes", [])),
            "blocking_count":        len(snapshot.get("blocking_sessions", [])),
            "top_wait":              (snapshot.get("wait_stats") or [{}])[0].get("wait_type", "—"),
        }
    }

    data["baselines"].insert(0, entry)
    # Keep only last MAX_BASELINES
    data["baselines"] = data["baselines"][:MAX_BASELINES]
    _save(data)
    return {"id": entry["id"], "label": entry["label"], "saved_at": entry["saved_at"]}


def get_latest_baseline() -> dict | None:
    """إرجاع أحدث baseline محفوظ."""
    data = _load()
    if not data["baselines"]:
        return None
    return data["baselines"][0]["snapshot"]


def get_baseline_by_id(baseline_id: str) -> dict | None:
    data = _load()
    for b in data["baselines"]:
        if b["id"] == baseline_id:
            return b["snapshot"]
    return None


def list_baselines() -> list:
    data = _load()
    return [
        {
            "id":       b["id"],
            "label":    b["label"],
            "saved_at": b["saved_at"],
            "summary":  b.get("summary", {}),
        }
        for b in data["baselines"]
    ]


def delete_baseline(baseline_id: str) -> bool:
    data = _load()
    before = len(data["baselines"])
    data["baselines"] = [b for b in data["baselines"] if b["id"] != baseline_id]
    _save(data)
    return len(data["baselines"]) < before
