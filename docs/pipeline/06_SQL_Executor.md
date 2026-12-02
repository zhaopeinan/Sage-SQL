# SQL Executor — SQL执行与错误处理

## 1. 节点概述

| 属性 | 说明 |
|------|------|
| 节点名称 | `sql_executor` |
| 是否调用LLM | ❌ 否 |
| 代码位置 | `SlideSQL/agents/sql_executor.py` |
| 输入 | `sql_query`, `db_id`, `revision_count` |
| 输出 | `sql_query`, `execution_error`, `revision_count` |

**核心职责**：在对应的SQLite数据库上执行生成的SQL查询，返回执行结果或错误信息。执行失败时触发修订循环。

## 2. 处理流程

```
输入: sql_query, db_id, revision_count
  │
  ├─ 构建数据库路径
  │     └─ benchmark/dev/dev_databases/{db_id}/{db_id}.sqlite
  │
  ├─ 数据库文件不存在? ──→ 返回错误
  │
  ├─ 执行SQL
  │     ├─ 成功 ──→ 清空execution_error，返回结果
  │     └─ 失败 ──→ 检查修订次数
  │                    ├─ revision_count ≥ 3 ──→ 放弃修订，清空error
  │                    └─ revision_count < 3 ──→ 返回error，触发修订
  │
  └─ 返回结果
```

## 3. 执行逻辑详解

### 3.1 数据库路径构建

```python
db_path = BENCHMARK_DEV_DIR / "dev_databases" / db_id / f"{db_id}.sqlite"
```

每个数据库对应一个SQLite文件，路径格式为 `benchmark/dev/dev_databases/{db_id}/{db_id}.sqlite`。

### 3.2 SQL执行

```python
conn = sqlite3.connect(str(db_path))
cursor = conn.cursor()
cursor.execute(sql)
rows = cursor.fetchall()
columns = [desc[0] for desc in cursor.description] if cursor.description else []
conn.close()
```

直接执行SQL，获取所有结果行和列名。不设置超时（SQLite单机执行通常很快）。

### 3.3 执行成功

```python
return {"sql_query": sql, "execution_error": ""}
```

清空 `execution_error`，触发条件路由 `_should_revise` 将流程导向 `ex_evaluator`。

### 3.4 执行失败

```python
if revision_count >= MAX_REVISIONS:  # MAX_REVISIONS = 3
    return {"sql_query": sql, "execution_error": ""}  # 放弃修订
return {"sql_query": sql, "execution_error": error_msg, "revision_count": revision_count + 1}
```

**修订循环机制**：
- 最多修订3次（`MAX_REVISIONS = 3`）
- 每次修订：`sql_executor` → `_should_revise` → `sql_generator`（修订模式）→ `sql_postprocessor`（跳过）→ `sql_executor` → ...
- 超过3次后放弃，清空error，让流程继续到ex_evaluator

### 3.5 日志输出

```python
# 成功
logger.info("  -> SUCCESS: %d rows returned", len(rows))
logger.info("  -> %s", result_str[:200])

# 失败
logger.warning("  -> EXECUTION ERROR: %s", error_msg)

# 达到最大修订次数
logger.warning("  -> Max revisions (%d) reached, stopping", MAX_REVISIONS)
```

## 4. 条件路由

`sql_executor` 之后由 `_should_revise` 决定下一步：

```python
def _should_revise(state: AgentState) -> str:
    if state.get("execution_error"):
        return "sql_generator"  # 执行失败 → 修订
    return "ex_evaluator"       # 执行成功 → 评估
```

## 5. 关键设计决策

| 决策 | 原因 |
|------|------|
| 最多3次修订 | 避免无限循环，3次足够修复大部分语法/语义错误 |
| 超限后清空error | 让流程继续到ex_evaluator，记录EX=0而非卡死 |
| 不设执行超时 | BIRD数据库较小，查询通常毫秒级完成 |
| 修订模式跳过postprocessor | postprocessor的规则修正可能干扰LLM的修复 |
