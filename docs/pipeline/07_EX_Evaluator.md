# EX Evaluator — 执行结果评估

## 1. 节点概述

| 属性 | 说明 |
|------|------|
| 节点名称 | `ex_evaluator` |
| 是否调用LLM | ❌ 否 |
| 代码位置 | `sage_sql/agents/ex_evaluator.py` |
| 输入 | `sql_query`, `gold_query`, `db_id` |
| 输出 | `ex_score` |

**核心职责**：将预测SQL和金标SQL在同一数据库上执行，比较执行结果是否一致（EX评估）。**根据 `dataset_key` 使用不同的评估策略**：BIRD 使用 set 比较，Spider 使用官方 val_unit 映射比较。

## 2. 处理流程

```
输入: sql_query, gold_query, db_id
  │
  ├─ 缺少predicted或gold SQL? ──→ EX=0
  │
  ├─ 数据库文件不存在? ──→ EX=0
  │
  ├─ dataset_key == bird_dev?
  │   ├─ 执行predicted SQL → 失败? ──→ EX=0
  │   ├─ 执行gold SQL → 失败? ──→ EX=0
  │   └─ set(predicted_res) == set(gold_res)? ──→ EX=1 / EX=0
  │
  ├─ dataset_key == spider_dev / spider_test?
  │   ├─ 解析gold SQL → AST
  │   ├─ 解析predicted SQL → AST（失败则用空AST）
  │   ├─ 加载kmaps（表名→列名映射）
  │   ├─ rebuild_sql_val + rebuild_sql_col
  │   └─ eval_exec_match(val_unit映射比较) ──→ EX=1 / EX=0
  │
  └─ 其他dataset_key ──→ 回退到BIRD set比较
```

## 3. BIRD 评估逻辑

### 3.1 SQL执行

```python
def _execute_sql(sql: str, db_path: Path) -> tuple[list[tuple], list[str]]:
    conn = sqlite3.connect(str(db_path))
    cursor = conn.cursor()
    cursor.execute(sql)
    results = cursor.fetchall()
    columns = [desc[0] for desc in cursor.description] if cursor.description else []
    conn.close()
    return results, columns
```

### 3.2 结果比较

```python
def _bird_exec_match(predicted_res, gold_res) -> int:
    return 1 if set(predicted_res) == set(gold_res) else 0
```

**比较方式**：将结果转为集合，比较是否相等。

**这意味着**：
- ✅ 行的顺序不重要（`set`去除了顺序）
- ✅ 重复行不影响（`set`去除了重复）
- ✅ 只要结果值集合一致就算正确

### 3.3 异常处理

- 预测SQL执行失败 → EX=0（SQL语法/语义错误）
- 金标SQL执行失败 → EX=0（金标本身有问题，不应给分）
- 缺少SQL或数据库 → EX=0

## 4. Spider 评估逻辑

Spider 使用官方评估器的 val_unit 映射比较方式，比 BIRD 的 set 比较更严格。

### 4.1 val_unit 映射原理

Spider 评估器不是简单地比较执行结果集合，而是将 SQL 解析为 AST，然后通过 val_unit 映射比较：

1. **解析 SQL → AST**：使用 `process_sql.get_sql()` 将 SQL 解析为结构化表示
2. **构建 kmaps**：从 `tables.json` 加载表名到列名的映射，用于标准化列引用
3. **rebuild_sql_val**：标准化 AST 中的值引用
4. **rebuild_sql_col**：通过 kmaps 标准化列引用，构建 valid_col_units
5. **eval_exec_match**：比较两个标准化后的 AST

**val_unit 的含义**：每个 SELECT 列被映射为一个 `(agg_id, col_unit1, col_unit2)` 三元组，其中：
- `agg_id`：聚合函数类型（0=NONE, 1=MAX, 2=MIN, 3=COUNT, 4=SUM, 5=AVG）
- `col_unit1`：主列引用
- `col_unit2`：次列引用（用于算术运算）

**关键差异**：即使两个 SQL 的执行结果完全相同，如果 val_unit 映射不同（如 `COUNT(*)` vs `COUNT(col)`、有 `IS NOT NULL` vs 没有、有 `CAST` vs 没有），也会被判为 EX=0。

### 4.2 res_map 比较

```python
def res_map(res, val_units):
    """将执行结果按 val_unit 映射分组"""
    result = {}
    for idx, val_unit in enumerate(val_units):
        # 使用 val_unit 的列标识作为 key
        key = tuple(val_unit[1]) if not val_unit[2] else (val_unit[0], tuple(val_unit[1]), tuple(val_unit[2]))
        result[key] = result.get(key, ()) + (res[idx],)
    return result
```

### 4.3 评估流程

```python
def _spider_exec_match(predicted_sql, gold_sql, db_path, dataset_key, db_id) -> int:
    schema = Schema(get_schema(str(db_path)))
    
    # 解析 gold SQL
    g_sql = get_sql(schema, gold_sql)
    
    # 解析 predicted SQL（失败则用空 AST）
    try:
        p_sql = get_sql(schema, predicted_sql)
    except Exception:
        p_sql = _empty_sql_ast()
    
    # 加载 kmaps 并标准化
    kmaps = _get_spider_kmaps(dataset_key)
    kmap = kmaps.get(db_id, {})
    
    g_sql = rebuild_sql_val(g_sql)
    g_sql = rebuild_sql_col(build_valid_col_units(...), g_sql, kmap)
    
    p_sql = rebuild_sql_val(p_sql)
    p_sql = rebuild_sql_col(build_valid_col_units(...), p_sql, kmap)
    
    # 比较
    return 1 if eval_exec_match(str(db_path), predicted_sql, gold_sql, p_sql, g_sql) else 0
```

### 4.4 val_unit 不匹配的常见原因

| 原因 | 示例 | 影响 |
|------|------|------|
| COUNT(*) vs COUNT(col) | `COUNT(*)` vs `COUNT(School)` | val_unit 的 col_unit 不同 |
| IS NOT NULL | `WHERE X IS NOT NULL AND ...` vs `WHERE ...` | WHERE 条件不同 → val_unit 不同 |
| CAST | `CAST(X AS REAL) > 5` vs `X > 5` | val_unit 的 col_unit 包含 CAST |
| AS 别名 | `SELECT X AS name` vs `SELECT X` | SELECT 列的 val_unit 不同 |
| DISTINCT | `SELECT DISTINCT X` vs `SELECT X` | select[0] 不同（DISTINCT 标记） |
| GROUP BY 列差异 | `GROUP BY X, Y` vs `GROUP BY X` | groupby 的 val_unit 不同 |

## 5. 条件路由

`ex_evaluator` 之后由 `_should_reflect` 决定下一步：

```python
def _should_reflect(state: AgentState) -> str:
    if state.get("ex_score", 0) == 0:
        return "reflection"  # EX=0 → 反思分析
    return END               # EX=1 → 结束
```

## 6. 关键设计决策

| 决策 | 原因 |
|------|------|
| BIRD 用 set 比较 | BIRD 官方评估方式，忽略行序和重复 |
| Spider 用 val_unit 映射 | Spider 官方评估器逻辑，更严格但更准确 |
| Spider 解析失败用空 AST | 与官方评估器行为一致 |
| 金标SQL失败也给0分 | 无法验证正确性，保守给0 |
| 不做部分得分 | EX是二值评估（0或1），与官方一致 |
| kmaps 缓存 | tables.json 只需加载一次，避免重复解析 |
