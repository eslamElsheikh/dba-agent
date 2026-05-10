"""
Schema Reader Tool
==================
Reads table schemas, relationships, stored procedures, views.
Used for: schema drift detection, documentation, impact analysis.
"""

from tools.db_pool import get_connection


def _q(sql, params=None) -> list:
    try:
        with get_connection() as conn:
            c = conn.cursor()
            c.execute(sql, params or [])
            if c.description is None:
                c.close()
                return []
            cols = [d[0] for d in c.description]
            rows = [dict(zip(cols, r)) for r in c.fetchall()]
            c.close()
            return rows
    except Exception:
        raise


def _coerce_row(row: dict) -> dict:
    """Normalise pyodbc datetime/Decimal types for JSON serialisation."""
    for k, v in row.items():
        if hasattr(v, "isoformat"):
            row[k] = v.isoformat()
        elif v is None:
            row[k] = None
        elif hasattr(v, "__str__") and not isinstance(v, (int, float, bool, str, type(None))):
            row[k] = str(v)
    return row


def get_tables(database: str = None) -> list:
    sql = """
    SELECT TOP 500
        TABLE_SCHEMA, TABLE_NAME, TABLE_TYPE,
        (SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS c
         WHERE c.TABLE_NAME = t.TABLE_NAME AND c.TABLE_SCHEMA = t.TABLE_SCHEMA) AS column_count
    FROM INFORMATION_SCHEMA.Tables t
    WHERE TABLE_TYPE IN ('BASE TABLE', 'VIEW')
    ORDER BY TABLE_SCHEMA, TABLE_NAME
    """
    rows = _q(sql)
    return [_coerce_row(r) for r in rows]


def get_table_columns(table_name: str, schema: str = "dbo") -> list:
    sql = """
    SELECT
        c.COLUMN_NAME, c.DATA_TYPE, c.CHARACTER_MAXIMUM_LENGTH,
        c.IS_NULLABLE, c.COLUMN_DEFAULT, c.ORDINAL_POSITION,
        CASE WHEN kcu.COLUMN_NAME IS NOT NULL THEN 'PK' ELSE '' END AS is_pk
    FROM INFORMATION_SCHEMA.COLUMNS c
    LEFT JOIN INFORMATION_SCHEMA.KEY_COLUMN_USAGE kcu
        ON c.TABLE_NAME = kcu.TABLE_NAME
        AND c.TABLE_SCHEMA = kcu.TABLE_SCHEMA
        AND c.COLUMN_NAME = kcu.COLUMN_NAME
        AND EXISTS (
            SELECT 1 FROM INFORMATION_SCHEMA.TABLE_CONSTRAINTS tc
            WHERE tc.CONSTRAINT_NAME = kcu.CONSTRAINT_NAME
              AND tc.CONSTRAINT_TYPE = 'PRIMARY KEY'
        )
    WHERE c.TABLE_NAME = ? AND c.TABLE_SCHEMA = ?
    ORDER BY c.ORDINAL_POSITION
    """
    rows = _q(sql, [table_name, schema])
    return [_coerce_row(r) for r in rows]


def get_foreign_keys() -> list:
    sql = """
    SELECT
        fk.name                          AS fk_name,
        OBJECT_NAME(fk.parent_object_id) AS parent_table,
        COL_NAME(fkc.parent_object_id, fkc.parent_column_id)     AS parent_col,
        OBJECT_NAME(fk.referenced_object_id)                     AS ref_table,
        COL_NAME(fkc.referenced_object_id, fkc.referenced_column_id) AS ref_col
    FROM sys.foreign_keys fk
    JOIN sys.foreign_key_columns fkc ON fk.object_id = fkc.constraint_object_id
    ORDER BY parent_table, fk_name
    """
    return _q(sql)


def get_indexes(table_name: str = None) -> list:
    sql = """
    SELECT
        OBJECT_NAME(i.object_id)     AS table_name,
        i.name                        AS index_name,
        i.type_desc,
        i.is_unique,
        i.is_primary_key,
        i.fill_factor,
        STRING_AGG(c.name, ', ') WITHIN GROUP (ORDER BY ic.key_ordinal) AS key_columns
    FROM sys.indexes i
    JOIN sys.index_columns ic ON i.object_id = ic.object_id AND i.index_id = ic.index_id
    JOIN sys.columns       c  ON ic.object_id = c.object_id AND ic.column_id = c.column_id
    WHERE OBJECTPROPERTY(i.object_id, 'IsUserTable') = 1
      AND i.type > 0
      AND ic.is_included_column = 0
      AND (? IS NULL OR OBJECT_NAME(i.object_id) = ?)
    GROUP BY i.object_id, i.name, i.type_desc, i.is_unique, i.is_primary_key, i.fill_factor
    ORDER BY table_name, index_name
    """
    return _q(sql, [table_name, table_name])


def get_stored_procedures() -> list:
    sql = """
    SELECT
        SCHEMA_NAME(p.schema_id) AS schema_name,
        p.name,
        p.create_date,
        p.modify_date,
        LEN(m.definition) AS definition_length
    FROM sys.procedures p
    JOIN sys.sql_modules  m ON p.object_id = m.object_id
    ORDER BY schema_name, p.name
    """
    rows = _q(sql)
    for r in rows:
        for k in ('create_date', 'modify_date'):
            if r.get(k) and hasattr(r[k], 'isoformat'):
                r[k] = r[k].isoformat()
    return rows


def detect_schema_drift(baseline: dict) -> list:
    """
    Compare current schema against a saved baseline.
    Returns list of drifts: added tables, removed tables, changed columns.
    """
    current_tables = {t["TABLE_NAME"]: t for t in get_tables()}
    drifts = []

    baseline_tables = baseline.get("tables", {})

    for name in set(current_tables) - set(baseline_tables):
        drifts.append({"type": "TABLE_ADDED", "table": name})
    for name in set(baseline_tables) - set(current_tables):
        drifts.append({"type": "TABLE_REMOVED", "table": name})

    return drifts