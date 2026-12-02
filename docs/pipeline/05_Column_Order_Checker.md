# Column Order Checker — SELECT列顺序检查

## 1. 节点概述

| 属性 | 说明 |
|------|------|
| 节点名称 | `column_order_checker` |
| 是否调用LLM | ❌ 否（纯规则驱动） |
| 代码位置 | `SlideSQL/agents/column_order_checker.py` |
| 输入 | `sql_query`, `question` |
| 输出 | `sql_query`（重排后）或空字典 |

**核心职责**：检查SELECT子句中的列顺序是否符合预期，修正两种顺序问题：地址列顺序和问题指定顺序。

## 2. 处理流程

```
输入: sql_query, question
  │
  ├─ SQL不是SELECT开头? ──→ 返回空字典
  │
  ├─ 提取SELECT子句
  │     └─ _extract_select_clause(sql)
  │
  ├─ 分割SELECT列
  │     └─ _split_select_cols(select_clause)
  │
  ├─ 只有1列? ──→ 返回空字典
  │
  ├─ 规则1: 地址列顺序检查
  │     └─ _reorder_address_cols(cols)
  │     └─ 不符合标准顺序? ──→ 重排并重建SQL
  │
  └─ 规则2: 问题指定顺序检查
        └─ _check_question_column_order(question, cols)
        └─ 与问题顺序不一致? ──→ 重排并重建SQL
```

## 3. 各规则详解

### 3.1 规则1：地址列标准顺序

**标准地址列顺序**：Street → City → State → Zip

**检测方式**：通过正则匹配列名判断地址类型：

| 地址类型 | 匹配模式 |
|---------|---------|
| street | `street`, `mailstreet`, `staddress`, `address` |
| city | `city`, `mailcity` |
| state | `state`, `mailstate` |
| zip | `zip`, `zipcode`, `mailzip`, `postal` |

**触发条件**：SELECT中包含≥2个地址列，且顺序不符合标准。

**示例**：
```sql
-- 修正前（City, State, Street, Zip → 顺序错误）
SELECT City, State, Street, Zip FROM schools
-- 修正后（Street, City, State, Zip → 标准顺序）
SELECT Street, City, State, Zip FROM schools
```

### 3.2 规则2：问题指定顺序

**触发条件**：
1. 问题中明确提到了SELECT中的所有列名
2. 列在问题中出现的顺序与SELECT中不同
3. 不包含≥2个地址列（地址列优先用标准顺序）

**检测方式**：
1. 对每个SELECT列，提取基础列名（去掉表前缀、别名、反引号）
2. 在问题文本中查找该列名（支持同义词映射）
3. 按问题中出现的顺序重排

**同义词映射**：
```python
synonyms = {
    'school name': ['school name', 'name of school', 'names of schools', 'school'],
    'sname': ['school name', 'name of school'],
    'phone': ['phone', 'phone number'],
    'website': ['website', 'website address', 'web address'],
}
```

**示例**：
```sql
-- 问题: "List the phone number and school name"
-- 修正前
SELECT School, Phone FROM schools
-- 修正后（按问题中的顺序：phone, school name）
SELECT Phone, School FROM schools
```

## 4. SQL重建逻辑

```python
def _rebuild_sql(original_sql: str, new_cols: list[str]) -> str:
```

重建过程：
1. 提取SELECT后的DISTINCT标记
2. 找到FROM的位置（不在子查询中的）
3. 用新的列顺序替换原SELECT子句
4. 保持DISTINCT、FROM之后的部分不变

## 5. 关键设计决策

| 决策 | 原因 |
|------|------|
| 地址列优先于问题顺序 | 美国地址有标准格式，违反标准格式更容易被判错 |
| 只在所有列都能匹配时重排 | 避免部分匹配导致错误重排 |
| 不处理子查询中的SELECT | 子查询逻辑复杂，重排可能破坏语义 |
| 同义词映射 | 列名和问题中的表述经常不一致 |
