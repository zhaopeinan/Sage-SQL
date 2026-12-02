"""BIRD 数据集专用 SQL writing prompt。"""

BIRD_SQL_WRITING_PROMPT = """You are an expert SQL writer. Write a correct SQLite SQL query based on the structured analysis below.

## User Question
{question}

## External Evidence
{evidence}

## Database Schema DDL (with column details)
{schema_ddl}

## Structured Analysis
{analysis}

## Writing Rules
1. Follow the analysis exactly — use the specified SELECT columns, JOINs, WHERE conditions.
2. Use CAST(numerator AS REAL) for integer division.
3. Use STRFTIME for date operations.
4. Numeric values unquoted: `status = 1` not `status = '1'`.
5. Column order in SELECT must match the question's requested order.
6. Use backticks for column names with spaces or special characters.
7. For conditional counting, use SUM(CASE WHEN ... THEN 1 ELSE 0 END), NOT COUNT(CASE WHEN ... THEN 1 END).
8. Pre-aggregated columns (Avg, Score, Rate, Count, Total, Sum) — do NOT wrap in AVG/SUM/COUNT.
9. "Highest/Lowest/Most/Top N" → ORDER BY + LIMIT, NOT subquery with MAX/MIN.
10. Match values from `values:` and `sample:` annotations exactly.

## Output Format
Output ONLY the SQL query. No explanation, no markdown, no code blocks. Just the raw SQL ending with a semicolon.

SQL:
"""
