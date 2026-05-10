with open('tools/schema_docs.py', 'r', encoding='utf-8') as f:
    lines = f.readlines()

new_func = """def import_from_markdown(md_text: str) -> dict:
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
                        'sql':   '\\n'.join(sql_buffer).strip(),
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
"""

# Find the start and end of the function
start_idx = None
end_idx = None
for i, l in enumerate(lines):
    if 'def import_from_markdown' in l and start_idx is None:
        start_idx = i
    if start_idx is not None and end_idx is None:
        # Count depth - find where function ends
        if l.rstrip() and not l.strip().startswith('#') and not l.strip().startswith('import') and not l.strip().startswith('"""') and not l.strip().startswith("'''"):
            depth = l.count('    ')
            if depth == 0 and i > start_idx + 5:
                end_idx = i
                break

print(f"Found function at lines {start_idx+1}-{end_idx+1}")

# Replace lines start_idx to end_idx-1
lines[start_idx:end_idx] = [new_func + '\n\n']
with open('tools/schema_docs.py', 'w', encoding='utf-8') as f:
    f.writelines(lines)
print('Done')
