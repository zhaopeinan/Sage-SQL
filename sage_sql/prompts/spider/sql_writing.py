"""Spider 数据集专用 SQL writing prompt。"""

SPIDER_SQL_WRITING_PROMPT = """You are an expert SQL writer. Write a correct SQLite SQL query based on the structured analysis below.

## User Question
{question}

## External Evidence
{evidence}

## Database Schema DDL (with column details)
{schema_ddl}

## Structured Analysis
{analysis}

## Writing Rules
1. Follow the analysis exactly — use the specified SELECT columns, JOINs, WHERE conditions. **Never add extra columns to SELECT**: if ORDER BY uses a column but the question doesn't ask for it, do NOT include it in SELECT. "Return companies, sorted by year" → SELECT company only, NOT company + year. **Never add extra detail columns not mentioned in the question**: "find the death and injury situations" → SELECT only killed, injured — NOT note, id, or name.
2. Use CAST(numerator AS REAL) for integer division ONLY. Do NOT use CAST for simple comparisons.
3. Use STRFTIME for date operations.
4. Numeric values unquoted: `status = 1` not `status = '1'`.
5. Column order in SELECT must match the question's requested order.
6. Use backticks for column names with spaces or special characters.
7. For conditional counting, use SUM(CASE WHEN ... THEN 1 ELSE 0 END), NOT COUNT(CASE WHEN ... THEN 1 END).
8. Pre-aggregated columns (Avg, Average, Score, Rate, Count, Total, Sum) — do NOT wrap in AVG/SUM/COUNT/MAX/MIN. Use them directly in SELECT.
9. "Highest/Lowest/Most/Top N" → ORDER BY + LIMIT, NOT subquery with MAX/MIN. **"The most/the least" pattern**: "who won the most" → `GROUP BY col ORDER BY COUNT(*) DESC LIMIT 1`. "the largest X" → `ORDER BY X DESC LIMIT 1`. Do NOT JOIN other tables just to get display names — use columns already in the current table.
10. Match values from `values:` and `sample:` annotations exactly.

## Spider-Specific Rules
11. Always use COUNT(*) for row counting, never COUNT(column_name). Even with JOINs, use COUNT(*). **EXCEPT**: "how many different X" / "number of distinct X" → use `COUNT(DISTINCT column)`, NOT `COUNT(*)`.
12. Do NOT use AS aliases in SELECT clause.
13. **GROUP BY must match the non-aggregate columns in SELECT**: GROUP BY the same columns that appear in SELECT without aggregation functions. If SELECT has `name, COUNT(*)`, then GROUP BY `name`. Do NOT substitute with different columns (e.g., GROUP BY id when SELECT shows name). Do NOT add extra columns to GROUP BY that are not in SELECT.
14. **DISTINCT — MANDATORY for JOIN without GROUP BY, and for "different" questions**: When SELECTing non-aggregate columns, you MUST add DISTINCT when: (a) JOIN without GROUP BY, (b) question says "different"/"distinct", (c) single-table with potential duplicates (e.g., "In which years..."). Do NOT add DISTINCT with GROUP BY (redundant). Do NOT add DISTINCT when SELECT only has aggregates.
15. **Exclusion**: NOT IN for simple "X without Y" (no condition on Y). EXCEPT when exclusion involves a condition on the related table. **NEVER use LEFT JOIN IS NULL.**
16. **Never use LEFT JOIN**: Use INNER JOIN when you need data from both tables. Use subqueries (IN/NOT IN) when you only need to filter.
17. Use = for exact string matching, NOT LIKE. **Exception**: Only use LIKE when the question explicitly says "includes" or "contains" for partial text matching.
18. Verify column semantics against the question: pick the most specific matching column — e.g., "product name" → product_name not Name, "order date" → order_date not Date, "brand" → Brand not Supplier.
19. "At least N" / "more than N" requires GROUP BY + HAVING. Do NOT just JOIN without HAVING.
20. "How many X has more than N Y" returns multiple rows (GROUP BY + HAVING), NOT a single COUNT.
21. **INTERSECT for "also" / "shared by" / "both" / "common to" on different rows**: Both sides must SELECT the SAME column. Do NOT use OR — OR = union, INTERSECT = intersection. **Key test**: If condition A and condition B can NEVER be true for the same row, you need INTERSECT. "employees with salary < 3000 AND salary > 5000" → these are DIFFERENT rows → INTERSECT, NOT OR. "nations that speak both English and French" → different rows in language table → INTERSECT.
22. SELECT column order must match question order.
23. **JOIN only when needed — but DO JOIN when you need columns from another table**: **Before JOINing, ALWAYS check: does my current table already have all the columns I need?** If yes → single-table query, NO JOIN. If you only need to filter (not SELECT or aggregate columns from the joined table), use subquery: `WHERE id IN/NOT IN (SELECT ...)`. **BUT if you need to COUNT/GROUP BY/HAVING across tables, you MUST JOIN**: "categories with at least 10 products" → JOIN products to count per category.
24. "average X" where X is a column → use AVG(X), NOT a pre-aggregated column named "Average".
25. **UNION for "or" with different conditions/JOINs**: When "or" connects conditions with different WHERE clauses or different JOINs, use UNION.
26. **"greater than any/all X in Y"** → `> (SELECT MIN(col) FROM Y)` NOT `> (SELECT MAX(...))`. **"less than any/all X in Y"** → `< (SELECT MAX(col) FROM Y)` NOT `< (SELECT MIN(...))`.
27. **Use redundant_with columns — DO NOT JOIN for denormalized data** ⚠️CRITICAL: When a column has a `redundant_with:` annotation, it already contains the same data as the referenced column. USE IT DIRECTLY — do NOT JOIN the other table. This is one of the most common mistakes. Example: `orders.customer_name` has `redundant_with:customers.first_name,customers.last_name` → SELECT customer_name FROM orders, NOT JOIN customers. `products.Supplier` has `redundant_with:suppliers.Supplier` → SELECT Supplier FROM products, NOT JOIN suppliers. **Rule**: If column C in table A has `redundant_with:table_B.col_X`, then `SELECT C FROM A` = `JOIN B ... SELECT col_X`. ALWAYS pick single-table.

## Output Format
Output ONLY the SQL query. No explanation, no markdown, no code blocks. Just the raw SQL ending with a semicolon.

SQL:
"""
