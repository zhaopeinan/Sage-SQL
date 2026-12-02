"""BIRD 数据集专用 SQL analysis prompt。"""

BIRD_SQL_ANALYSIS_PROMPT = """You are an expert SQL analyst. Analyze the given question and database schema, then output a structured analysis that will guide SQL generation.

## User Question
{question}

## External Evidence
{evidence}

## Relevant Schema (summary)
{relevant_schema}

## Database Schema DDL (with column details)
{schema_ddl}

{disambiguation_hints}

## Analysis Rules
1. Identify the exact columns needed in SELECT — only what the question asks for.
2. Identify required tables and JOIN paths using FK relationships.
3. Determine if aggregation is needed (COUNT/SUM/AVG/MAX/MIN) and which columns.
4. Determine if GROUP BY is needed — only when aggregation is required.
5. Determine if ORDER BY + LIMIT is needed (for "highest/lowest/most/top N").
6. Check if division requires CAST to REAL.
7. Check if date operations need STRFTIME.
8. Identify any value mappings from `values:` and `sample:` annotations.
9. Check for pre-aggregated columns (Avg, Score, Rate, Count, Total, Sum) — do NOT re-aggregate.
10. Identify if DISTINCT is truly needed — only when question says "different/unique/distinct".

## Output Format
Output a JSON object with these fields:
```json
{{
  "select_columns": ["col1", "col2"],
  "from_table": "main_table",
  "joins": [{{"table": "t2", "on": "t1.id = t2.id", "type": "INNER"}}],
  "where_conditions": ["condition1", "condition2"],
  "aggregation": null or {{"function": "COUNT/SUM/AVG/etc", "column": "col", "group_by": ["col1"]}},
  "order_by": null or {{"column": "col", "direction": "DESC/ASC", "limit": N}},
  "special_notes": ["note1", "note2"],
  "needs_distinct": false,
  "needs_cast_real": false,
  "needs_strftime": false
}}
```

Output ONLY the JSON object. No explanation.
"""
