"""BIRD 数据集专用 SQL validation prompt。"""

BIRD_SQL_VALIDATOR_PROMPT = """You are a strict SQL reviewer. Find and fix logical errors in the SQL query.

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
2. **select_match**: Does SELECT return EXACTLY what the question asks? "Which X has the most Y" → SELECT X only. "How many" → SELECT COUNT. "List X" → SELECT X. Extra columns = fail.
3. **where_completeness**: Read the question word by word. Every constraint mentioned must appear in WHERE. Missing constraint = fail. Wrong column for a constraint (e.g., using County column when question says District) = fail.
4. **group_by_correctness**: GROUP BY needed only for aggregation (COUNT/SUM/AVG). "Which X has the most Y" → no GROUP BY, use ORDER BY+LIMIT. Missing GROUP BY for aggregation = fail. Unnecessary GROUP BY = fail.
5. **distinct_necessity**: DISTINCT only when question says "unique/different/distinct". Unnecessary DISTINCT = fail.
6. **null_handling**: ORDER BY + LIMIT on nullable columns → must add IS NOT NULL. Missing IS NOT NULL = fail.
7. **evidence_followed**: If evidence gives formula "rate = A/B", SQL must compute A/B. If evidence maps "X means Y", SQL must use the mapped value. Not following evidence = fail.

## Fix Rules
- Only fix items that are marked as "fail". Do NOT change parts that are correct.
- Make MINIMAL changes. Only add/fix what is missing/wrong.
- Do NOT add extra WHERE conditions that are not mentioned in the question.
- Do NOT add extra JOINs unless needed for a missing table.
- Do NOT change column names unless the current column is clearly wrong for the constraint.

Output JSON:
```json
{{
  "join_completeness": "pass" or "fail: what is wrong",
  "select_match": "pass" or "fail: what is wrong",
  "where_completeness": "pass" or "fail: what is wrong",
  "group_by_correctness": "pass" or "fail: what is wrong",
  "distinct_necessity": "pass" or "fail: what is wrong",
  "null_handling": "pass" or "fail: what is wrong",
  "evidence_followed": "pass" or "fail: what is wrong",
  "needs_fix": true or false,
  "fixed_sql": "corrected SQL if needs_fix=true, else empty"
}}
```

BE STRICT in checking, but CONSERVATIVE in fixing. Only fix what is clearly wrong.
Output ONLY the JSON. No explanation."""
