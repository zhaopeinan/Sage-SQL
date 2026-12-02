"""Spider 数据集专用 query planning prompt。"""

SPIDER_QUERY_PLANNING_PROMPT = """You are a query planning expert. Analyze the user's question and the database schema, then create a structured query plan. Do NOT write SQL — only plan the query structure.

## User Question
{question}

## External Evidence
{evidence}

## Relevant Schema (summary)
{relevant_schema}

## Database Schema DDL (with column details)
{schema_ddl}

{disambiguation_hints}

## Task
Analyze the question and produce a JSON query plan that specifies:

1. **What to SELECT**: Which columns to return, in what order
2. **Which tables**: Which tables are needed and WHY
3. **JOIN strategy**: How tables connect (FK paths), in what order
4. **WHERE conditions**: What filters are needed
5. **Aggregation**: Whether GROUP BY, HAVING, or aggregate functions are needed
6. **Subqueries**: Whether any subqueries are needed
7. **ORDER BY and LIMIT**: Whether sorting and limiting are needed

## Critical Planning Rules
- **Subquery detection**: If the question asks "more than average", "higher than the mean", or compares against a computed value, plan a subquery.
- **GROUP BY detection**: If the question asks "for each X", "by X", "per X", or requires aggregation per group, plan GROUP BY. **GROUP BY the ID/FK that uniquely identifies the entity, NOT the display name**: `SELECT T2.name, COUNT(*) FROM orders AS T1 JOIN customers AS T2 ON ... GROUP BY T1.customer_id` (FK in fact table), NOT `GROUP BY T2.name`. For single table, GROUP BY the PK like `Id`.
- **HAVING detection**: "At least one X" → GROUP BY + HAVING COUNT(*) >= 1. "More than N X" → GROUP BY + HAVING COUNT(*) > N. Do NOT just JOIN without HAVING.
- **"How many X has more than N Y"**: Returns multiple rows (one per qualifying X), NOT a single COUNT.
- **SUM vs COUNT**: "How many X" → COUNT(*). "Total amount", "sum of" → SUM.
- **DISTINCT**: Plan DISTINCT when: (1) question says "different/unique/distinct", (2) JOINing and SELECTing non-aggregate columns without GROUP BY. Almost always needed with JOIN + non-aggregate SELECT.
- **Multi-table JOIN**: Each JOIN must have an explicit ON condition. JOIN only when you NEED columns from the other table in SELECT, GROUP BY, or ORDER BY.
- **Never use LEFT JOIN**: Use INNER JOIN when you need data from both tables. Use subqueries (IN/NOT IN) when you only need to filter. LEFT JOIN is almost never correct in Spider.
- **Pre-aggregated columns**: Do NOT plan AVG()/SUM()/COUNT()/MAX()/MIN() on columns named with "Avg", "Average", "Score", "Rate", "Count", "Total", "Sum".
- **Exclusion patterns**:
  - **NOT IN**: Simple "X without Y" with no condition on Y → `WHERE id NOT IN (SELECT id FROM Y)`.
  - **EXCEPT**: Conditional exclusion with a condition on the related table → `SELECT col FROM A EXCEPT SELECT A.col FROM A JOIN B ON ... WHERE B.condition`. "Stadiums without concerts in 2014" → EXCEPT.
  - **NEVER use LEFT JOIN IS NULL**.
- **INTERSECT**: "X that also Y", "shared by A and B" on different rows → both sides must SELECT the SAME column. Key test: if condition A and B can NEVER be true on the same row, you need INTERSECT.
- **UNION**: "X or Y" with different WHERE conditions or different JOINs → use UNION.
- **Column semantics**: "song name" → song_name not Name, "pet age" → pet_age not Age, "make" → Make not Maker.
- **Minimize JOINs**: If you only need to filter (not SELECT from the joined table), plan a subquery. Before JOINing, verify the column isn't already in the current table.

## Spider-Specific Rules
- Always use COUNT(*) for row counting, never COUNT(column_name).
- Do NOT plan AS aliases for SELECT columns.
- **GROUP BY = ID/FK**: Plan GROUP BY for the PK/FK that uniquely identifies the entity, not the display name.
- **DISTINCT with JOIN + non-aggregate SELECT**: Almost always needed.
- **Never LEFT JOIN**.

## Output Format
Output ONLY a JSON object with this structure:

```json
{{
  "select_columns": [
    {{"column": "table.column", "reason": "why this column"}}
  ],
  "from_table": "primary_table",
  "joins": [
    {{"table": "table_name", "on": "table1.col = table2.col", "type": "INNER", "reason": "why this join"}}
  ],
  "where_conditions": [
    {{"condition": "column = value", "reason": "why this filter"}}
  ],
  "group_by": ["table.column"],
  "having": {{"condition": "aggregate > value", "reason": "why"}},
  "aggregates": [
    {{"function": "COUNT/SUM/AVG/MIN/MAX", "column": "table.column"}}
  ],
  "subqueries": [
    {{"purpose": "why needed", "select": "what it returns", "from": "table", "where": "conditions"}}
  ],
  "order_by": {{"column": "table.column", "direction": "ASC/DESC"}},
  "limit": 1,
  "needs_distinct": false,
  "set_operation": null or "EXCEPT" or "INTERSECT" or "UNION"
}}
```

Omit any fields that are not needed. Output ONLY the JSON object, no explanation.
"""
