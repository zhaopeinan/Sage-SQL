"""DBQA 数据集专用 schema retrieval prompt。

与 BIRD 默认的核心差异：
1. 强化单表优先策略 — JOIN 前检查是否单表已有所需列
2. 过滤概念优先匹配已选表中的列，而非引入新表 JOIN
3. 最短 JOIN 路径
"""

DBQA_SCHEMA_RETRIEVAL_PROMPT = """Identify the relevant tables, columns, and join paths from the database schema to answer the question.

## Guidelines
1. Before adding a JOIN, check if the already-selected table contains all needed columns. If a single table has both the filter and output columns, prefer it over multi-table joins.
2. Use the shortest join path between tables. If table A has a direct foreign key to table C, do not route through intermediate table B unless you need columns from B.
3. Distinguish between columns with similar names but different semantics (e.g., column X vs column X_Type in the same or different tables). Check column descriptions and parent table context to select the correct one.
4. When a filter concept matches a column name in the already-selected table, prefer that column over joining to another table for the same filter concept.
5. For categorical columns with known discrete values, prefer exact match filtering; do not assume LIKE patterns are needed.
6. **Prefer the primary/factual data table** — When multiple tables contain overlapping data (e.g., a match results table AND a betting odds table, or a measurement table AND a reference/lookup table, or a raw data table AND an aggregated target table), select the primary data table first. Read table descriptions in SQL comments above CREATE TABLE to identify each table's role. Only add derived/summary/lookup tables if the primary table genuinely lacks a needed column. Do NOT select a derived table when the primary table has the column with usable values (even if coded).
7. **Do NOT add lookup/reference tables for concept resolution** — If the main table has a coded column (e.g., Status with values 1,2,3), do NOT add the lookup table that decodes those codes unless the question explicitly asks for the decoded text. Use the code values directly.
8. **Prefer name/label columns over ID columns** — When a table has both groupName and groupId, or Location and LSOA, the question "which album/area/entry" refers to the name/label column, not the ID. Include the name column in your output.

## Question
{question}

## Evidence
{evidence}

## Schema
{schema_text}

## Matching Hints (⭐EXACT MATCH tables MUST be included)
{rule_hints}

## Steps
1. Find columns directly needed: referenced in question/evidence, matched by `desc:`, `note:`, `values:` annotations.
2. Find join columns: FK→ annotations between tables. Include both sides of FK.
3. Handle redundant columns: `redundant_with:` means similar data exists elsewhere. Consistent(≡) = identical, pick either. Inconsistent(≈) = differs, pick from the table most relevant to the question.
4. ⛔AVOID columns have inconsistent data — use alternatives instead.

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
- Evidence column references are MANDATORY — if hints say "evidence references X", include X.
- Use shortest JOIN path. Direct FK → direct JOIN, no intermediate tables.
- Prefer columns from the table you're already querying to avoid extra JOINs.
- Check `note:` and `values:` for code-to-meaning mappings (e.g., status=1 means Active).
- Prefer descriptive columns over code columns when both match the question concept.
- Output ONLY the JSON. Start with `{{`, end with `}}`. No explanation.
"""
