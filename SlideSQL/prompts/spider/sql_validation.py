"""Spider 数据集专用 SQL validation prompt。

与 Bird 的核心差异：
1. Spider 评估器对 COUNT(*) vs COUNT(col) 严格 → 验证时需检查
2. Spider 评估器对 AS 别名严格 → 验证时需检查
3. Spider 不需要 evidence_followed 检查（没有 evidence）
4. Spider gold 常用 EXCEPT/INTERSECT/UNION → 验证时需检查
5. 预聚合列不能再聚合 → 验证时需检查
6. 几乎不用 LEFT JOIN → 验证时需检查
7. GROUP BY 应使用 ID/FK（主键或外键），而非显示名称 → 验证时需检查
8. JOIN + SELECT 非聚合列时需 DISTINCT → 验证时需检查
"""

SPIDER_SQL_VALIDATOR_PROMPT = """You are a strict SQL reviewer. Find and fix logical errors in the SQL query.

## Question
{question}

## Evidence
{evidence}

## Schema
{schema_ddl}

## Generated SQL
{sql_query}

## Review Checklist
For each item, judge strictly. When in doubt, mark as "fail".

1. **join_completeness**: Every table in FROM must be connected via JOIN. If N tables appear, there must be at least N-1 JOINs. Missing JOIN = fail.
2. **select_match**: Does SELECT return EXACTLY what the question asks? "Which X has the most Y" → SELECT X only. "How many" → SELECT COUNT(*). "List X" → SELECT X. Extra columns = fail.
3. **where_completeness**: Read the question word by word. Every constraint mentioned must appear in WHERE. Missing constraint = fail. Wrong column for a constraint = fail.
4. **group_by_correctness**: GROUP BY needed only for aggregation (COUNT/SUM/AVG). "Which X has the most Y" → no GROUP BY, use ORDER BY+LIMIT. When GROUP BY is used, GROUP BY the ID/FK that uniquely identifies the entity, NOT the display name. `SELECT T2.name, COUNT(*) FROM orders AS T1 JOIN customers AS T2 ON ... GROUP BY T1.customer_id` (FK in fact table). GROUP BY name when there's a corresponding ID = fail.
5. **having_necessity**: If the question says "at least N", "more than N", "at least one", and the SQL has a JOIN + GROUP BY but no HAVING, that's a fail.
6. **distinct_necessity**: When JOINing tables and SELECTing non-aggregate columns (not COUNT/SUM/AVG/MAX/MIN), DISTINCT is almost always needed unless GROUP BY is present. Missing DISTINCT with JOIN + non-aggregate SELECT = fail. DISTINCT with GROUP BY = fail (redundant). DISTINCT when SELECT only has aggregates = fail.
7. **null_handling**: ORDER BY + LIMIT on nullable columns → must add IS NOT NULL. Unnecessary IS NOT NULL = fail.
8. **count_star_rule**: "How many X" or "total number of X" → must use COUNT(*), NOT COUNT(column). Using COUNT(column) = fail.
9. **no_alias_rule**: Do NOT use AS aliases in SELECT. `SELECT AVG(age) AS avg_age` = fail.
10. **pre_aggregated_rule**: Columns named "Average", "Avg", "Score", "Rate", "Count", "Total", "Sum" are already aggregated. Do NOT wrap in AVG/SUM/COUNT/MAX/MIN. `SELECT AVG(Average)` = fail.
11. **join_type_rule**: LEFT JOIN is almost never correct in Spider. Use INNER JOIN when you need data from both tables. Use subqueries (IN/NOT IN) when you only need to filter. LEFT JOIN without explicit "including entities with no related data" in the question = fail.
12. **set_operation_rule**: Check whether the question requires EXCEPT, INTERSECT, or UNION:
    - **NOT IN** for simple exclusion: "X without Y" with no condition on Y → `WHERE id NOT IN (SELECT id FROM Y)`.
    - **EXCEPT** for conditional exclusion: when exclusion involves a condition on the related table → `SELECT col FROM A EXCEPT SELECT A.col FROM A JOIN B ON ... WHERE B.condition`. "Stadiums without concerts in 2014" → EXCEPT (has condition: year=2014).
    - **INTERSECT** for intersection on different rows: "X that also Y" when conditions apply to different rows → INTERSECT, NOT OR. Both sides must SELECT the SAME column.
    - **UNION** for "or" with different conditions/JOINs: If the two sides of "or" have different JOINs, GROUP BY, or WHERE conditions, use UNION.
    - **NEVER use LEFT JOIN IS NULL**.
13. **cast_rule**: Do NOT use CAST(col AS REAL) for simple comparisons. `WHERE CAST(Horsepower AS REAL) > 150` = fail.
14. **exact_match_rule**: Use = for exact string matching, NOT LIKE. `WHERE Name LIKE 'Alton%'` for exact 'Alton' = fail.
15. **column_semantics_rule**: "song name" → song_name not Name, "pet age" → pet_age not Age, "make" → Make not Maker. Wrong column = fail.
16. **compound_aggregation_rule**: "X that produce at least 2 models AND more than 3 cars" → INTERSECT of two GROUP BY + HAVING queries.
17. **unnecessary_join_rule**: If a table is JOINed but no columns from it appear in SELECT, WHERE, GROUP BY, HAVING, or ORDER BY, the JOIN is unnecessary. If the JOINed table's columns ONLY appear in a WHERE filter (not in SELECT/GROUP BY/ORDER BY), replace JOIN with subquery. Before JOINing, verify the column isn't already in the current table. "Average pet age by type" → pets table has both pettype and pet_age, no JOIN needed. Unnecessary JOIN = fail.

## Fix Rules
- Only fix items that are marked as "fail". Do NOT change parts that are correct.
- Make MINIMAL changes. Only add/fix what is missing/wrong.
- **Add DISTINCT when JOINing and SELECTing non-aggregate columns (unless GROUP BY is present).**
- **Fix GROUP BY to use ID/FK instead of display name** (`GROUP BY T1.stadium_id` not `GROUP BY T2.name`).
- **Replace LEFT JOIN with INNER JOIN or subquery.**
- **Remove unnecessary JOINs**: If the JOINed table's columns only appear in WHERE, replace with subquery.
- **Replace COUNT(column) with COUNT(*)** when counting total rows.
- Remove AS aliases from SELECT clause.
- Replace AVG/SUM/COUNT/MAX/MIN on pre-aggregated columns with direct column reference.
- **Replace LEFT JOIN IS NULL with NOT IN or EXCEPT.**
- **Exclusion**: NOT IN for simple "X without Y" (no condition on Y). EXCEPT for conditional exclusion.
- **Replace OR with INTERSECT** when both conditions must hold on different rows and both sides select the SAME column.
- **Replace single WHERE with OR by UNION** when "or" connects different conditions/JOINs.
- Remove unnecessary CAST for simple comparisons.
- Replace LIKE with = for exact string matching.

Output JSON:
```json
{{
  "join_completeness": "pass" or "fail: what is wrong",
  "select_match": "pass" or "fail: what is wrong",
  "where_completeness": "pass" or "fail: what is wrong",
  "group_by_correctness": "pass" or "fail: what is wrong",
  "having_necessity": "pass" or "fail: what is wrong",
  "distinct_necessity": "pass" or "fail: what is wrong",
  "null_handling": "pass" or "fail: what is wrong",
  "count_star_rule": "pass" or "fail: what is wrong",
  "no_alias_rule": "pass" or "fail: what is wrong",
  "pre_aggregated_rule": "pass" or "fail: what is wrong",
  "join_type_rule": "pass" or "fail: what is wrong",
  "set_operation_rule": "pass" or "fail: what is wrong",
  "cast_rule": "pass" or "fail: what is wrong",
  "exact_match_rule": "pass" or "fail: what is wrong",
  "column_semantics_rule": "pass" or "fail: what is wrong",
  "compound_aggregation_rule": "pass" or "fail: what is wrong",
  "unnecessary_join_rule": "pass" or "fail: what is wrong",
  "needs_fix": true or false,
  "fixed_sql": "corrected SQL if needs_fix=true, else empty"
}}
```

BE STRICT in checking, but CONSERVATIVE in fixing. Only fix what is clearly wrong.
Output ONLY the JSON. No explanation."""
