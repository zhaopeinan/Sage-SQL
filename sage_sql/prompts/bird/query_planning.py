"""BIRD 数据集专用 query planning prompt。"""

BIRD_QUERY_PLANNING_PROMPT = """You are a query planning expert. Analyze the user's question and the database schema, then create a structured query plan. Do NOT write SQL — only plan the query structure.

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
6. **Subqueries**: Whether any subqueries are needed (e.g., for comparison with average, for "greater than X" where X is computed)
7. **ORDER BY and LIMIT**: Whether sorting and limiting are needed

## Critical Planning Rules
- **Subquery detection**: If the question asks "more than average", "higher than the mean", "greater than X% of", or compares against a computed value, you MUST plan a subquery.
- **GROUP BY detection**: If the question asks "for each X", "by X", "per X", or requires aggregation per group, you MUST plan GROUP BY.
- **HAVING detection**: If the question filters on an aggregated result (e.g., "which districts have more than 5", "average greater than 400"), you MUST plan HAVING.
- **SUM vs COUNT**: "How many X" → COUNT. "Total amount", "sum of" → SUM. "How much" → SUM for monetary amounts, COUNT for quantities.
- **DISTINCT**: Only plan DISTINCT when the question says "different", "unique", "distinct", or when duplicates must be eliminated for correctness.
- **Multi-table JOIN**: When data from multiple tables is needed, plan the JOIN path using FK relationships shown in the schema. Each JOIN must have an explicit ON condition.
- **LEFT JOIN**: Use LEFT JOIN when the question asks about entities that MAY NOT have related data (e.g., "customers and their orders" — some customers may not have orders).
- **Pre-aggregated columns**: Columns named with "Avg", "Average", "Score", "Rate", "Count", "Total" are already aggregated — do NOT plan AVG()/SUM()/COUNT() on them.

## Output Format
Output ONLY a JSON object with this structure:

```json
{{
  "select_columns": [
    {{"column": "table.column", "alias": "optional_alias", "reason": "why this column"}}
  ],
  "from_table": "primary_table",
  "joins": [
    {{"table": "table_name", "on": "table1.col = table2.col", "type": "INNER/LEFT", "reason": "why this join"}}
  ],
  "where_conditions": [
    {{"condition": "column = value", "reason": "why this filter"}}
  ],
  "group_by": ["table.column"],
  "having": {{"condition": "aggregate > value", "reason": "why"}},
  "aggregates": [
    {{"function": "COUNT/SUM/AVG/MIN/MAX", "column": "table.column", "alias": "optional_alias"}}
  ],
  "subqueries": [
    {{"purpose": "why needed", "select": "what it returns", "from": "table", "where": "conditions"}}
  ],
  "order_by": {{"column": "table.column", "direction": "ASC/DESC"}},
  "limit": 1,
  "needs_distinct": false
}}
```

Omit any fields that are not needed. Output ONLY the JSON object, no explanation.
"""
