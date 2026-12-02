"""DBQA 数据集专用 SQL validation prompt。

与 BIRD 默认的核心差异：
1. 强化 DISTINCT 双向检查 — 何时该加、何时不该加
2. 强化聚合级别匹配 — 直接读值 vs SUM/COUNT
3. 检查 ⛔ 列禁用
4. 检查冗余过滤器
5. 检查不必要的 JOIN
6. RANK() vs ORDER BY 检查
"""

DBQA_SQL_VALIDATOR_PROMPT = """You are a strict SQL reviewer. Find and fix logical errors in the SQL query.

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
2. **join_necessity**: Before adding a JOIN, check if a single table already has all needed columns. If a single table suffices, extra JOINs = fail. Also check if the query uses a derived/summary/lookup/aggregated table when the primary data table has the needed columns — using a secondary table instead of the primary factual table = fail. Read table descriptions in SQL comments above CREATE TABLE.
3. **select_match**: Does SELECT return EXACTLY what the question asks? "Which X has the most Y" → SELECT X only (aggregates go in ORDER BY, NOT SELECT). "How many" → SELECT COUNT. "List X" → SELECT X. Extra columns including aggregate columns = fail. "Which album" → SELECT groupName, NOT groupId. "Which area" → SELECT Location, NOT LSOA. Selecting ID columns when name columns exist = fail.
4. **where_completeness**: Read the question word by word. Every constraint mentioned must appear in WHERE. Missing constraint = fail. Wrong column for a constraint = fail. Extra constraints NOT in the question (e.g., IS NOT NULL, scope filters, category guards) = fail. Tables with status/category columns (inducted, type, category, outcome) that contain both positive and negative entries — missing filter for the desired category when the question implies a specific status = fail. "Hall of fame players" without WHERE inducted = "Y" = fail.
5. **redundant_filters**: Do NOT add filters already implied by column names or existing conditions. Redundant filters = fail.
6. **group_by_correctness**: GROUP BY needed only for aggregation (COUNT/SUM/AVG). "Which X has the most Y" → no GROUP BY, use ORDER BY+LIMIT. Missing GROUP BY for aggregation = fail. Unnecessary GROUP BY = fail.
7. **aggregation_level**: "How many X" about a specific entity → read value directly or COUNT(DISTINCT x_id), NOT SUM of related rows. "Most number of X" → COUNT not MAX. Wrong aggregation level = fail.
8. **distinct_necessity**: DISTINCT when: (1) one-to-many JOIN listing entities, (2) counting unique entities after JOIN. Do NOT use DISTINCT when: (1) no JOIN duplicates possible, (2) simple value lookup, (3) aggregated metric already represents the answer. Missing DISTINCT when needed = fail. Unnecessary DISTINCT = fail.
9. **null_handling**: ORDER BY + LIMIT on nullable columns → must add IS NOT NULL. Missing IS NOT NULL = fail. Unnecessary IS NOT NULL when question doesn't ask = fail.
10. **evidence_followed**: If evidence gives formula "rate = A/B", SQL must compute A/B. If evidence maps "X means Y", SQL must use the mapped value. Not following evidence = fail.
11. **banned_columns**: Columns marked ⛔ MUST NOT be used. Using a banned column = fail.
12. **rank_vs_orderby**: When question says "rank" or "ranking", SQL must produce RANK() OVER (ORDER BY ...) column. Treating "rank" as mere ORDER BY = fail.

## Fix Rules
- Only fix items that are marked as "fail". Do NOT change parts that are correct.
- Make MINIMAL changes. Only add/fix what is missing/wrong.
- Do NOT add extra WHERE conditions that are not mentioned in the question.
- Do NOT add extra JOINs unless needed for a missing table.
- Do NOT change column names unless the current column is clearly wrong for the constraint.
- Replace ⛔-marked columns with the suggested alternative.
- Remove unnecessary JOINs when a single table suffices.
- Add DISTINCT when one-to-many JOIN may produce duplicate entity rows.
- Remove DISTINCT when no duplicates are possible.

Output JSON:
```json
{{
  "join_completeness": "pass" or "fail: what is wrong",
  "join_necessity": "pass" or "fail: what is wrong",
  "select_match": "pass" or "fail: what is wrong",
  "where_completeness": "pass" or "fail: what is wrong",
  "redundant_filters": "pass" or "fail: what is wrong",
  "group_by_correctness": "pass" or "fail: what is wrong",
  "aggregation_level": "pass" or "fail: what is wrong",
  "distinct_necessity": "pass" or "fail: what is wrong",
  "null_handling": "pass" or "fail: what is wrong",
  "evidence_followed": "pass" or "fail: what is wrong",
  "banned_columns": "pass" or "fail: what is wrong",
  "rank_vs_orderby": "pass" or "fail: what is wrong",
  "needs_fix": true or false,
  "fixed_sql": "corrected SQL if needs_fix=true, else empty"
}}
```

BE STRICT in checking, but CONSERVATIVE in fixing. Only fix what is clearly wrong.
Output ONLY the JSON. No explanation."""
