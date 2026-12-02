"""Spider 数据集专用 SQL analysis prompt。

与 Bird 的核心差异：
1. Spider 没有 evidence 字段
2. Spider 评估器要求 COUNT(*) 而非 COUNT(col)
3. Spider 评估器不允许 AS 别名
4. Spider gold 常用 EXCEPT/INTERSECT/UNION
5. 预聚合列不能再聚合
6. 避免过度 JOIN → 排除/否定场景优先子查询
7. GROUP BY 应使用 ID/FK（主键或外键），而非显示名称
8. JOIN + SELECT 非聚合列时需 DISTINCT
9. 几乎不用 LEFT JOIN
"""

SPIDER_SQL_ANALYSIS_PROMPT = """You are an expert SQL analyst. Analyze the given question and database schema, then output a structured analysis that will guide SQL generation.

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
1. Identify the exact columns needed in SELECT — only what the question asks for. Verify column semantics: "song name" → song_name not Name, "pet age" → pet_age not Age, "make" → Make not Maker.
2. Identify required tables. **Minimize JOINs**: only include tables whose columns appear in SELECT, WHERE, GROUP BY, HAVING, or ORDER BY. If you only need to filter based on a related table (not SELECT from it), use a subquery instead of JOIN. **Before JOINing, verify the column isn't already in the current table.** "Average pet age by pet type" → pets table has both, no JOIN needed.
3. Determine if aggregation is needed (COUNT/SUM/AVG/MAX/MIN) and which columns.
4. Determine if GROUP BY is needed — only when aggregation is required. **GROUP BY the ID/FK that uniquely identifies the entity, NOT the display name**: `SELECT T2.name, COUNT(*) FROM orders AS T1 JOIN customers AS T2 ON ... GROUP BY T1.customer_id` (FK in fact table), NOT `GROUP BY T2.name`. For single table, GROUP BY the PK like `Id`.
5. Determine if ORDER BY + LIMIT is needed (for "highest/lowest/most/top N").
6. Check if division requires CAST to REAL. Do NOT use CAST for simple comparisons.
7. Check if date operations need STRFTIME.
8. Identify any value mappings from `values:` and `sample:` annotations.
9. Check for pre-aggregated columns (Avg, Average, Score, Rate, Count, Total, Sum) — do NOT re-aggregate. Use them directly in SELECT.
10. **DISTINCT**: Set `needs_distinct` to true when: (1) question says "different/unique/distinct", (2) JOINing and SELECTing non-aggregate columns (not COUNT/SUM/AVG/MAX/MIN) without GROUP BY. Almost always true when JOIN + non-aggregate SELECT.
11. **Never use LEFT JOIN**: Use INNER JOIN when you need data from both tables. Use subqueries (IN/NOT IN) when you only need to filter.
12. **Set operations**:
    - **NOT IN**: Simple exclusion with no condition on Y → "X without Y" where you just check existence: `WHERE id NOT IN (SELECT id FROM Y)`.
    - **EXCEPT**: Conditional exclusion where the excluded set involves a condition on the related table: `SELECT col FROM A EXCEPT SELECT A.col FROM A JOIN B ON ... WHERE B.condition`. "Stadiums without concerts in 2014" → EXCEPT (condition: year=2014).
    - **INTERSECT**: "X that also Y", "shared by A and B" on different rows → both sides must SELECT the SAME column. Key test: if condition A and condition B can NEVER be true on the same row, you need INTERSECT, not OR.
    - **UNION**: "X or Y" with different WHERE clauses, different JOINs, or different aggregation levels. Key test: if the two sides have different JOINs, GROUP BY, or WHERE conditions, use UNION.
    - **NEVER use LEFT JOIN IS NULL**.
13. Use = for exact string matching, NOT LIKE, unless question implies partial matching.

## Spider-Specific Rules
14. For "how many" / "total number" / "count of" questions, always use COUNT(*) — never COUNT(column).
15. Do NOT plan AS aliases for SELECT columns.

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
  "needs_strftime": false,
  "set_operation": null or "EXCEPT" or "INTERSECT" or "UNION"
}}
```

Output ONLY the JSON object. No explanation.
"""
