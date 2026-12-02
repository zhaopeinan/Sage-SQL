"""BIRD 数据集专用 schema retrieval prompt。"""

BIRD_SCHEMA_RETRIEVAL_PROMPT = """Identify the relevant tables, columns, and join paths from the database schema to answer the question.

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
