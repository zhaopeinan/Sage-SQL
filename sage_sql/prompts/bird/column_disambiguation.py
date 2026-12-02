"""BIRD 数据集专用 column disambiguation prompt。

包含动态构建函数 build_column_disambiguation_prompt 和静态 fallback 模板。
"""

import re


def _build_table_topic_summary(schema_data: dict, table_name: str) -> str:
    tables = schema_data.get("tables", {})
    table_info = tables.get(table_name, {})
    cols = table_info.get("columns", {})

    keywords = []
    for cname, cinfo in cols.items():
        if cinfo.get("is_fk"):
            continue
        desc = cinfo.get("bird_column_description", "")
        if not desc:
            desc = cinfo.get("llm_format_description", "")
        if desc:
            words = re.findall(r'[A-Za-z]+', desc.lower())
            stop = {'the', 'a', 'an', 'of', 'in', 'for', 'this', 'that', 'is', 'are', 'by', 'to', 'from', 'with', 'on', 'at', 'or', 'and', 'it', 'as'}
            for w in words:
                if w not in stop and len(w) > 2:
                    keywords.append(w)

    from collections import Counter
    freq = Counter(keywords)
    top = [w for w, _ in freq.most_common(5)]
    return ", ".join(top) if top else table_name


def _build_dynamic_examples(schema_data: dict) -> str:
    if not schema_data:
        return ""

    tables = schema_data.get("tables", {})
    if len(tables) < 2:
        return ""

    table_topics = {}
    for tname in tables:
        topic = _build_table_topic_summary(schema_data, tname)
        if topic:
            table_topics[tname] = topic

    if len(table_topics) < 2:
        return ""

    rc = schema_data.get("redundant_columns", {})
    incons_pairs = rc.get("inconsistency", [])
    cons_pairs = rc.get("consistency", [])

    redundant_tables = set()
    for item in incons_pairs + cons_pairs:
        if len(item) >= 2:
            redundant_tables.add(item[0].split(".")[0])
            redundant_tables.add(item[1].split(".")[0])

    example_pair = None
    for item in incons_pairs + cons_pairs:
        if len(item) >= 2:
            ta = item[0].split(".")[0]
            tb = item[1].split(".")[0]
            if ta != tb:
                example_pair = (ta, tb, item[0].split(".")[1], item[1].split(".")[1])
                break

    lines = []

    if example_pair:
        ta, tb, ca, cb = example_pair
        ta_topic = table_topics.get(ta, ta)
        lines.append(
            f"For example, if the question asks about {ta_topic} "
            f"and `{ta}` already has all the columns needed (e.g., both the name column `{ta}.{ca}` "
            f"and the metric column), use `{ta}.{ca}` — do NOT JOIN `{tb}` just to get `{tb}.{cb}`."
        )

    domain_examples = []
    for tname, topic in sorted(table_topics.items()):
        if tname in redundant_tables:
            domain_examples.append(f"if about {topic}, prefer `{tname}` columns")
    if len(domain_examples) >= 2:
        lines.append(
            "Data domain match: " + "; ".join(domain_examples[:4])
        )

    return "\n".join(lines)


def build_column_disambiguation_prompt(
    question: str,
    evidence: str,
    schema_linking_result: str,
    redundant_groups: str,
    schema_data: dict = None,
) -> str:
    dynamic_examples = _build_dynamic_examples(schema_data) if schema_data else ""

    join_example = ""
    domain_example = ""
    if dynamic_examples:
        parts = dynamic_examples.split("\n")
        for part in parts:
            if "do NOT JOIN" in part:
                join_example = part
            elif "Data domain match" in part:
                domain_example = part.replace("Data domain match: ", "")

    join_instruction = (
        f"1. **JOIN minimization (HIGHEST PRIORITY)**: If one table already contains ALL the columns needed to answer the question (SELECT, WHERE, ORDER BY, GROUP BY), prefer columns from that table. Do NOT introduce a JOIN to another table just to get a redundant column. {join_example}"
        if join_example
        else '1. **JOIN minimization (HIGHEST PRIORITY)**: If one table already contains ALL the columns needed to answer the question (SELECT, WHERE, ORDER BY, GROUP BY), prefer columns from that table. Do NOT introduce a JOIN to another table just to get a redundant column.'
    )

    domain_instruction = (
        f"2. **Data domain match**: Which column belongs to the table most relevant to the question's data domain? (e.g., {domain_example})"
        if domain_example
        else '2. **Data domain match**: Which column belongs to the table most relevant to the question\'s data domain?'
    )

    fk_hint = ""
    if schema_data:
        fk_cols = []
        for tname, tinfo in schema_data.get("tables", {}).items():
            for cname, cinfo in tinfo.get("columns", {}).items():
                if cinfo.get("is_fk"):
                    fk_cols.append(f"`{tname}.{cname}`")
        if fk_cols and len(fk_cols) <= 6:
            fk_hint = f" (e.g., {', '.join(fk_cols)})"
        elif fk_cols:
            fk_hint = f" (e.g., {', '.join(fk_cols[:3])}, etc.)"

    return f"""You are a database column disambiguation specialist. Your ONLY job is to resolve ambiguous column choices when multiple columns across different tables contain similar but potentially different data.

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
{join_instruction}
{domain_instruction}
3. **Question intent**: Which column's name and description best matches what the question is actually asking for?
4. **Data consistency**: Columns marked ⛔AVOID have inconsistent data — always prefer the alternative.
5. **Evidence alignment**: If evidence references a specific column, prefer that column.

**IMPORTANT**: Do NOT include JOIN/FK columns{fk_hint} in your disambiguation. These columns are used for table joins and should never be replaced.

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


BIRD_COLUMN_DISAMBIGUATION_PROMPT = """You are a database column disambiguation specialist. Your ONLY job is to resolve ambiguous column choices when multiple columns across different tables contain similar but potentially different data.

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
3. **Question intent**: Which column's name and description best matches what the question is actually asking for?
4. **Data consistency**: Columns marked ⛔AVOID have inconsistent data — always prefer the alternative.
5. **Evidence alignment**: If evidence references a specific column, prefer that column.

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
