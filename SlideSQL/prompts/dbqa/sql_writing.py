"""DBQA 数据集专用 SQL writing prompt。

与 BIRD 默认的核心差异：
1. 强化单表优先 — JOIN 前检查是否单表已有所需列
2. 强化聚合级别匹配
3. 强化 DISTINCT 双向规则
4. RANK() 窗口函数
5. ⛔ 列禁用
6. 冗余过滤器避免
7. 复合最高级 → 嵌套子查询
"""

DBQA_SQL_WRITING_PROMPT = """You are an expert SQL writer. Write a correct SQLite SQL query based on the structured analysis below.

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
2. Before adding a JOIN, check if a single table already has all needed columns. Prefer single-table queries when possible.
3. Use the shortest join path. Direct FK → direct JOIN, no intermediate tables.
4. Use CAST(numerator AS REAL) for integer division.
5. Use STRFTIME for date operations.
6. Numeric values unquoted: `status = 1` not `status = '1'`.
7. Column order in SELECT must match the question's requested order.
8. Use backticks for column names with spaces or special characters.
9. For conditional counting, use SUM(CASE WHEN ... THEN 1 ELSE 0 END), NOT COUNT(CASE WHEN ... THEN 1 END).
10. Pre-aggregated columns (Avg, Score, Rate, Count, Total, Sum) — do NOT wrap in AVG/SUM/COUNT.
11. "Highest/Lowest/Most/Top N" → ORDER BY + LIMIT, NOT subquery with MAX/MIN. "Most popular" → GROUP BY + ORDER BY COUNT/SUM DESC + LIMIT 1. "Easiest to test" → ORDER BY frequency not value. Do NOT use MAX() for "most common" — MAX returns the largest value, not the group with the most.
12. Match values from `values:`, `sample:`, and `distinct:` annotations EXACTLY — same spelling, same case, same spacing. Do NOT paraphrase or normalize.
13. Match aggregation level to question's entity. "How many X" about a specific entity → read value directly or COUNT(DISTINCT x_id), NOT SUM. "Most number of X" → COUNT, NOT MAX.
14. DISTINCT when: (1) one-to-many JOIN listing entities, (2) counting unique entities after JOIN. Do NOT use DISTINCT when: (1) no JOIN duplicates possible, (2) simple value lookup, (3) aggregated metric already represents answer.
15. "Rank" → RANK() OVER (ORDER BY ...) column, NOT just ORDER BY.
16. Compound superlative → nested subqueries or HAVING, NOT multi-column ORDER BY.
17. Columns marked ⛔ MUST NOT be used — use the suggested alternative.
18. Do NOT add redundant filters already implied by column names or existing conditions.
19. Optional/missing related data → LEFT JOIN, not INNER JOIN.
20. Use RANK() not ROW_NUMBER() for top-N ranking to handle ties correctly.
21. SQLite does NOT support QUALIFY. To filter on window function results, wrap in a subquery.
22. **NO extra columns in SELECT** — Aggregates for ORDER BY/HAVING must NOT appear in SELECT. "Which X has most Y" → SELECT only X. The aggregate (SUM/COUNT) is for ORDER BY only, not SELECT. "Which league has higher avg salary" → SELECT league_id only.
23. **NEVER add IS NOT NULL or extra filters** — Do NOT add IS NOT NULL unless the question explicitly says "where X exists" or "that have X". Do NOT add extra AND conditions (e.g., scope guards, category guards, status filters) that the question never mentions.
24. **SELECT \* for broad queries** — "which matches/games/records/entries" without naming columns → SELECT *. Specific column names → list those columns.
25. **Choose the primary data table** — Read table descriptions (SQL comments above CREATE TABLE). Prefer the main factual table over derived/summary/betting tables. For education data, prefer the raw data table over the aggregated/target table. Do NOT JOIN to lookup/reference tables if the main table already has the column you need with usable values.
26. **Coded columns** — If `distinct:` shows numeric codes like ["1","2","3"], use those codes directly. Do NOT substitute text descriptions for coded values. If `values:` mapping exists (e.g., 1=domestic, 2=imported), use the code that maps to the question's concept.
27. **UNION for separate category totals** — When the question asks "how many X and how many Y" or "totals for X and Y respectively" as separate figures, use UNION to produce separate rows, NOT GROUP BY + CASE.
28. **SELECT name/label columns, NOT IDs** — When a table has both a name column (groupName, Name, Location, artist) and an ID column (id, groupId, OBJECTID), always SELECT the name column. "Which album" → SELECT groupName, NOT groupId. "Which entry" → SELECT groupName, NOT id. "Which area" → SELECT Location, NOT LSOA.
29. **Status/category columns need explicit filtering** — Tables with status/category columns (inducted, type, category, outcome) often contain BOTH positive and negative entries. "Hall of fame players" → WHERE inducted = "Y". Do NOT assume all rows match the desired category.

## Output Format
Output ONLY the SQL query. No explanation, no markdown, no code blocks. Just the raw SQL ending with a semicolon.

SQL:
"""
