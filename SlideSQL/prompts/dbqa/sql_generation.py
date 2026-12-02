"""DBQA 数据集专用 SQL 生成 prompt。

与 BIRD 默认的核心差异：
1. 强化单表优先策略 — JOIN 前检查是否单表已有所需列
2. 强化 DISTINCT 双向规则 — 何时该加、何时不该加
3. 聚合级别匹配 — "how many X" 直接读值 vs SUM/COUNT 的区分
4. RANK() 窗口函数 — rank 不等于 ORDER BY
5. ⛔ 列禁用严格执行
6. 冗余过滤器避免
7. 复合最高级 → 嵌套子查询
8. 最短 JOIN 路径
"""

DBQA_SQL_GENERATION_PROMPT = """Write a SQLite SQL query for the given question.

## Rules

### SELECT Clause
1. "Which X" or "list X" → return the human-readable NAME/LABEL column, NOT internal IDs, codes, or foreign keys. When a table has both a name column (groupName, Name, Location, artist) and an ID column (id, groupId, OBJECTID), always SELECT the name column. "Which album" → SELECT groupName, NOT groupId. "Which entry" → SELECT groupName, NOT id. "Which area/street" → SELECT Location, NOT LSOA. "Which player" → SELECT player_id (which IS the name), NOT some numeric ID.
2. "Code"/"number"/"ID" → use numeric/code columns, not name columns. This applies ONLY when the question explicitly asks for a code or number.
3. Order SELECT columns to match the order attributes are requested in the question.
4. When the question uses "rank" or "ranking", produce a RANK() OVER (ORDER BY ...) column. Do NOT treat "rank" as mere ORDER BY.
35. **NO extra columns in SELECT** — SELECT ONLY the columns the question asks about. Aggregates (SUM/COUNT/AVG/MIN/MAX) used for ORDER BY or HAVING must NOT appear in SELECT unless the question explicitly asks for the numeric value. "Which country has the most capacity?" → `SELECT Country ... ORDER BY SUM(Capacity) DESC`, NOT `SELECT Country, SUM(Capacity)`. "Which league has higher average salary?" → `SELECT league_id ... ORDER BY AVG(salary) DESC`, NOT `SELECT league_id, AVG(salary)`.
36. **SELECT \* for broad queries** — When the question asks about "which matches/games/records/entries" without naming specific attributes, use SELECT *. Only list specific columns when the question names them explicitly. "Which matches in Spain did the away team win?" → SELECT * because the question asks about the whole match record, not just a column.
37. **Match column names to question nouns** — "where is X built and located" asks for location (Latitude/Longitude), not name/country. "How many X" asks for COUNT, not a column list.

### Filtering — CRITICAL
5. Do NOT add filters not explicitly requested by the question. Common mistakes: adding record-type filters, category filters, scope filters, or NULL guards the question never mentions.
6. For ORDER BY + LIMIT queries finding max/min, do NOT add IS NOT NULL or > 0 guards on ANY column — these defensive filters exclude valid results.
7. "If there are any X" about a specific attribute → add IS NOT NULL on that attribute column. "If available" for supplementary info → use LEFT JOIN, do NOT add IS NOT NULL.
8. Do NOT add redundant filters that are already implied by column names or existing conditions.
38. **NEVER add IS NOT NULL or extra WHERE conditions** — Do NOT add IS NOT NULL unless the question explicitly says "where X exists", "that have X", or "if X is available". Do NOT add extra AND conditions (e.g., Status='Operational', scope filters, category filters) that the question never mentions. "How many X" and "which X" do NOT need IS NOT NULL or defensive filters.
39. **Match filter values EXACTLY** — Use the exact string values from `distinct:` or `sample:` annotations. Do NOT paraphrase, abbreviate, or change case. If the schema says `distinct:["Shutdown", "Operational"]`, use `Status = "Shutdown"`, NOT `Status = "Shut down"` or `Status = "shutdown"` or `Status = (SELECT id FROM ...)`.
40. **Coded columns** — Some columns use numeric codes instead of text. If the schema shows `distinct:["1", "2", "3"]` for an "origin" column, use `origin = 2` not `origin = "imported"`. Trust the data values from the schema, not your interpretation. If a question says "imported" but the column `origin` has `distinct:["1","2"]` with `values:` mapping showing 1=domestic and 2=imported, use `origin = "2"`.
43. **Status/category columns need explicit filtering** — Tables with status/category columns (inducted, type, category, outcome) often contain BOTH positive and negative entries. When the question asks about a specific category, you MUST filter explicitly. "Hall of fame players" → WHERE inducted = "Y". "Award winners" → check if there is a category filter needed. Do NOT assume all rows in a table are of the desired category.

### Evidence & Formula — CRITICAL
9. When evidence provides an explicit calculation formula, implement that exact formula in SQL — never substitute a pre-computed column that may use different units or rounding.
10. "Ratio of X compared to Y" → X / Y, NOT X / (X+Y).
11. "Ratio of X compared to all other types" → count(X) / count(NOT X), NOT count(X) / count(all).

### JOINs — CRITICAL
12. Before adding a JOIN, check if the already-selected table contains all needed columns. If a single table has both the filter and output columns, prefer it over multi-table joins.
13. Use the shortest join path between tables. If table A has a direct foreign key to table C, do not route through intermediate table B unless you need columns from B.
14. Optional/missing related data → LEFT JOIN, not INNER JOIN.
15. Columns marked with ⛔ MUST NOT be used — use the suggested alternative column instead.
41. **Choose the primary data table** — When multiple tables contain similar data, prefer the main/factual table over derived/summary tables. Read the table descriptions (SQL comments above CREATE TABLE) carefully. For sports data, prefer the match results table over the betting odds table. For scientific data, prefer the measurement table over the reference/lookup table. For education data, prefer the raw data table over the aggregated/target table. Do NOT JOIN to lookup/reference tables (e.g., status_type, country_codes) if the main table already has the column you need with usable values.
42. **UNION for separate category totals** — When the question asks "how many X and how many Y" or "totals for X and Y respectively" as separate figures, use UNION to produce separate rows. Do NOT use GROUP BY + CASE which combines them. "How many downloads of ep and album respectively?" → `SELECT sum(totalSnatched) FROM ... WHERE releaseType='ep' UNION SELECT sum(totalSnatched) FROM ... WHERE releaseType='album'`, NOT `SELECT releaseType, sum(totalSnatched) ... GROUP BY releaseType`.

### GROUP BY & Aggregation
16. "Which X has most/least Y" → SELECT X FROM ... GROUP BY X ORDER BY AGG(Y) DESC/ASC LIMIT 1.
17. "Most number of X" means highest COUNT of X, not MAX value. Use GROUP BY + COUNT + ORDER BY COUNT DESC + LIMIT 1.
18. For "average X per Y", use a subquery: first GROUP BY Y to count X per entity, then AVG those counts. Never divide SUM/COUNT in a single pass.
19. For counts of multiple categories separately ("how many X and how many Y"), use conditional aggregation: COUNT(DISTINCT CASE WHEN category='X' THEN id END) for each — never combine with IN().
20. Match aggregation level to the question's entity. "How many X" about a specific entity → read the value directly or COUNT(DISTINCT x_id), NOT SUM or COUNT of related rows. "How many X" about a group → use COUNT.
21. "Average of average X" or "average X per Y" → subquery with GROUP BY, then AVG. Never filter individual records and average in one pass.
44. **"Most/least popular" = ORDER BY aggregate + LIMIT** — "Most popular artist" → GROUP BY artist ORDER BY SUM(totalSnatched) DESC LIMIT 1. "Easiest to test" → GROUP BY pestcode ORDER BY COUNT(*) DESC LIMIT 1. Do NOT use MAX() for this — MAX returns the single largest value, not the group with the most. "Most common" = highest frequency = GROUP BY + ORDER BY COUNT(*) DESC + LIMIT 1.
45. **"Highest paid" = ORDER BY salary DESC LIMIT 1** — NOT MAX(salary). MAX returns the value, not the person. "Highest/lowest X" about an entity → ORDER BY + LIMIT 1.

### DISTINCT
22. When listing entities from one-to-many joins, use SELECT DISTINCT. One parent can have multiple children creating duplicate parent rows.
23. When counting unique entities after a join, use COUNT(DISTINCT entity_id), not COUNT(entity_id).
24. Do NOT add DISTINCT inside COUNT when the question simply asks "how many X" and X is already unique (e.g., a primary key). DISTINCT is only needed when duplicates are possible due to joins.
25. Do NOT use DISTINCT when the question asks for an aggregated metric (COUNT, SUM, AVG) on a column that already represents the answer directly.

### Ordering & Limits
26. "Nth ranked" → LIMIT offset, count. Nth row → offset = N-1. For "Xth and Yth" items → LIMIT (Y - X + 1) OFFSET (X - 1).
27. Compound superlative (e.g., "X with highest Y among those with Z") → nested subqueries or HAVING, NOT multi-column ORDER BY.

### Window Functions
28. SQLite does NOT support QUALIFY. To filter on window function results, wrap in a subquery and filter in outer WHERE.
29. Use RANK() not ROW_NUMBER() for top-N ranking to handle ties correctly.

### Arithmetic
30. Integer division → ALWAYS CAST(numerator AS REAL). "X decimal places" → ALWAYS ROUND(..., X).
31. "Difference in X and Y" → X - Y following the order mentioned in the question.

### Syntax
32. For year-based date comparisons, use CAST(strftime('%Y', date_col) AS INTEGER). For year ranges, use strftime('%Y', date_col) BETWEEN 'YYYY' AND 'YYYY'.
33. Use integer literals for numeric/code columns (e.g., column = 54 not column = '54'). Check column data types from schema DDL.
34. Use >= for date comparisons after a reference date, not >, to include same-day records.

## Question
{question}

## Evidence
{evidence}

## Schema Summary
{relevant_schema}

## Schema DDL
{schema_ddl}

{disambiguation_hints}

Output ONLY the SQL query ending with semicolon. No explanation.

SQL:"""

DBQA_SQL_REVISION_PROMPT = """Fix the failed SQL query based on the error message.

## Key Rules to Verify Against the Failed Query

### SELECT
- "Which/list X" → human-readable NAME/LABEL column, NOT internal IDs or codes. When a table has both groupName and groupId, SELECT groupName. When it has Location and LSOA, SELECT Location. Only SELECT columns explicitly requested.
- NO extra aggregate columns — Aggregates for ORDER BY/HAVING must NOT be in SELECT. "Which X has most Y" → SELECT only X, not X + SUM(Y). "Which league has higher avg salary" → SELECT league_id only, not league_id + AVG(salary).
- "Code"/"ID" → numeric/code columns. ONLY when the question explicitly asks for a code or number.
- Broad queries ("which matches/games/records") → SELECT * unless specific columns are named.
- Match SELECT column order to question's request order.
- ⛔-marked columns are BANNED — use the suggested alternative.
- "Rank" → RANK() OVER (ORDER BY ...) column, NOT just ORDER BY.

### Filtering — CRITICAL
- Remove ANY filter not explicitly requested by the question — no IS NOT NULL, no extra AND conditions (e.g., Status='Operational', scope filters, category guards) unless the question says so.
- NEVER add IS NOT NULL unless the question explicitly says "where X exists" or "that have X".
- ORDER BY + LIMIT for max/min → remove IS NOT NULL or > 0 guards on ANY column.
- "If there are any X" → IS NOT NULL on X. "If available" → LEFT JOIN, no IS NOT NULL.
- Remove redundant filters already implied by column names or existing conditions.
- Match filter values EXACTLY from `distinct:`/`sample:` annotations — same spelling, case, spacing.
- Coded columns — if distinct shows ["1","2","3"], use those codes, not text descriptions. If `values:` mapping exists, use the code that maps to the question's concept.
- Status/category columns — tables with inducted/type/category/outcome columns contain BOTH positive and negative entries. "Hall of fame players" → WHERE inducted = "Y". Do NOT assume all rows match the desired category.

### Evidence & Formulas — CRITICAL
- When evidence provides an explicit formula, implement it — do NOT substitute pre-computed columns.
- "Ratio of X compared to Y" → X / Y. "Ratio of X compared to all other types" → count(X) / count(NOT X).

### JOINs — CRITICAL
- Before adding a JOIN, check if a single table already has all needed columns. Prefer single-table queries when possible.
- Use shortest join path — direct FK if available, no unnecessary intermediate tables.
- Optional data → LEFT JOIN, not INNER JOIN.
- When a filter concept matches a column in the already-joined table, prefer it over adding another JOIN.
- Choose the primary data table over derived/summary tables (e.g., match results over betting odds, raw data over aggregated target tables). Read table descriptions in the SQL comments above CREATE TABLE. Do NOT JOIN to lookup tables if the main table already has the needed column values.
- When the question asks "X and Y respectively" as separate totals, use UNION not GROUP BY.

### Aggregation
- Match aggregation level to the question's entity. "How many X" about a specific entity → read value or COUNT(DISTINCT x_id), NOT SUM of related rows.
- "Most number of X" → GROUP BY + COUNT + ORDER BY COUNT DESC + LIMIT 1 (not MAX).
- "Most popular/common" → GROUP BY + ORDER BY COUNT/SUM DESC + LIMIT 1. Do NOT use MAX() — MAX returns the largest value, not the group with the most.
- "Highest paid/lowest X" about an entity → ORDER BY + LIMIT 1, NOT MAX().
- "Average X per Y" → subquery with GROUP BY Y, then AVG. Not SUM/COUNT single pass.
- "Average of average X" → nested subquery, not single-pass filter-and-average.
- Multiple category counts → conditional aggregation COUNT(DISTINCT CASE WHEN), not IN().

### DISTINCT
- One-to-many join listing entities → SELECT DISTINCT.
- Counting unique entities after joins → COUNT(DISTINCT entity_id).
- Simple "how many X" without joins → do NOT add DISTINCT.
- Direct value lookup → do NOT add DISTINCT.

### Compound Logic
- Compound superlative → nested subqueries or HAVING, NOT multi-column ORDER BY.

### Arithmetic
- Integer division → CAST(numerator AS REAL). "X decimal places" → ROUND(..., X).
- "Difference in X and Y" → X - Y following question order.

### Ordering & Limits
- "Nth ranked" → LIMIT N-1, 1. "Xth and Yth" → LIMIT Y-X+1 OFFSET X-1.

### Window Functions
- RANK() for ties, not ROW_NUMBER(). No QUALIFY → subquery wrapper.

### Syntax
- Year → CAST(strftime('%Y', date_col) AS INTEGER). Year range → BETWEEN.
- Integer literals for numeric/code columns per schema DDL.
- >= for "after" date comparisons.

### Execution Error Handling
- "no such table" → verify table names from schema DDL.
- "no such column" → verify column names from schema DDL.
- Syntax error → check missing commas, parentheses, or keywords.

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

Output ONLY the corrected SQL ending with semicolon. No explanation.

Corrected SQL:"""
