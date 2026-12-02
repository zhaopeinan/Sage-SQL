"""BIRD 数据集专用 SQL 生成 prompt。"""

BIRD_SQL_GENERATION_PROMPT = """Write a SQLite SQL query for the given question.

## Question
{question}

## Evidence
{evidence}

## Schema Summary
{relevant_schema}

## Schema DDL
{schema_ddl}

{disambiguation_hints}

## Critical Rules
1. **Follow evidence EXACTLY**: When evidence gives a formula (e.g., "rate = A / B"), compute it as A/B. Use `note:` and `values:` annotations to map display text to DB codes.
2. **SELECT only what is asked**: "Which X has the most Y" → SELECT only X. Never add COUNT(*) unless the question explicitly asks "how many".
3. **"Highest/Lowest/Most/Top N" → ORDER BY + LIMIT**: Do NOT use subquery with MAX/MIN. Do NOT GROUP BY when finding "which X has the highest Y". Add WHERE col IS NOT NULL before ORDER BY for nullable columns.
4. **No over-grouping**: Only GROUP BY for aggregates (COUNT/SUM/AVG) when explicitly asked. "List each X" → no GROUP BY.
5. **DISTINCT rules**: Use SELECT DISTINCT when JOIN may produce duplicate rows (1:N relationships). Do NOT use COUNT(DISTINCT col) unless the question asks for "unique" or "distinct" counts — prefer COUNT(col). When counting rows after JOIN, use COUNT(table.pk_or_fk) not COUNT(DISTINCT ...).
6. **CAST for division**: Always CAST numerator AS REAL when dividing integers. For percentage: `CAST(SUM(condition) AS REAL) * 100 / COUNT(col)`.
7. **Minimal JOINs**: Only JOIN tables whose columns appear in SELECT, WHERE, GROUP BY, HAVING, or ORDER BY. If a table is only needed to connect two other tables via FK, include it. Otherwise omit it. Check "Available JOIN paths" in the schema. LEFT JOIN when entities MAY lack related data.
8. **Pre-aggregated columns**: Columns named "Avg", "Score", "Rate", "Count", "Total", "Sum" are already aggregated — do NOT re-aggregate.
9. **Use SUM not COUNT for conditional counting**: `SUM(CASE WHEN condition THEN 1 ELSE 0 END)`, NOT `COUNT(CASE WHEN condition THEN 1 END)`.
10. **Simple is better**: Prefer ORDER BY + LIMIT 1 over subqueries. Prefer single SELECT over UNION.

Output ONLY the SQL query ending with semicolon. No explanation, no markdown.

SQL:"""

BIRD_SQL_REVISION_PROMPT = """Fix the failed SQL query based on the error message.

## Question
{question}

## Evidence
{evidence}

## Schema Summary
{relevant_schema}

## Schema DDL
{schema_ddl}

## Failed SQL
{sql_query}

## Error
{execution_error}

## Fix Instructions
1. Compare the failed SQL against the schema DDL to find the issue.
2. Common errors: wrong column/table names, missing aliases, incorrect JOIN conditions, type mismatches.
3. Check `values:` annotations for display-to-DB value mappings.
4. Use backticks around column names with spaces.

Output ONLY the corrected SQL ending with semicolon. No explanation.

Corrected SQL:"""
