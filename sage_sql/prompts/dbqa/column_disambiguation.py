"""DBQA 数据集专用 column disambiguation prompt。

与 BIRD 默认的核心差异：
1. 强化 JOIN minimization — 单表已有全部所需列时不要 JOIN
2. 过滤概念优先匹配已选表中的列
3. ⛔ 列禁用严格执行
"""

DBQA_COLUMN_DISAMBIGUATION_PROMPT = """You are a database column disambiguation specialist. Your ONLY job is to resolve ambiguous column choices when multiple columns across different tables contain similar but potentially different data.

## User Question
{question}

## External Evidence
{evidence}

## Schema Linking Result (from previous step)
{schema_linking_result}

## Redundant Column Groups
The following groups of columns contain semantically similar data. For each group, you must decide which specific column to use.

{redundant_groups}

## Instructions

For each redundant column group, analyze:
1. **JOIN minimization (HIGHEST PRIORITY)**: If one table already contains ALL the columns needed to answer the question (SELECT, WHERE, ORDER BY, GROUP BY), prefer columns from that table. Do NOT introduce a JOIN to another table just to get a redundant column.
2. **Filter concept matching**: When a filter concept in the question matches a column name in the already-selected table, prefer that column over joining to another table for the same filter concept.
3. **Data domain match**: Which column belongs to the table most relevant to the question's data domain?
4. **Question intent**: Which column's name and description best matches what the question is actually asking for?
5. **Data consistency**: Columns marked ⛔AVOID have inconsistent data — always prefer the alternative. Columns marked ⛔ are BANNED and MUST NOT be used.
6. **Evidence alignment**: If evidence references a specific column, prefer that column.
7. **Pre-aggregated columns**: If a column is named "Average", "Avg", "Score", "Rate", "Count", "Total", "Sum", it is already aggregated. Do NOT suggest re-aggregating it.

**IMPORTANT**: Do NOT include JOIN/FK columns in your disambiguation. These columns are used for table joins and should never be replaced.

## Output Format
Output a JSON object with this structure:

```json
{{{{
  "disambiguation": [
    {{{{
      "group": "description of the redundant group",
      "candidates": ["table1.col1", "table2.col2", ...],
      "selected": "table.col",
      "reason": "brief explanation"
    }}}}
  ]
}}}}
```

If no disambiguation is needed, output:
```json
{{{{"disambiguation": []}}}}
```

Output valid JSON only. No other text.
"""
