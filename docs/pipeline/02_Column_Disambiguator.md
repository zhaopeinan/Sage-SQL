# Column Disambiguator — 列消歧提示生成

## 1. 节点概述

| 属性 | 说明 |
|------|------|
| 节点名称 | `column_disambiguator` |
| 是否调用LLM | ❌ 否（纯规则驱动） |
| 代码位置 | `SlideSQL/agents/column_disambiguator.py` |
| 输入 | `relevant_schema`, `db_id`, `question`, `dataset_key` |
| 输出 | `disambiguation_hints`, `llm_io_records` |

**核心职责**：当多个表包含语义相似但数据可能不同的列时（如 `schools.County` vs `frpm.County`），生成消歧提示帮助下游 sql_generator 做出正确的列选择。同时基于问题模式注入SQL模板提示。

## 2. 处理流程

```
输入: relevant_schema, db_id, question
  │
  ├─ 1. 提取相关表名
  │     └─ _extract_relevant_tables_from_schema(relevant_schema)
  │
  ├─ 2. 加载增强Schema
  │     └─ load_enhanced_schema(db_id)
  │
  ├─ 3. 生成列消歧提示
  │     └─ _build_rule_based_hints(schema_data, relevant_tables)
  │
  ├─ 4. 生成SQL模式提示
  │     └─ _build_question_pattern_hints(question, schema_data, relevant_tables)
  │
  └─ 5. 合并输出
        └─ disambiguation_hints = 列消歧提示 + SQL模式提示
```

## 3. 各步骤详解

### 3.1 提取相关表名

```python
relevant_tables = _extract_relevant_tables_from_schema(relevant_schema)
```

从 `schema_retriever` 输出的 `relevant_schema` JSON中提取所有 `table_name` 字段，构建表名集合。

如果 `relevant_schema` 不是有效字典（如LLM输出解析失败），则回退使用schema中的所有表。

### 3.2 列消歧提示生成

```python
hints = _build_rule_based_hints(schema_data, relevant_tables)
```

**核心算法**：

1. **离群列检测**（`_compute_outlier_cols`）：
   - 基于inconsistency图构建连通分量
   - 在每个≥3列的连通分量中，如果某列与所有其他列都不一致，而其他列之间存在一致关系，则该列为离群列
   - 例如：`frpm.County` 与 `schools.County`、`satscores.County` 都不一致，但后两者一致 → `frpm.County` 是离群列

2. **冗余列分组**：
   - 将consistency和inconsistency关系构建为邻接图
   - BFS求连通分量，得到冗余列组
   - 只保留包含≥2个相关表中列的组

3. **三类提示规则**：

   **规则1：⛔AVOID列**（离群列 → 替代列）
   ```
   - ⛔ AVOID `frpm.County` (County name) → use `schools.County` (County name)
   ```

   **规则2：不一致冗余列**（附带表主题和样本值对比）
   ```
   - `schools.School` (School name) samples:[Alameda, Fresno] vs `satscores.sname` (School name) samples:[Alameda, Fresno]
     — data DIFFERS. `schools` covers [school, name, county, district]; `satscores` covers [score, math, read, test].
     Pick the column from the table whose topic matches the question.
   ```

   **规则3：一致冗余列**（数据相同，自由选择）
   ```
   - `schools.CDSCode` ≡ `satscores.cds` — identical data, use whichever is already in your query
   ```

4. **表主题推导**（`_build_table_topic_summary`）：
   - 从表中非FK列的描述中提取关键词
   - 统计词频，取Top5作为表的主题摘要
   - 例如：`schools` → `[school, name, county, district, code]`

### 3.3 SQL模式提示生成

```python
pattern_hints = _build_question_pattern_hints(question_lower, schema_data, relevant_tables, dataset_key)
```

基于问题中的关键词模式，自动注入SQL模板提示。`dataset_key` 参数用于区分数据集特定规则（如 Spider 数据集不注入百分比提示等）。

| 问题模式 | 检测关键词 | 注入提示 |
|---------|-----------|---------|
| 百分比/比例 | percentage, percent, proportion, ratio, rate | 使用 `CAST(SUM(condition) AS REAL) * 100 / COUNT(col)` |
| "how many" | how many | 使用 `COUNT(column)` 不用 `COUNT(*)` |
| 列表类 | list, name, what are, which | 不加COUNT，直接SELECT |
| 最高/最低 | highest, lowest, most, top | ORDER BY + LIMIT，不用子查询 |
| 平均值 | average, mean, avg | 检查预聚合列，不要再用AVG() |

**预聚合列检测**：如果相关表中存在名称含 `avg`/`score`/`rate` 等且类型为数值的列，提示LLM不要对其再聚合。

## 4. 输出格式

`disambiguation_hints` 是一段Markdown文本，直接注入到 sql_generator 的prompt中：

```
## Column Disambiguation Hints

- ⛔ AVOID `frpm.County` (County name) → use `schools.County` (County name)
- `schools.School` (School name) vs `satscores.sname` (School name) — data DIFFERS. ...
- `schools.CDSCode` ≡ `satscores.cds` — identical data, use whichever is already in your query

Rule: For differing columns, prefer the column from the table that is the PRIMARY data source for the question.

## SQL Pattern Hints

- This is a PERCENTAGE/PROPORTION question. Use: `CAST(SUM(condition) AS REAL) * 100 / COUNT(col)` ...
- This is a SUPERLATIVE question. Use ORDER BY + LIMIT, NOT subquery with MAX/MIN.
```

如果没有消歧需要，输出为空字符串。

## 5. 关键设计决策

| 决策 | 原因 |
|------|------|
| 纯规则驱动，不调用LLM | 消歧信息完全可从Schema元数据推导，无需LLM判断 |
| 离群列自动检测 | 避免硬编码特定数据集的列选择规则 |
| 表主题自动推导 | 帮助LLM理解每个表的语义领域，做出正确的列选择 |
| SQL模式提示注入 | 减少LLM在常见问题模式上的决策错误 |
| 样本值对比展示 | 让LLM直观看到不同列的数据差异 |
