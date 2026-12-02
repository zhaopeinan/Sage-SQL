"""Spider 数据集专用 schema retrieval prompt。

与 Bird 的核心差异：
1. Spider 没有 evidence 字段
2. Spider 数据库结构更简单（学术数据库），FK 关系更直接
3. Spider gold 常用 EXCEPT/INTERSECT/UNION
4. 避免不必要 JOIN → 但聚合跨表时必须 JOIN
5. 几乎不用 LEFT JOIN
"""

SPIDER_SCHEMA_RETRIEVAL_PROMPT = """Identify the relevant tables, columns, and join paths from the database schema to answer the question.

## Question
{question}

## Evidence
{evidence}

## Schema
{schema_text}

## Matching Hints (⭐EXACT MATCH tables MUST be included)
{rule_hints}

## Steps
1. Find columns directly needed: referenced in question, matched by `desc:`, `note:`, `values:` annotations.
2. Find join columns: FK→ annotations between tables. Include both sides of FK.
3. Handle redundant columns: `redundant_with:` means similar data exists elsewhere. Consistent(≡) = identical, pick either. Inconsistent(≈) = differs, pick from the table most relevant to the question.
4. ⛔AVOID columns have inconsistent data — use alternatives instead.
5. Detect set operation patterns:
   - "X without Y" with no condition on Y → need Y table for NOT IN subquery
   - "X without Y" with a condition on Y → need both tables for EXCEPT with JOIN
   - "X that also Y", "shared by A and B" on different rows → need both tables for INTERSECT
   - "X or Y" with different WHERE clauses or different JOINs → need both sides for UNION
6. Verify column semantics: pick the most specific matching column — e.g., "product name" → product_name not Name, "order date" → order_date not Date, "brand" → Brand not Supplier.
7. **Minimize JOINs — but JOIN when aggregating across tables**: If you only need to filter based on a related table (not SELECT from it), mark it as a subquery filter rather than a JOIN. Before adding a JOIN, verify the column isn't already in the current table. **BUT if you need to COUNT or GROUP BY across tables (e.g., "categories with at least 10 products"), you MUST include a JOIN path.**

## Output JSON
```json
{{
  "relevant_tables": [
    {{
      "table_name": "table_name",
      "columns": ["col1", "col2"],
      "join_columns": ["fk_col"],
      "reason": "why needed"
    }}
  ],
  "join_paths": [
    {{
      "from_table": "table_a",
      "to_table": "table_b",
      "join_condition": "table_a.fk_col = table_b.pk_col"
    }}
  ]
}}
```

## Key Rules
- `columns`: for SELECT, WHERE, GROUP BY, ORDER BY, HAVING
- `join_columns`: FK/PK for joining only
- **When in doubt, INCLUDE rather than exclude.** Missing a table is worse than including an extra one.
- Use shortest JOIN path. Direct FK → direct JOIN, no intermediate tables.
- Prefer columns from the table you're already querying to avoid extra JOINs.
- **Redundant columns**: Pay attention to `redundant_with:` annotations. If a column has `redundant_with:customers.first_name`, it means the current column already contains the same data — no JOIN needed to get the other column. When a column is redundant_with another table's column, DO NOT include that other table just to get the redundant data. Use the local column instead.
- Check `note:` and `values:` for code-to-meaning mappings (e.g., status=1 means Active).
- **GROUP BY matches SELECT**: Include in GROUP BY the same non-aggregate columns that appear in SELECT.
- **Never use LEFT JOIN** — use INNER JOIN for data from both tables, subqueries for filtering.
- **Set operations**: Include all tables needed for both sides of the set operation:
  - NOT IN: simple exclusion (no condition on Y) → need Y table for subquery
  - EXCEPT: conditional exclusion (condition on Y) → need both tables with JOIN
  - INTERSECT: intersection on different rows → need both tables
  - UNION: different conditions/JOINs → need both sides
- Output ONLY the JSON. Start with `{{`, end with `}}`. No explanation.
"""
