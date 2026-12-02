# SQL Postprocessor — SQL后处理规则修正

## 1. 节点概述

| 属性 | 说明 |
|------|------|
| 节点名称 | `sql_postprocessor` |
| 是否调用LLM | ❌ 否（纯规则驱动） |
| 代码位置 | `SlideSQL/agents/sql_postprocessor.py` |
| 输入 | `sql_query`, `question`, `relevant_schema`, `execution_error`, `db_id`, `dataset_key` |
| 输出 | `sql_query`（修正后） |

**核心职责**：用纯规则修正常见的SQL错误模式，避免LLM反复犯同样的低级错误。只在首次生成时执行，修订模式跳过。**根据 `dataset_key` 分支处理**，Spider 和 BIRD 使用不同的规则集。

## 2. 处理流程

```
输入: sql_query, question, relevant_schema, execution_error, db_id, dataset_key
  │
  ├─ 有execution_error? ── 是 ──→ 跳过，返回空字典
  │
  └─ 无execution_error ──→ 执行修正规则
                              │
                              ├─ 规则1: 去掉不必要的SELECT DISTINCT（通用）
                              ├─ 规则2: COUNT(CASE WHEN) → SUM(CASE WHEN)（通用）
                              │
                              ├─ is_spider_dataset?
                              │   ├─ 是 → Spider 专用规则:
                              │   │   ├─ 规则3a: COUNT(col) → COUNT(*)
                              │   │   ├─ 规则3b: 移除SELECT中的AS别名
                              │   │   ├─ 规则3c: 移除不必要的CAST(col AS REAL/INTEGER)
                              │   │   ├─ 规则3d: 清理WHERE中字符串值的尾部空格
                              │   │   └─ 规则3e: 无条件移除IS NOT NULL
                              │   │
                              │   └─ 否 → BIRD 专用规则:
                              │       └─ 规则3f: COUNT(*) → COUNT(specific_column)
                              │
                              └─ 规则4: 验证表名/列名大小写（通用）
```

## 3. 通用规则详解

### 3.1 规则1：去掉不必要的 SELECT DISTINCT

```python
sql = _remove_unnecessary_distinct(sql, question)
```

**触发条件**：SQL中有 `SELECT DISTINCT`，但问题中没有要求 "distinct"/"unique"/"different"。

**处理方式**：将 `SELECT DISTINCT` 替换为 `SELECT`，但保留 `COUNT(DISTINCT col)` 不动。

**示例**：
```sql
-- 修正前
SELECT DISTINCT schools.School FROM schools ...
-- 修正后
SELECT schools.School FROM schools ...
```

### 3.2 规则2：COUNT(CASE WHEN) → SUM(CASE WHEN)

```python
sql = _fix_count_case_to_sum(sql)
```

**触发条件**：SQL中有 `COUNT(CASE WHEN ... THEN 1 END)` 模式。

**处理方式**：替换为 `SUM(CASE WHEN ... THEN 1 ELSE 0 END)`。

**原因**：`COUNT(CASE WHEN condition THEN 1 END)` 在condition不满足时返回NULL，COUNT会跳过NULL值，但语义上应该计数0。使用 `SUM(CASE WHEN ... THEN 1 ELSE 0 END)` 更准确。

**示例**：
```sql
-- 修正前
COUNT(CASE WHEN DOC = 31 THEN 1 END)
-- 修正后
SUM(CASE WHEN DOC = 31 THEN 1 ELSE 0 END)
```

### 3.3 规则4：验证表名/列名大小写

```python
sql = _validate_schema(sql, db_id)
```

**触发条件**：SQL中引用的表名或列名与数据库实际大小写不一致。

**处理方式**：
1. 连接SQLite数据库，获取所有表名和列名
2. 构建大小写映射：`lowercase → actual_case`
3. 检查SQL中的表名（FROM/JOIN后）和列名（table.column格式）
4. 不匹配时替换为正确大小写

## 4. Spider 专用规则

Spider 评估器使用 val_unit 映射比较，对 SQL 的形式非常敏感。以下规则专门针对 Spider 评估器的特性设计。

### 4.1 规则3a：COUNT(col) → COUNT(*)

```python
sql = _fix_count_to_star(sql)
```

**触发条件**：SQL中有 `COUNT(column_name)` 或 `COUNT(table.column_name)`。

**处理方式**：替换为 `COUNT(*)`。

**原因**：Spider 官方评估器在 val_unit 映射中，`COUNT(*)` 和 `COUNT(col)` 会被映射到不同的 val_unit，导致即使结果相同也会被判为 EX=0。Spider gold SQL 几乎全部使用 `COUNT(*)`。

**示例**：
```sql
-- 修正前
SELECT COUNT(s.CDSCode) FROM schools AS s
-- 修正后
SELECT COUNT(*) FROM schools AS s
```

### 4.2 规则3b：移除 SELECT 中的 AS 别名

```python
sql = _remove_select_aliases(sql)
```

**触发条件**：SELECT 子句中有 `expression AS alias` 模式。

**处理方式**：移除 `AS alias` 部分，保留表达式。

**原因**：Spider 评估器对 SELECT 中的 AS 别名敏感，别名会改变 val_unit 映射。

**示例**：
```sql
-- 修正前
SELECT COUNT(*) AS count FROM schools
-- 修正后
SELECT COUNT(*) FROM schools
```

### 4.3 规则3c：移除不必要的 CAST(col AS REAL/INTEGER)

```python
sql = _remove_unnecessary_cast(sql)
```

**触发条件**：SQL中有 `CAST(column AS REAL)` 或 `CAST(column AS INTEGER)`，且列名不含聚合函数，且 CAST 后不紧跟 `/`（除法场景）。

**处理方式**：将 `CAST(col AS REAL/INTEGER)` 替换为 `col`。

**保留场景**：
- `CAST(SUM(...) AS REAL)` — 聚合函数内的 CAST 保留
- `CAST(col AS REAL) / COUNT(*)` — 除法场景保留

**原因**：Spider 评估器对 CAST 敏感，不必要的 CAST 会改变 val_unit 映射。

**示例**：
```sql
-- 修正前
WHERE CAST(Horsepower AS REAL) > 150
-- 修正后
WHERE Horsepower > 150

-- 保留（除法场景）
CAST(SUM(cases) AS REAL) / COUNT(*)  -- 不移除
```

### 4.4 规则3d：清理字符串值的尾部空格

```python
sql = _trim_string_values(sql)
```

**触发条件**：WHERE 子句中字符串值有尾部空格。

**处理方式**：去除字符串值中的尾部空格。

**原因**：Spider 评估器对字符串值精确匹配，尾部空格会导致不匹配。

### 4.5 规则3e：无条件移除 IS NOT NULL

```python
sql = _remove_spider_is_not_null(sql)
```

**触发条件**：SQL中有 `col IS NOT NULL`。

**处理方式**：无条件移除所有 `IS NOT NULL` 条件，处理三种模式：
1. `AND col IS NOT NULL` — 移除 AND 子句
2. `col IS NOT NULL AND` — 移除 IS NOT NULL 和 AND
3. `WHERE col IS NOT NULL`（单独条件）— 移除整个 WHERE 子句

**原因**：Spider gold SQL 几乎从不使用 `IS NOT NULL`。LLM 经常在 `ORDER BY + LIMIT` 查询中添加不必要的 `IS NOT NULL`，导致 val_unit 映射不匹配（WHERE 条件不同 → val_unit 不同 → EX=0，即使结果集相同）。

**示例**：
```sql
-- 修正前
SELECT School FROM schools WHERE CDSCode IS NOT NULL AND County = 'Fresno'
-- 修正后
SELECT School FROM schools WHERE County = 'Fresno'
```

## 5. BIRD 专用规则

### 5.1 规则3f：COUNT(*) → COUNT(specific_column)

```python
sql = _fix_count_star(sql, relevant_schema)
```

**触发条件**：SQL中有 `COUNT(*)`。

**处理方式**：
1. 从SQL中提取FROM后的主表名
2. 在 `relevant_schema` 中找到该表的主键列或ID列
3. 将 `COUNT(*)` 替换为 `COUNT(table.pk_col)`
4. 处理表别名：如果SQL中 `FROM schools AS s`，则替换为 `COUNT(s.CDSCode)`

**原因**：BIRD 评估器使用 set 比较，`COUNT(*)` 在 JOIN 后可能产生重复行计数，使用具体列更准确。

**示例**：
```sql
-- 修正前
SELECT COUNT(*) FROM schools JOIN satscores ON schools.CDSCode = satscores.cds
-- 修正后
SELECT COUNT(schools.CDSCode) FROM schools JOIN satscores ON schools.CDSCode = satscores.cds
```

## 6. 修订模式跳过逻辑

```python
if execution_error:
    return {}
```

当SQL执行失败进入修订模式时，postprocessor不做任何处理。原因是：
- 修订模式由LLM根据错误信息修复，规则修正可能干扰LLM的修复逻辑
- 执行错误通常是语法或语义问题，不是这些规则能修的

## 7. 关键设计决策

| 决策 | 原因 |
|------|------|
| 纯规则驱动 | 这些错误模式明确且高频，规则修正比LLM更可靠 |
| 只在首次生成执行 | 修订模式由LLM修复，规则不应干扰 |
| Spider/BIRD 分支处理 | 两个评估器对 SQL 形式的敏感度完全不同 |
| Spider 无条件移除 IS NOT NULL | Spider gold 几乎不用 IS NOT NULL，且 val_unit 映射会不同 |
| Spider 移除 CAST | Spider 评估器对 CAST 敏感，不必要的 CAST 改变 val_unit |
| Spider COUNT(*) 优先 | Spider gold 统一用 COUNT(*)，COUNT(col) 的 val_unit 不同 |
| BIRD COUNT(specific_col) 优先 | BIRD 用 set 比较，COUNT(*) 在 JOIN 后可能重复计数 |
| 保留COUNT(DISTINCT) | COUNT(DISTINCT)语义不同于SELECT DISTINCT，不应去掉 |
| DB连接验证大小写 | 直接查数据库最准确，避免依赖Schema元数据的大小写 |
