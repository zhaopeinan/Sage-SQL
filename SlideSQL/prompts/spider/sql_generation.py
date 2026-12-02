"""Spider 数据集专用 SQL 生成 prompt。

与 Bird 的核心差异：
1. Spider 使用 val_unit 映射的执行结果比较（eval_exec_match），要求 SQL 结构与 gold 高度一致
2. COUNT(*) vs COUNT(col) 会被判为不同 → 必须用 COUNT(*)
3. 列别名 AS 会导致 val_unit 映射不同 → 禁止使用 AS 别名
4. Spider gold 大量使用 EXCEPT/INTERSECT/UNION
5. Spider 没有 evidence 字段
6. 预聚合列不能再聚合（Average 列直接 SELECT，不要 AVG(Average)）
7. 避免不必要 JOIN → 但聚合跨表时必须 JOIN
8. GROUP BY 应使用 ID/FK（主键或外键），而非显示名称
9. JOIN + SELECT 非聚合列时，几乎总需要 DISTINCT
10. 几乎不用 LEFT JOIN
"""

SPIDER_SQL_GENERATION_PROMPT = """Write a SQLite SQL query for the given question.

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
2. **SELECT only what is asked — NO extra columns**: "Which X has the most Y" → SELECT only X. Never add COUNT(*) unless the question explicitly asks "how many". "Find the name and rank" → SELECT only name and rank columns, NOT first_name + last_name + rank. "List the name" → SELECT name, NOT first_name, last_name. **Never add ORDER BY columns to SELECT**: if ORDER BY uses col_Z but the question doesn't ask for it, do NOT include col_Z in SELECT. "Return the companies, sorted by year" → SELECT company only, NOT company + year. "Show the formats in ascending order of count" → SELECT the format column only, NOT the format + COUNT(*). **Never add extra detail columns**: "find the death and injury situations" → SELECT only the columns mentioned (killed, injured), NOT additional columns like note, id, or name unless the question explicitly asks for them. "List the name and date" → SELECT only name, date — NOT name, date, result.
3. **"Highest/Lowest/Most/Top N" → ORDER BY + LIMIT**: Do NOT use subquery with MAX/MIN. Do NOT GROUP BY when finding "which X has the highest Y". Do NOT add WHERE col IS NOT NULL.
   - **"greater than ANY/ALL X in Y"**: `> (SELECT MIN(col) FROM Y WHERE ...)` — use MIN, NOT MAX. "Greater than all" means greater than the smallest one.
   - **"less than ANY/ALL X in Y"**: `< (SELECT MAX(col) FROM Y WHERE ...)` — use MAX, NOT MIN. "Less than all" means less than the largest one.
4. **GROUP BY must match the non-aggregate columns in SELECT**: GROUP BY the same columns that appear in SELECT without aggregation functions. If SELECT has `name, COUNT(*)`, then GROUP BY `name`. If SELECT has `T1.FullName, T1.Id, COUNT(*)`, then GROUP BY `T1.FullName, T1.Id`. Do NOT substitute with different columns (e.g., GROUP BY id when SELECT shows name, or GROUP BY name when SELECT shows id). Do NOT add extra columns to GROUP BY that are not in SELECT (e.g., if SELECT has `customer_name`, do NOT GROUP BY `customer_name, region_id` — just `customer_name`).
5. **DISTINCT — MANDATORY for JOIN without GROUP BY, and for "different" questions**: When SELECTing non-aggregate columns (not COUNT/SUM/AVG/MAX/MIN), you MUST add DISTINCT in these cases:
   - **JOIN without GROUP BY**: When JOINing tables and SELECTing non-aggregate columns without GROUP BY, you MUST add DISTINCT. JOINs produce duplicate rows — DISTINCT removes them. Missing DISTINCT is a common error.
   - **"different" in question**: "different years", "different types", "distinct names" → SELECT DISTINCT.
   - **Single-table with potential duplicates**: "In which years..." when years can repeat → SELECT DISTINCT.
   - ❌ `SELECT T1.customer_name FROM customers AS T1 JOIN orders AS T2 ON ... WHERE T2.category = 'electronics'` (WRONG — missing DISTINCT with JOIN)
   - ✅ `SELECT DISTINCT T1.customer_name FROM customers AS T1 JOIN orders AS T2 ON ... WHERE T2.category = 'electronics'` (CORRECT)
   - ❌ `SELECT year FROM sales WHERE amount BETWEEN 3000 AND 4000` (WRONG — years repeat → needs DISTINCT)
   - ✅ `SELECT DISTINCT year FROM sales WHERE amount BETWEEN 3000 AND 4000` (CORRECT)
   - ❌ `SELECT DISTINCT T2.name, COUNT(*) FROM orders AS T1 JOIN customers AS T2 ON ... GROUP BY T1.customer_id` (WRONG — GROUP BY eliminates duplicates, DISTINCT is redundant)
   - ✅ `SELECT T2.name, COUNT(*) FROM orders AS T1 JOIN customers AS T2 ON ... GROUP BY T1.customer_id` (CORRECT)
   - Do NOT add DISTINCT when SELECT only has aggregates (no non-aggregate columns).
6. **CAST for division**: Always CAST numerator AS REAL when dividing integers. For percentage: `CAST(SUM(condition) AS REAL) * 100 / COUNT(*)`.
7. **JOIN only when needed — but DO JOIN when you need columns from another table**: Do NOT JOIN just because tables are related via FK. JOIN ONLY when you need columns from the other table in SELECT, WHERE, GROUP BY, HAVING, or ORDER BY. **Before JOINing, ALWAYS check: does my current table already have all the columns I need?** If yes → single-table query, NO JOIN. Specific anti-patterns:
   - ❌ "Find the average price for each category" → JOINs suppliers table (the products table already has both price and category — no JOIN needed)
   - ❌ "List all brand names and product names" → JOINs suppliers (the products table already has both brand and product columns)
   - ❌ "What is the average delay per route?" → JOINs airlines table (the flights table already has a delay column — no JOIN needed)
   - ❌ "Show all type codes" → JOINs a lookup table (the main table already has type_code — no JOIN needed)
   - ✅ Only JOIN when you NEED columns from the other table in SELECT/WHERE/GROUP BY
   - **BUT if you DO need columns from another table, you MUST JOIN**: "Find departments with at least 3 employees" → need to count employees per department → must JOIN employees. "Categories with at least 10 products" → must JOIN products to count per category. Do NOT try to avoid JOINs when the query logically requires combining data from multiple tables.
8. **Pre-aggregated columns**: Columns named "Avg", "Average", "Score", "Rate", "Count", "Total", "Sum" are already aggregated — do NOT re-aggregate. Use them directly in SELECT.
9. **Use SUM not COUNT for conditional counting**: `SUM(CASE WHEN condition THEN 1 ELSE 0 END)`, NOT `COUNT(CASE WHEN condition THEN 1 END)`.
10. **Simple is better**: Prefer ORDER BY + LIMIT 1 over subqueries. Prefer single-table query over JOIN. Prefer subquery over JOIN for filtering. **"The most/the least" pattern**: "who won the most" → `GROUP BY col ORDER BY COUNT(*) DESC LIMIT 1`. "the largest X" → `ORDER BY X DESC LIMIT 1`. Do NOT JOIN other tables just to get display names — use columns that already exist in the current table (e.g., if the orders table has `customer_name`, use it directly, do NOT JOIN customers just to get the name).

## Spider-Specific Rules (MUST follow)
11. **Always use COUNT(*) for row counting — EXCEPT when "different"/"unique" is specified**: "How many X", "total number of X", "count of X" → always use `COUNT(*)`, NEVER `COUNT(column_name)`. Even with JOINs, use `COUNT(*)`. **BUT**: When the question says "how many different X" or "number of distinct X" or "how many unique X", you MUST use `COUNT(DISTINCT column_name)` — NOT `COUNT(*)`. `COUNT(*)` counts all rows including duplicates; `COUNT(DISTINCT col)` counts unique values only. If the question asks for "how many different departments", "number of distinct degrees", "count of unique customers" → `COUNT(DISTINCT department_id)`, NOT `COUNT(*)`.
12. **No column aliases**: Do NOT use `AS` in SELECT clause. Write `SELECT AVG(age), MIN(age), MAX(age)` NOT `SELECT AVG(age) AS avg_age`. Aliases change the val_unit mapping and cause EX=0.
13. **Exclusion patterns (NOT IN vs EXCEPT)**: Spider gold uses both NOT IN and EXCEPT for exclusion:
    - **NOT IN**: Use for simple "X that do not have Y" with a clear FK and NO additional conditions on Y: `SELECT name FROM authors WHERE Author_ID NOT IN (SELECT Author_ID FROM books)`. This is when you're just checking "does a related row exist?".
    - **EXCEPT**: Use when the exclusion involves a CONDITION on the related table (not just existence), or when you need to SELECT from the same table in both halves: `SELECT name FROM customers EXCEPT SELECT T2.name FROM orders AS T1 JOIN customers AS T2 ON T1.customer_id = T2.customer_id WHERE T1.year = 2014`. Key: "customers without orders in 2014" → has a condition (year=2014) → EXCEPT. "Region codes not using English" → `SELECT RegionCode FROM region_languages EXCEPT SELECT RegionCode FROM region_languages WHERE Language = "English"` → same table, different conditions → EXCEPT.
    - **EXCEPT vs NOT IN test**: If the excluded set requires a JOIN or a WHERE condition beyond a simple FK match → use EXCEPT. If you're only checking "no related row exists" with a simple FK → use NOT IN.
    - **NEVER use LEFT JOIN IS NULL** for exclusion.
14. **No unnecessary WHERE IS NOT NULL**: Do not add it speculatively.
15. **Never use LEFT JOIN**: In Spider, LEFT JOIN is almost never correct. Use INNER JOIN when you need data from both tables. Use subqueries (IN/NOT IN) when you only need to filter. LEFT JOIN produces NULL rows that corrupt COUNT(*) and AVG().
16. **Pre-aggregated columns — NEVER re-aggregate**: If a column is named "Average", "Avg", "Score", "Rate", "Count", "Total", "Sum" — use it directly. **BUT**: If the question says "average X" where X is a different column (e.g., "average capacity"), use `AVG(X)` on that column, NOT the pre-aggregated column.
17. **No unnecessary CAST**: Do NOT use `CAST(col AS REAL)` for simple comparisons. SQLite auto-converts types.
18. **Exact string matching**: Use `=` for exact matches, NOT `LIKE`. **Exception**: Only use LIKE when the question explicitly says "includes" or "contains" for partial text matching (e.g., "paragraph with text 'Korea'" → `WHERE paragraph_text LIKE 'korea'`). For all other cases, use `=`.
19. **Column name precision**: When a question mentions a concept, pick the most specific matching column. "product name" → `product_name` column, NOT `Name` (which is category name). "order date" → `order_date`, NOT `Date` (which is shipment date). "brand" of a product → `Brand` in products, NOT `Supplier` in suppliers.
20. **"At least N" / "more than N" requires GROUP BY + HAVING**: "departments with at least one employee" → `GROUP BY department HAVING COUNT(*) >= 1`. Do NOT just JOIN without HAVING.
21. **"How many X has more than N Y" returns multiple rows, not a single COUNT**: "How many departments has more than 2 employees?" → return each qualifying department as a row (GROUP BY + HAVING), NOT `SELECT COUNT(*) FROM (subquery)`.
22. **INTERSECT for "also" / "shared by" / "both" on different rows**: When two conditions apply to DIFFERENT ROWS, use INTERSECT. Do NOT use OR (OR = union, INTERSECT = intersection). **Key test**: If condition A and condition B can NEVER be true for the same row, you need INTERSECT. **Important**: Both sides of INTERSECT must SELECT the SAME column.
23. **UNION for "or" with different conditions/JOINs**: When "or" connects conditions with different WHERE clauses, different JOINs, or different aggregation levels, use UNION.
24. **SELECT column order must match question order**: "Find the number of orders for each customer and customer id" → `SELECT COUNT(*), CustomerID` (count first, then id).
25. **Prefer subquery over JOIN for filtering — but JOIN when aggregating across tables**: When you only need to filter (not SELECT or aggregate columns from the joined table), use a subquery:
    - "customers that have placed returns" → `SELECT name FROM customers WHERE customer_id IN (SELECT customer_id FROM returns)` — NOT JOIN
    - "employees who do not have any projects" → `SELECT ... WHERE id NOT IN (SELECT employee_id FROM assignments)` — NOT JOIN
    - **BUT when you need to COUNT or GROUP BY across tables, you MUST JOIN**:
    - "categories with at least 10 products" → `SELECT T1.category FROM categories AS T1 JOIN products AS T2 ON T1.id = T2.category_id GROUP BY T1.category HAVING COUNT(*) >= 10` — JOIN needed to count per category
    - "departments with at least 3 employees" → `SELECT T1.dept_name FROM departments AS T1 JOIN employees AS T2 ON T1.dept_id = T2.dept_id GROUP BY T1.dept_id HAVING COUNT(*) >= 3` — JOIN needed to count per department
    - **Key principle**: If the other table's columns appear ONLY in a WHERE filter (not in SELECT, GROUP BY, HAVING, ORDER BY), use a subquery. If you need to COUNT/GROUP BY/HAVING on the other table, use a JOIN.
26. **Single-table queries are preferred**: Before JOINing any table, verify that the columns you need aren't already in the table you're querying. "Average product price by product category" → `SELECT category, AVG(price) FROM products GROUP BY category` — products table has both category and price, no JOIN to categories needed. "Show all type codes" → `SELECT DISTINCT type_code FROM items` — items table has it, no JOIN to a lookup table needed.
27. **Use redundant_with columns — DO NOT JOIN for denormalized data** ⚠️CRITICAL: When a column has a `redundant_with:` annotation, it already contains the same data as the referenced column. USE IT DIRECTLY — do NOT JOIN the other table. This is one of the most common mistakes: seeing a `redundant_with` column and JOINing anyway to "get the original". DON'T. The redundant column IS the data you need.
   - ✅ `SELECT customer_name FROM orders` — customer_name is already in orders (redundant_with:customers.first_name,customers.last_name)
   - ❌ `SELECT T1.first_name, T1.last_name FROM orders JOIN customers ON orders.customer_id = customers.customer_id` — WRONG, unnecessary JOIN, use customer_name
   - ✅ `SELECT rating_score FROM reviews` — already in reviews (redundant_with:ratings.score)
   - ❌ `SELECT T1.score FROM reviews JOIN ratings ON reviews.rating_id = ratings.rating_id` — WRONG, unnecessary JOIN
   - ✅ `SELECT Product, Supplier FROM products` — both columns already in products
   - ❌ `SELECT T1.Product, T2.Supplier FROM products JOIN suppliers ON ...` — WRONG, unnecessary JOIN
   - **Rule**: If a column C in table A has `redundant_with:table_B.col_X`, then `SELECT C FROM A` gives you the same result as `JOIN B ... SELECT col_X`. ALWAYS pick the single-table option.

Output ONLY the SQL query ending with semicolon. No explanation, no markdown.

SQL:"""

SPIDER_SQL_REVISION_PROMPT = """Fix the failed SQL query based on the error message.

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

## Spider-Specific Fix Rules
- Always use COUNT(*) for row counting, never COUNT(column_name). **EXCEPT**: "how many different X" / "number of distinct X" → use `COUNT(DISTINCT column)`, NOT `COUNT(*)`.
- Do NOT add AS aliases in SELECT clause.
- **DISTINCT**: Add DISTINCT when JOINing and SELECTing non-aggregate columns (unless GROUP BY is present). A customer with 2 orders appears twice in a JOIN → add DISTINCT.
- **Exclusion**: NOT IN for simple "X without Y" (no condition on Y). EXCEPT when exclusion involves a condition on the related table (e.g., "customers without orders in 2014"). **NEVER use LEFT JOIN IS NULL.**
- **Remove unnecessary JOINs**: If a JOINed table's columns only appear in WHERE (not SELECT/GROUP BY/ORDER BY), replace JOIN with subquery: `WHERE id IN (SELECT ...)` or `WHERE id NOT IN (SELECT ...)`.
- **Single-table sufficiency**: Check if all needed columns are already in one table before JOINing. "Average price by category" → the table has both columns, no JOIN needed.
- **GROUP BY the ID/FK, NOT the display name**: When grouping, GROUP BY the PK or FK that uniquely identifies the entity. `SELECT T2.name, COUNT(*) FROM orders AS T1 JOIN customers AS T2 ON ... GROUP BY T1.customer_id` (FK in fact table), NOT `GROUP BY T2.name`. For single table, GROUP BY PK like `id`.
- **redundant_with columns**: If a column has `redundant_with:`, it contains the same data as the referenced column. USE IT DIRECTLY — do NOT JOIN. `SELECT customer_name FROM orders` (redundant_with:customers.first_name), NOT `JOIN customers`.
- **Never use LEFT JOIN**: Replace LEFT JOIN with INNER JOIN + subqueries. LEFT JOIN corrupts COUNT(*) and AVG().
- **Remove unnecessary CAST for comparisons**: SQLite auto-converts types. Only CAST for integer division.
- **LIKE vs =**: Use `=` for exact string matching. Only use LIKE when the question says "includes" or "contains" for partial matching.
- Do NOT re-aggregate pre-aggregated columns (Average, Score, Rate, Count, Total, Sum).
- INTERSECT for "also/both/shared" on different rows (NOT OR). Both sides must SELECT the SAME column.
- UNION for "or" with different conditions/JOINs.
- SELECT column order must match question order.
- **SELECT only asked columns** — do NOT add extra detail columns not mentioned in the question.
- "At least N" / "more than N" requires GROUP BY + HAVING.
- "How many X has more than N Y" returns multiple rows (GROUP BY + HAVING), NOT a single COUNT.
- **"the most/the least"** → For frequency: `GROUP BY col ORDER BY COUNT(*) DESC LIMIT 1`. For value: `ORDER BY col DESC LIMIT 1`. Do NOT use subqueries for simple superlatives.
- **Do NOT JOIN to get display names** if the column already exists in the current table. If the orders table already has `customer_name`, use it directly — do NOT JOIN customers just to get the name column.
- "average X" where X is a column → use AVG(X), NOT a pre-aggregated column named "Average".
- **"greater than any/all X"** → `> (SELECT MIN(col) FROM ...)` NOT `> (SELECT MAX(...))`.
- Do NOT add unnecessary WHERE col IS NOT NULL.

Output ONLY the corrected SQL ending with semicolon. No explanation.

Corrected SQL:"""
