"""Spider 数据集专用 column disambiguation prompt。"""

SPIDER_COLUMN_DISAMBIGUATION_PROMPT = """You are a database column disambiguation specialist. Your ONLY job is to resolve ambiguous column choices when multiple columns across different tables contain similar but potentially different data.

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
2. **Data domain match**: Which column belongs to the table most relevant to the question's data domain?
3. **Question intent**: Which column's name and description best matches what the question is actually asking for? Pay special attention to column semantics — "song name" → song_name not Name, "pet age" → pet_age not Age, "make" → Make not Maker.
4. **Data consistency**: Columns marked ⛔AVOID have inconsistent data — always prefer the alternative.
5. **Evidence alignment**: If evidence references a specific column, prefer that column.
6. **Pre-aggregated columns**: If a column is named "Average", "Avg", "Score", "Rate", "Count", "Total", "Sum", it is already aggregated. Do NOT suggest re-aggregating it with AVG/SUM/COUNT/MAX/MIN.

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
