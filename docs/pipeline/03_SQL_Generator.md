# SQL Generator — SQL查询生成与修订

## 1. 节点概述

| 属性 | 说明 |
|------|------|
| 节点名称 | `sql_generator` |
| 是否调用LLM | ✅ 是（DeepSeek-V3.1, T=0） |
| 代码位置 | `sage_sql/agents/sql_generator.py` |
| Prompt位置 | `sage_sql/prompts/loader.py` → 根据 `dataset_key` 选择 |
| 输入 | `question`, `evidence`, `relevant_schema`, `raw_schema`, `disambiguation_hints`, `execution_error`, `sql_query`, `dataset_key` |
| 输出 | `sql_query`, `execution_error`（清空）, `llm_io_records` |

**核心职责**：根据问题、证据、Schema信息和消歧提示，生成SQLite SQL查询。当SQL执行失败时，进入修订模式修复错误。

## 2. 处理流程

```
输入: question, evidence, relevant_schema, raw_schema, disambiguation_hints, execution_error, sql_query
  │
  ├─ 有execution_error? ── 是 ──→ 修订模式
  │                                │
  │                                ├─ 构建SQL_REVISION_PROMPT
  │                                ├─ LLM调用（T=0）
  │                                └─ 返回修正后的SQL
  │
  └─ 无execution_error ──→ 首次生成模式
                             │
                             ├─ 提取相关表名
                             ├─ 构建Schema DDL
                             ├─ 构建SQL_GENERATION_PROMPT
                             ├─ LLM调用（T=0 或 self-consistency模式）
                             └─ 返回生成的SQL
```

## 3. 各步骤详解

### 3.1 提取相关表名

```python
relevant_tables = _extract_relevant_tables(relevant_schema)
```

从 `relevant_schema` 中提取表名列表，用于构建精简的DDL。

### 3.2 构建Schema DDL

```python
schema_ddl = format_schema_for_generation(raw_schema, relevant_tables)
```

调用 `schema_loader.format_schema_for_generation`，只输出相关表的DDL格式Schema。与schema_retriever阶段的文本格式不同，这里使用 `CREATE TABLE` DDL语法，更贴近SQL生成任务：

```sql
CREATE TABLE schools (
  CDSCode TEXT  -- PK | FK→satscores.cds | desc:County-District-School code
  County TEXT  -- desc:County name
  School TEXT  -- desc:School name
  PRIMARY KEY (CDSCode)
);

Available JOIN paths (use these to connect tables):
  schools.CDSCode = satscores.cds
```

**DDL中的注释**：
- `PK` / `FK→table.col`：主键/外键
- `desc:`：列描述
- `note:`：值描述
- `values:`：值映射
- `sample:`：样本值
- `redundant_with:`：冗余列

### 3.3 首次生成模式

**Prompt结构**：通过 `get_prompt("sql_generation", dataset_key)` 加载，根据数据集自动选择对应模板。

**默认Prompt结构**（`SQL_GENERATION_PROMPT`）：

```
Write a SQLite SQL query for the given question.

## Question
{question}

## Evidence
{evidence}

## Schema Summary
{relevant_schema}          ← schema_retriever的JSON输出

## Schema DDL
{schema_ddl}               ← 精简DDL格式

{disambiguation_hints}     ← 列消歧提示（如有）

## Critical Rules
1. Follow evidence EXACTLY
2. SELECT only what is asked
3. "Highest/Lowest/Most/Top N" → ORDER BY + LIMIT
4. No over-grouping
5. DISTINCT rules
6. CAST for division
7. Minimal JOINs
8. Pre-aggregated columns
9. Use SUM not COUNT for conditional counting
10. Simple is better

Output ONLY the SQL query ending with semicolon.
```

**10条关键规则详解**（以 Spider 专用规则为例，BIRD 规则略有不同）：

| 规则 | 说明 | 示例 |
|------|------|------|
| 1. Follow evidence | evidence中的公式/映射必须严格遵循 | evidence说"rate = A/B"，SQL必须算A/B |
| 2. SELECT only what is asked | 只返回问题要求的列 | "Which X has the most Y" → 只SELECT X |
| 3. ORDER BY + LIMIT, no IS NOT NULL | 最高/最低用排序+限制，不用子查询，不加IS NOT NULL | "highest" → ORDER BY Y DESC LIMIT 1 |
| 4. No over-grouping | 只在需要聚合时才GROUP BY | "List each X" → 不需要GROUP BY |
| 5. DISTINCT rules | JOIN+维度值时用SELECT DISTINCT，GROUP BY不用 | "Find names of students who have cats" → SELECT DISTINCT |
| 6. CAST for division | 整数除法必须CAST分子为REAL | `CAST(SUM(X) AS REAL) * 100 / COUNT(Y)` |
| 7. Minimal JOINs | 只JOIN需要的表 | 不需要的表不要JOIN |
| 8. Pre-aggregated | 预聚合列不要再聚合 | `AvgScrMath` 不要用AVG() |
| 9. SUM not COUNT | 条件计数用SUM(CASE WHEN) | `SUM(CASE WHEN X='Y' THEN 1 ELSE 0 END)` |
| 10. Simple is better | 优先简单方案 | ORDER BY+LIMIT 优于子查询 |

**Spider 与 BIRD 规则差异**：
- **规则3**：Spider 明确禁止 `WHERE col IS NOT NULL`（val_unit 映射会不同）
- **规则5**：Spider 鼓励 JOIN 事实表→维度表时使用 `SELECT DISTINCT`（避免 val_unit 不匹配）
- **规则10**：Spider 额外建议 `EXCEPT`/`NOT IN` 灵活选择，不要固定转换

### 3.4 修订模式

当 `execution_error` 非空时，进入修订模式：

**Prompt结构**：通过 `get_prompt("sql_revision", dataset_key)` 加载。

**默认Prompt结构**（`SQL_REVISION_PROMPT`）：

```
Fix the failed SQL query based on the error message.

## Question / Evidence / Schema Summary / Schema DDL
（同上）

## Failed SQL
{sql_query}

## Error
{execution_error}

## Fix Instructions
1. Compare against schema DDL
2. Common errors: wrong names, missing aliases, incorrect JOINs, type mismatches
3. Check values: annotations for mappings
4. Use backticks for column names with spaces

Output ONLY the corrected SQL.
```

修订模式与首次生成使用相同的Schema信息，但额外提供失败的SQL和错误信息。

### 3.5 Self-Consistency模式（可选）

```python
SELF_CONSISTENCY_ENABLED = False  # 当前关闭
NUM_CANDIDATES = 3
```

当启用时，生成3个候选SQL（T=0.3），执行所有候选，按执行结果投票选择出现次数最多的结果对应的SQL。当前关闭，使用单次生成（T=0）。

### 3.6 SQL清洗

```python
def _clean_sql(sql: str) -> str:
    # 去掉markdown代码块包裹
    if sql.startswith("```"):
        ...
    # 去掉末尾分号
    if sql.endswith(";"):
        sql = sql[:-1].strip()
    return sql
```

## 4. 输出格式

返回一个字典：

```python
# 首次生成
{
    "sql_query": "SELECT schools.School FROM schools ORDER BY schools.NumTstTakr DESC LIMIT 1",
    "execution_error": "",  # 清空，表示无错误
    "llm_io_records": [...]
}

# 修订模式
{
    "sql_query": "SELECT schools.School FROM schools ...",  # 修正后的SQL
    "execution_error": "",  # 清空
    "llm_io_records": [...]
}
```

## 5. 关键设计决策

| 决策 | 原因 |
|------|------|
| T=0 生成 | 保证结果稳定可复现，避免随机性 |
| DDL格式Schema | 比文本格式更贴近SQL生成任务，LLM更容易理解 |
| Schema Summary + DDL双输入 | Summary提供结构化选择结果，DDL提供详细列信息 |
| 修订模式独立Prompt | 修订需要不同的指令（对比错误、检查映射），与首次生成逻辑不同 |
| Self-Consistency默认关闭 | 3倍API调用成本，当前T=0单次生成已足够稳定 |
| Prompt按数据集加载 | 不同数据集使用不同的SQL生成/修订prompt模板 |
