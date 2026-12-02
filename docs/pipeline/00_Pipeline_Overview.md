# SlideSQL Pipeline 总览

## 1. 系统简介

SlideSQL 是一个基于 LangGraph 的 NL2SQL（自然语言转SQL）系统，同时支持 BIRD 和 Spider 两个 benchmark。系统将自然语言问题转化为可执行的 SQLite SQL 查询，并通过执行结果与金标SQL的对比来评估准确率（EX Accuracy）。

**核心设计理念**：
- **多智能体协作**：将 NL2SQL 任务拆分为多个专业化的智能体节点，每个节点负责一个子任务
- **规则驱动 + LLM 生成**：关键决策由 LLM 完成，常见错误模式由规则引擎修正
- **数据集隔离**：通过 `dataset_key` 和 `prompts/loader.py` 实现数据集特定的 prompt 和后处理逻辑
- **安全网机制**：在 Schema 检索阶段通过规则补全 LLM 可能遗漏的关键表
- **自修复能力**：SQL 执行失败时自动进入修订模式，最多重试 3 次

**当前最佳成绩**：
- Spider Dev: 81.3% (840/1034)
- BIRD Dev: 持续优化中

## 2. Pipeline 架构图

```
START
  │
  ▼
┌─────────────────────┐
│  schema_retriever   │  ← LLM调用：识别相关表、列、JOIN路径
└─────────┬───────────┘
          │
          ▼
┌─────────────────────┐
│ column_disambiguator│  ← 纯规则：生成列消歧提示 + SQL模式提示
└─────────┬───────────┘
          │
          ▼
┌─────────────────────┐
│   sql_generator     │  ← LLM调用：生成SQL查询
└─────────┬───────────┘
          │
          ▼
┌─────────────────────┐
│  sql_postprocessor  │  ← 纯规则：按数据集分支修正SQL
└─────────┬───────────┘
          │
          ▼
┌─────────────────────┐
│ column_order_checker│  ← 纯规则：检查SELECT列顺序
└─────────┬───────────┘
          │
          ▼
┌─────────────────────┐
│   sql_executor      │  ← 执行SQL，失败则回到sql_generator修订
└─────────┬───────────┘
          │
          ├─ 有执行错误 → sql_generator（修订模式，最多3次）
          │
          ▼ 无执行错误
┌─────────────────────┐
│   ex_evaluator      │  ← BIRD: set比较 / Spider: val_unit映射比较
└─────────┬───────────┘
          │
          ├─ EX=1 → END
          │
          ▼ EX=0
┌─────────────────────┐
│    reflection       │  ← LLM调用：分析错误原因
└─────────┬───────────┘
          │
          ▼
         END
```

## 3. 智能体节点一览

| 节点 | 是否调用LLM | 输入 | 输出 | 代码位置 |
|------|------------|------|------|---------|
| schema_retriever | ✅ | question, evidence, db_id, dataset_key | relevant_schema, raw_schema | `agents/schema_retriever.py` |
| column_disambiguator | ❌ | relevant_schema, db_id, dataset_key | disambiguation_hints | `agents/column_disambiguator.py` |
| sql_generator | ✅ | question, evidence, schema, hints, dataset_key | sql_query | `agents/sql_generator.py` |
| sql_postprocessor | ❌ | sql_query, question, db_id, dataset_key | sql_query（修正后） | `agents/sql_postprocessor.py` |
| column_order_checker | ❌ | sql_query, question | sql_query（重排后） | `agents/column_order_checker.py` |
| sql_executor | ❌ | sql_query, db_id | execution_error / 空 | `agents/sql_executor.py` |
| ex_evaluator | ❌ | sql_query, gold_query, db_id, dataset_key | ex_score | `agents/ex_evaluator.py` |
| reflection | ✅ | 全部状态 | reflection分析结果 | `agents/reflection.py` |

## 4. 状态流转（AgentState）

所有节点共享一个 `AgentState` 字典，通过 LangGraph 在节点间传递：

```python
class AgentState(TypedDict, total=False):
    question: str              # 用户自然语言问题
    evidence: str              # 外部证据/提示信息
    db_id: str                 # 数据库标识
    dataset_key: str           # 数据集标识（bird_dev / spider_dev / spider_test）
    gold_query: str            # 金标SQL（仅评估用）
    raw_schema: Any            # 原始增强schema数据
    relevant_schema: Any       # schema_retriever输出的相关schema
    disambiguation_hints: str  # 列消歧提示
    sql_analysis: str          # SQL分析结果（预留）
    sql_query: str             # 当前SQL查询
    sql_candidates: list[dict] # 候选SQL列表（self-consistency模式）
    execution_error: str       # 执行错误信息
    revision_count: int        # 修订次数
    ex_score: int              # EX评估分数（0或1）
    errors: list[str]          # 错误列表
    llm_io_records: list[dict] # LLM调用记录
    reflection: Any            # 反思分析结果
    validator_result: dict     # 验证器结果（预留）
```

**`dataset_key` 的作用**：贯穿整个 Pipeline，控制 prompt 选择、后处理规则、评估方式等数据集特定行为。

## 5. 数据集隔离机制

### 5.1 Prompt 加载器

```python
from SlideSQL.prompts.loader import get_prompt, is_spider_dataset

# 根据 dataset_key 自动选择对应的 prompt 模板
prompt = get_prompt("sql_generation", dataset_key)
# bird_dev → SlideSQL/prompts/sql_generation.py
# spider_dev → SlideSQL/prompts/spider/sql_generation.py
```

**目录结构**：
```
SlideSQL/prompts/
├── loader.py                    ← 统一加载入口
├── sql_generation.py            ← BIRD 默认 prompt
├── schema_retrieval.py          ← BIRD 默认 prompt
├── ...
└── spider/                      ← Spider 专用 prompt
    ├── __init__.py
    ├── sql_generation.py        ← Spider 专用 SQL 生成规则
    ├── sql_writing.py           ← Spider 专用 SQL 写作规则
    └── ...
```

### 5.2 数据集特定行为差异

| 行为 | BIRD | Spider |
|------|------|--------|
| EX 评估 | set 比较（忽略行序和重复） | val_unit 映射比较（官方评估器） |
| COUNT 处理 | COUNT(*) → COUNT(specific_col) | COUNT(col) → COUNT(*) |
| SELECT 别名 | 保留 | 移除 AS 别名 |
| CAST 处理 | 保留 | 移除不必要的 CAST(col AS REAL) |
| IS NOT NULL | 仅移除冗余的 | 无条件移除 |
| DISTINCT 规则 | 保守 | JOIN+维度值时鼓励使用 |
| Prompt 规则 | BIRD 专用 | Spider 专用（更严格的 val_unit 规则） |

## 6. 条件路由

Pipeline 中有两个条件路由节点：

### 6.1 `_should_revise`（sql_executor 之后）
```python
def _should_revise(state: AgentState) -> str:
    if state.get("execution_error"):
        return "sql_generator"  # 执行失败 → 回到sql_generator修订
    return "ex_evaluator"       # 执行成功 → 进入EX评估
```

### 6.2 `_should_reflect`（ex_evaluator 之后）
```python
def _should_reflect(state: AgentState) -> str:
    if state.get("ex_score", 0) == 0:
        return "reflection"  # EX=0 → 进入反思
    return END               # EX=1 → 结束
```

## 7. LLM 配置

系统使用 DeepSeek-V3.1-Terminus 模型（通过 SiliconFlow API），所有智能体的温度均设为 0：

```python
AGENT_TEMPERATURES = {
    "schema_retriever": 0,
    "sql_generation": 0,
    "sql_revision": 0,
    "sql_validator": 0,
    "reflection": 0,
}
```

支持多 API Key 轮换以应对速率限制，内置指数退避重试机制（最多5次）。

## 8. 数据流

```
benchmark/dev/
├── bird_dev/
│   ├── dataset.json              ← BIRD 输入数据集
│   ├── dev_ddl/{db_id}.json      ← 增强Schema元数据
│   └── dev_databases/            ← SQLite数据库文件
│       {db_id}/{db_id}.sqlite
├── spider_dev/
│   ├── dev.json                  ← Spider 输入数据集
│   ├── dev_ddl/{db_id}.json      ← 增强Schema元数据
│   ├── dev_databases/            ← SQLite数据库文件
│   │   {db_id}/{db_id}.sqlite
│   └── tables.json               ← Spider 表结构（用于 val_unit 评估）
└── spider_test/
    └── ...

SlideSQL/LLM_IO/
├── bird_dev_*.jsonl              ← BIRD LLM调用日志
└── spider_dev_*.jsonl            ← Spider LLM调用日志
```

## 9. 服务端架构

系统通过 FastAPI + WebSocket 提供服务：
- **HTTP API**：`POST /start`（启动）、`POST /stop`（停止）、`GET /status`（状态）、`GET /results`（结果）
- **WebSocket**：实时推送日志、进度、结果到前端仪表盘
- **多线程**：支持配置线程数并发处理多个问题
- **数据集选择**：`POST /start` 的 `dataset` 参数指定数据集（默认 `bird_dev`）

**快速启动**：
```bash
./run.sh              # 重启服务 + 跑 spider_dev（默认）
./run.sh bird_dev     # 重启服务 + 跑 bird_dev
./run.sh serve        # 只重启服务，不跑任务
./run.sh kill         # 只杀服务
```

## 10. 各节点详细文档

| 文档 | 说明 |
|------|------|
| [01_Schema_Retriever.md](01_Schema_Retriever.md) | Schema检索与表列识别 |
| [02_Column_Disambiguator.md](02_Column_Disambiguator.md) | 列消歧提示生成 |
| [03_SQL_Generator.md](03_SQL_Generator.md) | SQL查询生成与修订 |
| [04_SQL_Postprocessor.md](04_SQL_Postprocessor.md) | SQL后处理规则修正 |
| [05_Column_Order_Checker.md](05_Column_Order_Checker.md) | SELECT列顺序检查 |
| [06_SQL_Executor.md](06_SQL_Executor.md) | SQL执行与错误处理 |
| [07_EX_Evaluator.md](07_EX_Evaluator.md) | 执行结果评估 |
| [08_Reflection.md](08_Reflection.md) | 错误反思分析 |
| [09_Server.md](09_Server.md) | 服务端与前端仪表盘 |
| [10_Hardcoding_Audit.md](10_Hardcoding_Audit.md) | 硬编码泛化风险审计 |
