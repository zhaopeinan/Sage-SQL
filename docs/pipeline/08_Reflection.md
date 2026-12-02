# Reflection — 错误反思分析

## 1. 节点概述

| 属性 | 说明 |
|------|------|
| 节点名称 | `reflection` |
| 是否调用LLM | ✅ 是（DeepSeek-V3.1, T=0） |
| 代码位置 | `SlideSQL/agents/reflection.py` |
| Prompt位置 | `SlideSQL/prompts/loader.py` → 根据 `dataset_key` 选择 |
| 输入 | `question`, `evidence`, `db_id`, `dataset_key`, `sql_query`, `gold_query`, `ex_score`, `llm_io_records` |
| 输出 | `reflection`, `llm_io_records` |

**核心职责**：当EX=0时，分析预测SQL与金标SQL的差异，追溯错误根因到具体Pipeline步骤，为后续优化提供诊断信息。

**注意**：Reflection节点的输出不影响当前问题的结果（EX已经确定为0），其价值在于为离线分析提供错误诊断数据。

## 2. 处理流程

```
输入: question, evidence, db_id, sql_query, gold_query, ex_score, llm_io_records
  │
  ├─ EX=1? ──→ 跳过，返回空
  │
  ├─ 执行predicted SQL，获取结果
  │     └─ _execute_sql_safe(pred_sql, db_path)
  │
  ├─ 执行gold SQL，获取结果
  │     └─ _execute_sql_safe(gold_sql, db_path)
  │
  ├─ 格式化LLM I/O记录
  │     └─ _format_llm_io(llm_io_records)
  │
  ├─ 构建REFLECTION_PROMPT
  │
  ├─ LLM调用（T=0）
  │
  ├─ 解析JSON输出
  │     ├─ 成功 → 存储结构化分析
  │     └─ 失败 → 存储原始字符串
  │
  └─ 返回reflection结果
```

## 3. 各步骤详解

### 3.1 执行结果获取

```python
pred_result = _execute_sql_safe(pred_sql, db_path)
gold_result = _execute_sql_safe(gold_sql, db_path)
```

安全执行SQL，返回结构化结果：

```python
{
    "columns": ["School", "County"],
    "rows": [("Alameda", "Fresno"), ...],
    "row_count": 5,
    "error": None  # 或错误信息字符串
}
```

### 3.2 LLM I/O记录格式化

```python
llm_io_text = _format_llm_io(llm_io_records)
```

将Pipeline中所有LLM调用的输入输出格式化为文本，供Reflection LLM回溯分析：

```
### Step 1: schema_linking (at 2026-04-15T10:30:00)
**LLM Input:**
Identify the relevant tables...
**LLM Output:**
{"relevant_tables": [...]}

### Step 2: sql_generation (at 2026-04-15T10:30:05)
**LLM Input:**
Write a SQLite SQL query...
**LLM Output:**
SELECT schools.School FROM schools...
```

输入截断为3000字符，输出截断为2000字符，避免prompt过长。

### 3.3 Reflection Prompt

**Prompt结构**（`REFLECTION_PROMPT`）：

```
You are an expert SQL error analyst. A NL2SQL pipeline has produced an incorrect SQL query (EX=0).

## User Question
{question}

## External Evidence
{evidence}

## Database
{db_id}

## Predicted SQL
{pred_sql}

## Gold SQL
{gold_sql}

## Predicted SQL Execution Result
{pred_result}

## Gold SQL Execution Result
{gold_result}

## Pipeline Step-by-Step LLM I/O
{llm_io_text}

## Analysis Instructions
1. Result Comparison: 结果差异
2. SQL Comparison: SQL具体差异
3. Root Cause Analysis: 追溯到Pipeline哪个步骤出错
4. Proposed Solution: 修复方案

## Output Format
{
  "error_category": "schema_linking | sql_generation | sql_revision | value_mapping | join_error | aggregation_error | other",
  "error_severity": "critical | major | minor",
  "result_diff_summary": "...",
  "sql_diff_details": "...",
  "root_cause_step": "schema_linking | sql_generation | sql_revision",
  "root_cause_detail": "...",
  "proposed_fix": "...",
  "fixed_sql": "..."
}
```

### 3.4 输出解析

```python
try:
    parsed = json.loads(content)
except json.JSONDecodeError:
    parsed = {"raw_analysis": content}
```

LLM输出应为JSON格式。如果解析失败，将原始字符串包装为 `raw_analysis` 字段存储。

## 4. 输出格式

`reflection` 是一个JSON字典：

```json
{
  "error_category": "schema_linking",
  "error_severity": "critical",
  "result_diff_summary": "Predicted returns 0 rows, gold returns 5 rows",
  "sql_diff_details": "Predicted SQL misses JOIN with satscores table",
  "root_cause_step": "schema_linking",
  "root_cause_detail": "Schema retriever did not include satscores table, which is needed for SAT score data",
  "proposed_fix": "Include satscores table in schema linking result",
  "fixed_sql": "SELECT schools.School FROM schools JOIN satscores ON schools.CDSCode = satscores.cds ORDER BY satscores.NumTstTakr DESC LIMIT 1"
}
```

## 5. 关键设计决策

| 决策 | 原因 |
|------|------|
| EX=1时跳过 | 正确的查询无需分析，节省API调用 |
| 提供完整LLM I/O | 让Reflection LLM能追溯到具体步骤的输入输出 |
| 不影响当前结果 | Reflection是诊断工具，不修改已有结果 |
| JSON输出格式 | 便于后续批量统计错误类别和根因分布 |
| 截断长文本 | 避免Reflection prompt超过LLM上下文限制 |
