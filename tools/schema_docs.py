"""
Schema Documentation Store
===========================
يخزّن توثيق الجداول: الوصف، الغرض، العلاقات، أمثلة الـ queries.
الـ AI بيرجع ليه تلقائياً وقت تحليل أي query أو مشكلة.
"""

import json
import os
import time
import uuid
import threading
from datetime import datetime

SCHEMA_DOCS_FILE = "data/schema_docs.json"

# In-memory cache
_docs_lock = threading.Lock()
_docs_cache = None
_docs_cache_time = 0.0
_CACHE_TTL_SEC = 1.0  # refresh cache every 1 second


# ─── Storage ──────────────────────────────────────────────────────────────────
def _load() -> dict:
    global _docs_cache, _docs_cache_time
    import time
    now = time.time()
    with _docs_lock:
        if _docs_cache is not None and (now - _docs_cache_time) < _CACHE_TTL_SEC:
            return _docs_cache

    if not os.path.exists(SCHEMA_DOCS_FILE):
        os.makedirs("data", exist_ok=True)
        data = {"tables": {}, "last_updated": None}
    else:
        with open(SCHEMA_DOCS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)

    with _docs_lock:
        _docs_cache = data
        _docs_cache_time = now
    return data


def _invalidate_cache():
    """Invalidate the in-memory cache so the next read picks up disk changes."""
    with _docs_lock:
        global _docs_cache, _docs_cache_time
        _docs_cache = None
        _docs_cache_time = 0.0


def _save(data: dict):
    os.makedirs("data", exist_ok=True)
    data["last_updated"] = datetime.utcnow().isoformat()
    with open(SCHEMA_DOCS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, default=str)
    with _docs_lock:
        global _docs_cache, _docs_cache_time
        _docs_cache = data
        _docs_cache_time = time.time()


# ─── Save Table Doc ───────────────────────────────────────────────────────────
def save_table_doc(
    table_name: str,
    description: str,
    purpose: str = "",
    business_context: str = "",
    key_columns: list = None,
    relationships: list = None,
    example_queries: list = None,
    notes: str = "",
    schema: str = "dbo",
) -> dict:
    """
    حفظ توثيق جدول واحد.

    table_name      : اسم الجدول (مثال: Orders)
    description     : وصف مختصر
    purpose         : الغرض من الجدول
    business_context: السياق التجاري
    key_columns     : [{"name": "OrderId", "desc": "Primary key", "type": "int"}]
    relationships   : [{"table": "Customers", "type": "FK", "via": "CustomerId"}]
    example_queries : [{"title": "...", "sql": "SELECT ...", "notes": "..."}]
    notes           : ملاحظات إضافية للـ DBA
    """
    data = _load()

    key = f"{schema}.{table_name}".lower()
    entry = {
        "id":               str(uuid.uuid4())[:8],
        "table_name":       table_name,
        "schema":           schema,
        "full_name":        f"{schema}.{table_name}",
        "description":      description,
        "purpose":          purpose,
        "business_context": business_context,
        "key_columns":      key_columns or [],
        "relationships":    relationships or [],
        "example_queries":  example_queries or [],
        "notes":            notes,
        "created_at":       datetime.utcnow().isoformat(),
        "updated_at":       datetime.utcnow().isoformat(),
    }

    data["tables"][key] = entry
    _save(data)
    return entry


# ─── Get Table Doc ────────────────────────────────────────────────────────────
def get_table_doc(table_name: str, schema: str = "dbo") -> dict | None:
    data = _load()
    key  = f"{schema}.{table_name}".lower()
    # Try exact match first, then name-only
    if key in data["tables"]:
        return data["tables"][key]
    for k, v in data["tables"].items():
        if v["table_name"].lower() == table_name.lower():
            return v
    return None


# ─── List All Docs ────────────────────────────────────────────────────────────
def list_table_docs() -> list:
    data = _load()
    return sorted(data["tables"].values(), key=lambda x: x["table_name"])


# ─── Search ───────────────────────────────────────────────────────────────────
def search_docs(keyword: str) -> list:
    kw   = keyword.lower()
    data = _load()
    results = []
    for doc in data["tables"].values():
        score = 0
        if kw in doc["table_name"].lower():          score += 5
        if kw in doc.get("description", "").lower(): score += 3
        if kw in doc.get("purpose", "").lower():     score += 2
        if kw in doc.get("business_context","").lower(): score += 2
        for col in doc.get("key_columns", []):
            if kw in col.get("name","").lower() or kw in col.get("desc","").lower():
                score += 1
        if score > 0:
            results.append({**doc, "_score": score})
    return sorted(results, key=lambda x: x["_score"], reverse=True)


# ─── Get Related Tables (graph traversal) ─────────────────────────────────────
def get_related_tables(table_name: str) -> list:
    """إيجاد الجداول المرتبطة عن طريق الـ FK relationships."""
    data   = _load()
    target = table_name.lower()
    result = []
    for doc in data["tables"].values():
        for rel in doc.get("relationships", []):
            if rel.get("table", "").lower() == target or doc["table_name"].lower() == target:
                result.append({
                    "from_table": doc["table_name"],
                    "to_table":   rel.get("table"),
                    "type":       rel.get("type"),
                    "via":        rel.get("via"),
                })
    return result


# ─── Build AI Context String ──────────────────────────────────────────────────
def build_ai_context(table_names: list = None, query: str = None) -> str:
    """
    بيبني سياق من التوثيق المحفوظ يُرسَل للـ AI.
    لو مفيش table_names محددة، يبحث في كل الجداول.
    """
    data = _load()
    docs = list(data["tables"].values())

    if not docs:
        return ""

    # فلترة بالجداول المذكورة في الـ query
    if query:
        relevant = []
        q_upper  = query.upper()
        for doc in docs:
            if doc["table_name"].upper() in q_upper or doc["full_name"].upper() in q_upper:
                relevant.append(doc)
        if relevant:
            docs = relevant

    if table_names:
        docs = [d for d in docs if d["table_name"].lower() in [t.lower() for t in table_names]]

    if not docs:
        return ""

    lines = ["## 📚 Business Context & Table Documentation\n"]

    for doc in docs[:10]:  # max 10 tables في الـ context
        lines.append(f"### {doc['full_name']}")
        if doc.get("description"):
            lines.append(f"**Description:** {doc['description']}")
        if doc.get("purpose"):
            lines.append(f"**Purpose:** {doc['purpose']}")
        if doc.get("business_context"):
            lines.append(f"**Business Context:** {doc['business_context']}")

        if doc.get("key_columns"):
            lines.append("**Key Columns:**")
            for col in doc["key_columns"][:8]:
                lines.append(f"  - `{col.get('name','')}` ({col.get('type','')}) — {col.get('desc','')}")

        if doc.get("relationships"):
            lines.append("**Relationships:**")
            for rel in doc["relationships"][:5]:
                lines.append(f"  - {rel.get('type','FK')} → {rel.get('table','')} via `{rel.get('via','')}`")

        if doc.get("example_queries"):
            lines.append("**Example Queries:**")
            for ex in doc["example_queries"][:2]:
                lines.append(f"  - {ex.get('title','')}")
                if ex.get("sql"):
                    lines.append(f"    ```sql\n    {ex['sql'][:200]}\n    ```")

        if doc.get("notes"):
            lines.append(f"**DBA Notes:** {doc['notes']}")

        lines.append("")

    return "\n".join(lines)


# ─── Import from Markdown ─────────────────────────────────────────────────────
def import_from_markdown(md_text: str) -> dict:
    import re
    tables_saved = 0
    errors      = []
    current     = None
    in_sql_block = False
    sql_buffer  = []
    ex_title    = ''

    for line in md_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue

        # SQL code block
        if stripped.startswith('```'):
            if in_sql_block:
                in_sql_block = False
                if current and sql_buffer:
                    current['example_queries'].append({
                        'title': ex_title or f"Example {len(current['example_queries'])+1}",
                        'sql':   '\n'.join(sql_buffer).strip(),
                        'notes': '',
                    })
                sql_buffer = []
                ex_title    = ''
            else:
                in_sql_block = True
                sql_buffer   = []
            continue
        if in_sql_block:
            sql_buffer.append(line)
            continue

        # Skip non-table ## sections (OVERVIEW, RELATIONSHIPS, KEY BUSINESS, etc.)
        if stripped.startswith('## ') or stripped.startswith('### '):
            after_hash = stripped.lstrip('#').lstrip()
            skip_keywords = ['OVERVIEW', 'DATABASE', 'SCHEMA', 'RELATIONSHIP', 'KEY BUSINESS',
                            'COMMON JOIN', 'FORMAT:', 'LANGUAGE:', 'TABLES', 'COLUMNS', 'NOTE:']
            if any(after_hash.upper().startswith(k) for k in skip_keywords):
                current = None
                continue

        # New table section: ## TableName, ## N. TableName, ### N. TableName
        # Also matches: ### 1. STATIONS -- description
        tm = re.match(r'^#{1,3}\s+(?:(?:\d+\.)?\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*(?:[\s\-—].*)?$', stripped)
        if tm:
            if current:
                try:
                    save_table_doc(**current)
                    tables_saved += 1
                except Exception as e:
                    errors.append(str(e))
            table_name = tm.group(1).upper()
            # Skip clearly non-table names
            skip_names = {'OVERVIEW', 'DATABASE', 'SCHEMA', 'AGENT', 'MEMORY', 'DOCUMENT', 'FORMAT', 'TABLES', 'COLUMNS'}
            if table_name in skip_names:
                current = None
                continue
            current = {
                'table_name':       table_name,
                'schema':           'dbo',
                'description':      '',
                'purpose':          '',
                'business_context': '',
                'key_columns':      [],
                'relationships':    [],
                'example_queries':  [],
                'notes':            '',
            }
            continue

        if not current:
            continue

        lc = stripped.lower()

        # Description fields
        if lc.startswith('description:'):
            current['description'] = stripped.split(':', 1)[1].strip()
        elif lc.startswith('purpose:'):
            current['purpose'] = stripped.split(':', 1)[1].strip()
        elif lc.startswith('business context:') or lc.startswith('context:'):
            current['business_context'] = stripped.split(':', 1)[1].strip()
        elif lc.startswith('notes:') or lc.startswith('dba notes:'):
            current['notes'] = stripped.split(':', 1)[1].strip()
        elif stripped.startswith('> '):
            txt = stripped[2:].strip()
            if txt and not current['description']:
                current['description'] = txt

        # List format column: - ColName (type): description
        elif re.match(r'^[-*]\s+\w', stripped) and ':' in stripped:
            col_m = re.match(r'^[-*]\s+(\w+)\s*(?:\(([^)]*\))?\s*:?\s*(.*)', stripped)
            if col_m:
                current['key_columns'].append({
                    'name': col_m.group(1),
                    'type': col_m.group(2) or '',
                    'desc': col_m.group(3) or '',
                })

        # Markdown table row: | Column | Type | Key | Description |
        elif stripped.startswith('|') and stripped.endswith('|'):
            if '---' in stripped or stripped.count('|') == 2:
                continue
            cols = [c.strip() for c in stripped[1:-1].split('|')]
            if len(cols) >= 2 and cols[0] not in ('Column', 'KEY', '---', 'TYPE'):
                col_name = cols[0]
                col_type = cols[1] if len(cols) > 1 else ''
                col_key  = cols[2] if len(cols) > 2 else ''
                col_desc = cols[3] if len(cols) > 3 else (cols[2] if len(cols) == 3 else '')
                # Clean key prefix
                col_key = re.sub(r'^FK[—\->]*|^PK,?\s*|^—\s*', '', col_key).strip()
                desc = (col_key + ' ' + col_desc).strip() if col_key else col_desc
                current['key_columns'].append({
                    'name': col_name,
                    'type': col_type,
                    'desc': desc,
                })

        # Pipe-separated row without outer pipes: CUSTKEY | int | PK | notes
        elif re.match(r'^[A-Za-z_]\w*\|', stripped) and '|' in stripped:
            cols = [c.strip() for c in stripped.split('|')]
            if len(cols) >= 2 and cols[0]:
                col_key  = cols[2] if len(cols) > 2 else ''
                col_desc = cols[3] if len(cols) > 3 else ''
                col_key  = re.sub(r'^FK[—\->]*|^PK,?\s*|^—\s*', '', col_key).strip()
                desc = (col_key + ' ' + col_desc).strip() if col_key else col_desc
                current['key_columns'].append({
                    'name': cols[0],
                    'type': cols[1] if len(cols) > 1 else '',
                    'desc': desc,
                })

        # Relationship
        elif stripped.startswith('->') or (stripped.startswith('<') and 'FK' in stripped.upper()):
            rel_m = re.search(r'(\w+)\s+(?:via|through|on)\s+(\w+)', stripped, re.IGNORECASE)
            if rel_m:
                current['relationships'].append({
                    'table': rel_m.group(1),
                    'type':  'FK',
                    'via':   rel_m.group(2),
                })

        # Example title
        elif re.match(r'^#{3,4}\s+', stripped):
            ex_title = re.sub(r'^#{3,4}\s+', '', stripped).replace(':', '').strip()

    if current:
        try:
            save_table_doc(**current)
            tables_saved += 1
        except Exception as e:
            errors.append(str(e))

    return {'imported': tables_saved, 'errors': errors}


def delete_table_doc(table_name: str, schema: str = "dbo") -> bool:
    data = _load()
    key  = f"{schema}.{table_name}".lower()
    if key in data["tables"]:
        del data["tables"][key]
        _save(data)
        return True
    # Try name-only
    for k in list(data["tables"].keys()):
        if data["tables"][k]["table_name"].lower() == table_name.lower():
            del data["tables"][k]
            _save(data)
            return True
    return False


# ─── Stats ────────────────────────────────────────────────────────────────────
def get_docs_stats() -> dict:
    data  = _load()
    docs  = list(data["tables"].values())
    total_examples = sum(len(d.get("example_queries", [])) for d in docs)
    total_cols     = sum(len(d.get("key_columns", []))     for d in docs)
    return {
        "total_tables":       len(docs),
        "total_examples":     total_examples,
        "total_columns_docs": total_cols,
        "last_updated":       data.get("last_updated"),
        "tables":             [d["table_name"] for d in docs],
    }
