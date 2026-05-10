"""
Memory Manager — DBA Agent Knowledge Store
==========================================
Simulates Cognee's graph-based memory using a local JSON store.
Stores: incidents, patterns, corrections, optimizations, observations.
"""

import json
import os
import uuid
from datetime import datetime
from config import MEMORY_FILE


def _load() -> dict:
    if not os.path.exists(MEMORY_FILE):
        os.makedirs(os.path.dirname(MEMORY_FILE), exist_ok=True)
        return {"memories": [], "patterns": {}, "query_fixes": {}}
    with open(MEMORY_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def _save(data: dict):
    os.makedirs(os.path.dirname(MEMORY_FILE), exist_ok=True)
    with open(MEMORY_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, default=str)


def save_memory(
    mem_type: str,
    title: str,
    content: str,
    sql_before: str = "",
    sql_after: str = "",
    tags: list = None,
) -> dict:
    """
    Save a memory entry.
    mem_type: lesson | correction | pattern | incident | observation | optimization
    """
    data = _load()
    entry = {
        "id":         str(uuid.uuid4())[:8],
        "type":       mem_type,
        "title":      title,
        "content":    content,
        "sql_before": sql_before,
        "sql_after":  sql_after,
        "tags":       tags or [],
        "created_at": datetime.utcnow().isoformat(),
        "recalled":   0,   # how many times this was referenced
    }
    data["memories"].append(entry)

    # ── Index patterns for fast retrieval ──────────────────────────────────
    if mem_type == "pattern":
        for tag in (tags or []):
            data["patterns"].setdefault(tag, []).append(entry["id"])

    if mem_type == "correction" and sql_before:
        data["query_fixes"][sql_before.strip()[:120]] = entry["id"]

    _save(data)
    return entry


def read_memories(limit: int = 50, mem_type: str = None) -> list:
    """Return memories, most recent first, optionally filtered by type."""
    data = _load()
    mems = data["memories"]
    if mem_type:
        mems = [m for m in mems if m["type"] == mem_type]
    return sorted(mems, key=lambda x: x["created_at"], reverse=True)[:limit]


def search_memories(keyword: str) -> list:
    """Full-text search across title + content."""
    data = _load()
    kw = keyword.lower()
    return [
        m for m in data["memories"]
        if kw in m["title"].lower() or kw in m["content"].lower()
    ]


def get_related_patterns(table_name: str = None, query_fragment: str = None) -> list:
    """
    Graph-style traversal: find memories related to a table or query pattern.
    Mimics Cognee's relationship lookup.
    """
    data = _load()
    results = []
    for m in data["memories"]:
        score = 0
        if table_name and table_name.lower() in m["content"].lower():
            score += 2
        if query_fragment:
            for word in query_fragment.split()[:5]:
                if len(word) > 4 and word.lower() in m["content"].lower():
                    score += 1
        if score > 0:
            results.append({**m, "_relevance": score})
    return sorted(results, key=lambda x: x["_relevance"], reverse=True)[:10]


def increment_recall(memory_id: str):
    """Track how often a memory is recalled (hot knowledge)."""
    data = _load()
    for m in data["memories"]:
        if m["id"] == memory_id:
            m["recalled"] = m.get("recalled", 0) + 1
            break
    _save(data)


def delete_memory(memory_id: str) -> bool:
    data = _load()
    before = len(data["memories"])
    data["memories"] = [m for m in data["memories"] if m["id"] != memory_id]
    _save(data)
    return len(data["memories"]) < before


def get_stats() -> dict:
    data = _load()
    mems = data["memories"]
    by_type = {}
    for m in mems:
        by_type[m["type"]] = by_type.get(m["type"], 0) + 1
    top = sorted(mems, key=lambda x: x.get("recalled", 0), reverse=True)[:5]
    return {
        "total":    len(mems),
        "by_type":  by_type,
        "patterns": len(data.get("patterns", {})),
        "fixes":    len(data.get("query_fixes", {})),
        "top_recalled": [{"id": m["id"], "title": m["title"], "recalled": m.get("recalled",0)} for m in top],
    }
