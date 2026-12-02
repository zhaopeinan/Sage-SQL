# Schema Retriever — Schema检索与表列识别

## 1. 节点概述

| 属性 | 说明 |
|------|------|
| 节点名称 | `schema_retriever` |
| 是否调用LLM | ✅ 是（DeepSeek-V3.1, T=0） |
| 代码位置 | `sage_sql/agents/schema_retriever.py` |
| Prompt位置 | `sage_sql/prompts/loader.py` → 根据 `dataset_key` 选择 |
| 输入 | `question`, `evidence`, `db_id`, `dataset_key` |
| 输出 | `relevant_schema`, `raw_schema`, `llm_io_records` |

**核心职责**：从数据库的完整Schema中，识别出回答用户问题所需的相关表、列和JOIN路径。这是整个Pipeline的第一个节点，其质量直接决定后续所有步骤的效果。

## 2. 处理流程

```
输入: question, evidence, db_id
  │
  ├─ 1. 加载增强Schema元数据
  │     └─ load_enhanced_schema(db_id) → schema_data
  │
  ├─ 2. Schema Linking（关键词匹配）
  │     ├─ compute_schema_linking(question, schema_data)
  │     └─ 匹配结果: table_matches, column_matches
  │
  ├─ 3. Cell Value Linking（值匹配）
  │     ├─ compute_cell_value_linking(question, schema_data, db_path)
  │     └─ 匹配结果: cell_matches
  │
  ├─ 4. Evidence Linking（证据解析）
  │     ├─ compute_schema_linking(evidence, schema_data)
  │     ├─ compute_evidence_linking(evidence, schema_data)
  │     └─ 匹配结果: column_refs, avoid_columns
  │
  ├─ 5. FK扩展 + 桥梁表检测
  │     ├─ _expand_with_fk(matched_tables, matched_columns, schema_data)
  │     └─ _find_bridge_tables(expanded_tables, schema_data)
  │
  ├─ 6. 构建规则提示（Rule Hints）
  │     └─ _format_rule_hints(...)
  │
  ├─ 7. 构建过滤后的Schema文本
  │     └─ _build_filtered_schema(schema_data, expanded_tables, expanded_columns)
  │
  ├─ 8. LLM调用（Schema Linking）
  │     ├─ prompt_tokens ≤ 8000 → 单次调用
  │     └─ prompt_tokens > 8000 → 滑动窗口多轮调用
  │
  ├─ 9. 安全网（Safety Net）
  │     └─ 补回LLM漏选的expanded_tables
  │
  └─ 10. 记录LLM I/O日志
        └─ 输出: relevant_schema, raw_schema, llm_io_records
```

## 3. 各步骤详解

### 3.1 加载增强Schema元数据

```python
schema_data = load_enhanced_schema(db_id)
```

从 `benchmark/dev/dev_ddl/{db_id}.json` 加载预处理的增强Schema数据。该数据由 `metadata_enhance/` 下的9步流水线生成，包含：

- **表结构**：表名、列名、类型、PK/FK关系
- **BIRD元数据**：`bird_column_description`（列描述）、`bird_value_description`（值描述）、`bird_value_mapping`（值映射）
- **LLM增强数据**：`llm_format_description`（格式描述）、`llm_column_category`（列分类）
- **统计信息**：`distinct_values`（唯一值）、`sample_values`（样本值）、`data_range`（数据范围）、`distribution`（分布）
- **关系信息**：`cardinality_relationships`（基数关系）、`redundant_columns`（冗余列）

### 3.2 Schema Linking — 关键词匹配

```python
schema_linking = compute_schema_linking(question, schema_data)
```

**目标**：通过N-gram匹配，找出问题中提到的表名和列名。

**处理过程**：

1. **分词**：将问题转为小写，提取字母数字token，去除停用词和标点
   ```python
   def _tokenize(text: str) -> list[str]:
       text = text.lower()
       tokens = re.findall(r"[a-z0-9_]+", text)
       return [t for t in tokens if t not in STOPWORDS and t not in PUNKS and len(t) > 1]
   ```

2. **标识符拆分**：将表名/列名拆分为有意义的词组
   - 下划线分隔：`school_name` → `["school", "name"]`
   - 驼峰分隔：`AvgScrMath` → `["Avg", "Scr", "Math"]`
   - 纯字母数字：`NumGE1500` → `["Num", "GE", "1500"]`

3. **N-gram匹配**：从5-gram到1-gram逐级匹配
   - **exact**：n-gram完全等于标识符（如 `"county"` 匹配 `county` 列）
   - **partial**：n-gram包含于标识符或标识符包含于n-gram

4. **匹配来源**：不仅匹配列名本身，还匹配：
   - `bird_column_name`（BIRD提供的列别名）
   - `bird_column_description`（列描述中的关键词）
   - `llm_format_description`（格式描述中的关键词）

**输出示例**：
```python
{
    "table_matches": {"schools": "exact", "satscores": "partial"},
    "column_matches": {"schools.County": "exact", "satscores.AvgScrMath": "partial"}
}
```

### 3.3 Cell Value Linking — 值匹配

```python
cell_value_linking = compute_cell_value_linking(question, schema_data, db_path)
```

**目标**：找出问题中提到的具体值（如 "Fresno"、"DOC=31"），映射到数据库中的具体列。

**匹配策略**：

1. **Value Mapping匹配**：利用 `bird_value_mapping` 字典
   - 问题提到 "State Special Schools" → 映射到 `DOC = 31`

2. **Value Description匹配**：解析 `bird_value_description` 中的值映射
   - 格式如 `"• 00 - County Office of Education"` → 解析为 `(00, County Office of Education)`

3. **Distinct Value精确匹配**：对唯一值≤50的列，直接在distinct_values中查找
   - 问题提到 "Fresno" → 匹配到 `schools.County` 列

5. **数值匹配**：问题中的数字匹配到INTEGER/REAL列

6. **语义缩写映射**：问题中的完整词映射到数据库中的缩写值
   - 例如 "female" → `F`/`f`，"male" → `M`/`m`
   - 在 distinct_values 中查找缩写值确认匹配

7. **专有名词DB查询**：对大写开头的词组（如 "Contra Costa"），查询数据库确认所属列
   - 执行 `SELECT COUNT(*) FROM table WHERE col = 'Contra Costa'`
   - 区分唯一匹配（`db_lookup`）和歧义匹配（`db_lookup_ambiguous`）

**输出示例**：
```python
{
    "schools.DOC": {
        "match_type": "value_mapping",
        "matched_value": "State Special Schools",
        "db_value": "31"
    },
    "schools.County": {
        "match_type": "db_lookup",
        "matched_value": "Fresno",
        "db_value": "Fresno",
        "match_count": 5
    }
}
```

### 3.4 Evidence Linking — 证据解析

```python
ev_linking = compute_schema_linking(evidence, schema_data)
ev_col_refs = compute_evidence_linking(evidence, schema_data)
```

**目标**：从外部证据（Evidence）中提取列引用和值映射。

**解析能力**：

1. **反引号列名**：`` `Free Meal Count (K-12)` `` → 匹配到对应列
2. **等号映射**：`` `Charter School (Y/N)` = 1 `` → 列名 + DB值
3. **refers_to模式**：`"State Special Schools refers to DOC = 31"` → 概念到列值的映射
4. **means模式**：`"Grades 1 through 12 means K-12"` → 概念解释
5. **地理实体**：`"Fresno is a name of county"` → 匹配到county列
6. **离群列检测**：如果evidence中的实体指向一个与其他表数据不一致的列，标记为AVOID

**输出示例**：
```python
{
    "column_refs": {
        "frpm.`Charter School (Y/N)`": {"evidence_text": "Charter School (Y/N)", "db_value": "1"},
        "schools.County": {"evidence_text": "'Fresno' is a county", "db_value": "Fresno"}
    },
    "avoid_columns": [
        {"column": "frpm.County", "reason": "'Fresno' is a county, but frpm.County has INCONSISTENT data"}
    ]
}
```

### 3.5 FK扩展 + 桥梁表检测

```python
expanded_tables, expanded_columns = _expand_with_fk(matched_tables, matched_columns, schema_data)
bridge_tables = _find_bridge_tables(expanded_tables, schema_data)
```

**FK扩展**：如果匹配到的列是FK列，自动将其引用的目标表也加入相关表集合。同时，如果某个相关表被其他相关表的FK引用，也将其加入。

**桥梁表检测**：如果两个相关表之间没有直接的FK关系，但在Schema中存在一个中间表可以连接它们，则自动将该中间表加入。

```
例如: schools ←→ frpm 没有直接FK
但:   schools ← CDSCode → satscores ← cds → frpm
则:   satscores 被检测为桥梁表
```

### 3.6 构建规则提示（Rule Hints）

```python
rule_hints = _format_rule_hints(schema_linking, cell_value_linking, schema_data, ev_col_refs)
```

将所有规则匹配结果格式化为文本提示，注入到LLM的prompt中。包含：

- **Table keyword matches**：表名关键词匹配（⭐标记EXACT MATCH）
- **Column keyword matches**：列名关键词匹配
- **Exact column match summary**：按表统计精确匹配数
- **Cell value matches**：值匹配结果（含DB值和样本值提示）
- **Evidence column references**：证据中引用的列（标记为MUST use）
- **⚠️ AVOID columns**：需要避免的离群列

### 3.7 构建过滤后的Schema文本

```python
schema_text = _build_filtered_schema(schema_data, expanded_tables, expanded_columns, ev_col_refs)
```

只输出expanded_tables中的表，且只输出expanded_columns中的列 + PK/FK列。每列附带丰富的注释：

- `PK` / `FK→table.col`：主键/外键标注
- `desc:`：列描述
- `note:`：值描述
- `values:`：值映射字典
- `sample:`：样本值
- `range[min=X, max=Y]`：数据范围
- `redundant_with:`：冗余列标注
- `⚠️INCONSISTENT with`：不一致冗余列警告
- `⛔AVOID:`：离群列标记
- `📌EVIDENCE-REF:`：证据引用标记
- `[join-only]`：仅用于JOIN的列

### 3.8 LLM调用

**Prompt模板**：通过 `get_prompt("schema_retrieval", dataset_key)` 加载，根据数据集自动选择对应模板。

**默认Prompt结构**（`SCHEMA_RETRIEVAL_PROMPT`）：

```
Identify the relevant tables, columns, and join paths from the database schema to answer the question.

## Question
{question}

## Evidence
{evidence}

## Schema
{schema_text}

## Matching Hints (⭐EXACT MATCH tables MUST be included)
{rule_hints}

## Steps
1. Find columns directly needed
2. Find join columns: FK→ annotations
3. Handle redundant columns
4. ⛔AVOID columns have inconsistent data

## Output JSON
{
  "relevant_tables": [{"table_name": "...", "columns": [...], "join_columns": [...], "reason": "..."}],
  "join_paths": [{"from_table": "...", "to_table": "...", "join_condition": "..."}]
}
```

**两种调用模式**：

1. **单次调用**（prompt_tokens ≤ 8000）：直接将完整Schema发送给LLM
2. **滑动窗口**（prompt_tokens > 8000）：将Schema按token数拆分为多个窗口，每个窗口独立调用LLM，最后合并结果。后续窗口会携带之前窗口的选择结果作为上下文。

### 3.9 安全网（Safety Net）

```python
# 补回LLM漏选的expanded_tables
missing_expanded = expanded_tables - selected_tables
for mt in missing_expanded:
    parsed["relevant_tables"].append({
        "table_name": mt,
        "columns": cols[:10],
        "join_columns": join_cols,
        "reason": "Auto-included (expanded_tables safety net)"
    })
```

**安全网逻辑**：如果LLM的输出中遗漏了expanded_tables中的某些表（这些表是通过关键词匹配、FK扩展、桥梁表检测等规则确认相关的），则自动补回。

**安全网的意义**：LLM有时会过度精简，遗漏对JOIN路径必要的表。安全网确保所有规则匹配到的表都出现在最终结果中。

### 3.10 记录LLM I/O日志

安全网修改完成后，才将最终结果记录到 `llm_io_records`，确保日志中记录的是安全网修改后的最终结果。

## 4. 输出格式

`relevant_schema` 是一个JSON字典：

```json
{
  "relevant_tables": [
    {
      "table_name": "schools",
      "columns": ["CDSCode", "County", "District", "School"],
      "join_columns": ["CDSCode"],
      "reason": "Contains school information and county/district names"
    },
    {
      "table_name": "satscores",
      "columns": ["AvgScrMath", "NumTstTakr"],
      "join_columns": ["cds"],
      "reason": "Contains SAT score data"
    }
  ],
  "join_paths": [
    {
      "from_table": "schools",
      "to_table": "satscores",
      "join_condition": "schools.CDSCode = satscores.cds"
    }
  ]
}
```

## 5. 关键设计决策

| 决策 | 原因 |
|------|------|
| 规则预过滤 + LLM选择 | 规则缩小搜索空间，LLM做最终决策，兼顾效率和准确性 |
| 安全网补回漏选表 | LLM倾向于过度精简，遗漏对JOIN必要的表 |
| 滑动窗口处理大Schema | 避免超过LLM上下文长度限制 |
| 专有名词DB查询确认 | 避免将问题中的专有名词错误匹配到不相关的列 |
| 离群列自动检测 | 基于inconsistency图自动识别数据不一致的冗余列 |
| Evidence列引用强制包含 | Evidence中明确引用的列必须出现在结果中 |
| 语义缩写映射 | 问题中的完整词（如female）自动映射到数据库缩写值（如F） |
| Prompt按数据集加载 | 不同数据集使用不同的schema_retrieval prompt模板 |
