# 硬编码泛化风险审计 — SlideSQL 主流程

> 本文档审查 SlideSQL 主流程中所有硬编码逻辑，标注其代码位置、具体解释、代码片段，以及泛化到其他数据集时的影响和改造建议。

---

## 目录

1. [🔴 严重 — 数据集特定硬编码（必须改造）](#1-严重--数据集特定硬编码必须改造)
2. [🟡 中等 — 领域特定硬编码（需评估改造）](#2-中等--领域特定硬编码需评估改造)
3. [🟢 轻微 — 通用但可优化（低优先级）](#3-轻微--通用但可优化低优先级)
4. [汇总表](#4-汇总表)

---

## 1. 🔴 严重 — 数据集特定硬编码（必须改造）

### 1.1 列名同义词映射 `base_map`（California 学校数据集专属）

**文件**: `SlideSQL/agents/column_disambiguator.py`  
**行号**: L279-280

**问题**: `_build_rule_based_hints()` 函数中硬编码了一组列名到基础名的映射，这些映射完全基于 California 学校数据集的列命名习惯（cds→CDSCode, cname→county, dname→district 等）。换到任何其他数据集，这些映射毫无意义，且会导致一致冗余列的合并逻辑失效。

**代码片段**:
```python
# column_disambiguator.py L279-280
base_map = {"cds": "cdscode", "cname": "county", "countyname": "county", "districtname": "district", "dname": "district"}
a_key = base_map.get(a_base, a_base)
b_key = base_map.get(b_base, b_base)
```

**影响**: 如果新数据集中有其他类型的同义列名（如 `emp_name` vs `employee_name`），此映射无法识别，一致冗余列不会被合并，消歧提示会缺失。

**改造建议**: 将同义词映射提取为配置文件（如 `synonym_map.json`），或基于 schema 元数据中的 `bird_column_description` 自动推导同义关系（当两列的 description 相同时判定为同义列）。

---

### 1.2 CDSCode/cds 列名硬编码排除

**文件**: `SlideSQL/agents/schema_retriever.py`  
**行号**: L288

**问题**: `compute_evidence_linking()` 函数中，构建不一致列对集合时硬编码排除了 `.CDSCode` 和 `.cds` 后缀的列。这是因为 California 学校数据集中 CDSCode 是跨表 FK 列，不应参与不一致性判定。但其他数据集的 FK 列名完全不同。

**代码片段**:
```python
# schema_retriever.py L288
data_cols = [c for c in item if "." in c and not c.endswith(".CDSCode") and not c.endswith(".cds")]
```

**影响**: 换数据集后，FK 列可能仍被误判为不一致数据列，导致 evidence linking 产生错误的 avoid_columns 提示。

**改造建议**: 改为从 schema 元数据中动态判断——如果某列在多个表中都是 FK 列（`is_fk=True`），则自动排除其不一致性判定，而非硬编码列名。

---

### 1.3 地理概念映射 `geo_col_map`（California 学校专属）

**文件**: `SlideSQL/agents/schema_retriever.py`  
**行号**: L295-300

**问题**: `compute_evidence_linking()` 中硬编码了地理概念到列名的映射，如 "district" → ["district", "district name", "dname"]。这些列名完全是 California 学校数据集的命名。

**代码片段**:
```python
# schema_retriever.py L295-300
geo_col_map = {
    "district": ["district", "district name", "dname"],
    "county": ["county", "county name", "cname"],
    "city": ["city"],
    "state": ["state"],
}
target_cols = geo_col_map.get(geo_type, [])
```

**影响**: 换数据集后，evidence 中类似 "X is a name of department/region/category" 的模式无法被识别和映射到正确的列。

**改造建议**: 改为基于 schema 元数据动态构建——遍历所有列的 `bird_column_description`，如果描述中包含 "name of {geo_type}" 或 "{geo_type} name"，则自动建立映射。

---

### 1.4 LLM I/O 日志文件名前缀 `bird_dev`

**文件**: `SlideSQL/llm_io.py`  
**行号**: L57

**问题**: `make_filename()` 函数中硬编码了 `"bird_dev"` 作为日志文件名前缀，这直接绑定了 BIRD dev 数据集。

**代码片段**:
```python
# llm_io.py L57
parts = ["bird_dev", ts]
```

**影响**: 切换到其他数据集（如 Spider、WikiSQL）或 train 集时，日志文件名仍然显示 `bird_dev`，造成混淆。

**改造建议**: 将前缀改为参数或环境变量，如 `os.getenv("SLIDESQL_DATASET_PREFIX", "bird_dev")`，或在 `make_filename()` 中增加 `dataset_name` 参数。

---

### 1.5 数据集加载路径 `dataset.json`（BIRD 格式专属）

**文件**: `server.py`  
**行号**: L262

**问题**: worker 函数中硬编码了 `dataset.json` 作为数据集文件名，且数据格式假设为 BIRD 的 `db_id`、`instance_id`、`question`、`evidence`、`query`、`difficulty` 字段。

**代码片段**:
```python
# server.py L262
dataset_path = os.path.join(BENCHMARK_DEV_DIR, "dataset.json")

with open(dataset_path, encoding="utf-8") as f:
    dataset = json.load(f)
```

**影响**: Spider 数据集使用不同的 JSON 格式（`db_id` → `db_id`, `query` → `query_toks` 等），WikiSQL 格式更不同。直接切换数据集会导致字段读取失败。

**改造建议**: 增加数据集适配层（DatasetAdapter），根据数据集类型（BIRD/Spider/WikiSQL）自动映射字段名，或支持自定义字段映射配置。

---

### 1.6 metadata_enhance 流程依赖 BIRD 专属 CSV 描述文件

**文件**: `SlideSQL/metadata_enhance/step5_bird_description.py`  
**行号**: L1-100（整个文件）

**问题**: Step 5 专门从 BIRD 的 `database_description/` CSV 目录读取列描述，CSV 格式为 `original_column_name, column_name, column_description, data_format, value_description`。这是 BIRD 数据集独有的元数据格式，其他数据集不提供此类文件。

**代码片段**:
```python
# step5_bird_description.py L82-84
desc_dir = os.path.join(db_dir, db_id, "database_description")
if not os.path.isdir(desc_dir):
    continue
```

**影响**: 换数据集后，`bird_column_name`、`bird_column_description`、`bird_value_description`、`bird_value_mapping` 等关键字段全部缺失，导致 schema_retriever 的 n-gram 匹配、evidence linking、cell value linking 全部降级。

**改造建议**: 为不同数据集提供不同的描述增强步骤（如 Spider 可用 LLM 生成列描述），或将 step5 改为可选步骤，缺失时自动跳过并用 LLM 补充。

---

### 1.7 metadata_enhance Step 1 依赖 BIRD `schema.json` 格式

**文件**: `SlideSQL/metadata_enhance/step1_basic_ddl.py`  
**行号**: L24-25

**问题**: Step 1 从 BIRD 专属的 `schema.json` 读取表名、列名、PK/FK 信息，该 JSON 使用 `table_names_original`、`column_names_original`、`column_types`、`primary_keys`、`foreign_keys` 等 BIRD 专有字段。

**代码片段**:
```python
# step1_basic_ddl.py L24-25
SCHEMA_JSON = os.path.join(os.path.dirname(__file__), "..", "..", "benchmark", "dev", "schema.json")

# L48-52
table_names_original = db_info["table_names_original"]
column_names_original = db_info["column_names_original"]
column_types = db_info["column_types"]
primary_keys = db_info["primary_keys"]
foreign_keys = db_info["foreign_keys"]
```

**影响**: Spider 的 `tables.json` 格式不同（使用 `table_names_original` 但外键格式不同），WikiSQL 完全不同。直接切换数据集无法运行 metadata_enhance 流程。

**改造建议**: 增加数据集格式适配器，或改为直接从 SQLite 数据库的 `PRAGMA` 提取 DDL 信息（不依赖外部 JSON），这样任何 SQLite 数据库都能工作。

---

## 2. 🟡 中等 — 领域特定硬编码（需评估改造）

### 2.1 地址列顺序 `ADDRESS_COL_ORDER`（美国地址格式）

**文件**: `SlideSQL/agents/column_order_checker.py`  
**行号**: L9-18

**问题**: 硬编码了美国地址格式的标准顺序 `["street", "city", "state", "zip"]`，以及对应的列名匹配正则。对于非美国数据集（如中国地址：省/市/区/街道，或日本地址：郵便番号/都道府県/市区町村），此顺序和模式完全不适用。

**代码片段**:
```python
# column_order_checker.py L9-18
ADDRESS_COL_ORDER = ["street", "city", "state", "zip"]

ADDRESS_COL_PATTERNS = {
    "street": [r"\bstreet\b", r"\bmailstreet\b", r"\bstaddress\b", r"\baddress\b"],
    "city": [r"\bcity\b", r"\bmailcity\b"],
    "state": [r"\bstate\b", r"\bmailstate\b"],
    "zip": [r"\bzip\b", r"\bzipcode\b", r"\bmailzip\b", r"\bpostal\b"],
}
```

**影响**: 非美国数据集中如果有地址列，顺序检查会误判或完全失效。

**改造建议**: 将地址列顺序和模式提取为可配置项，或根据数据库 locale 自动选择。对于不涉及地址的数据集，此检查可安全跳过。

---

### 2.2 列名同义词映射 `synonyms`（California 学校专属）

**文件**: `SlideSQL/agents/column_order_checker.py`  
**行号**: L154-160

**问题**: `_check_question_column_order()` 函数中硬编码了一组列名同义词映射，如 `'school name'` → `['school name', 'name of school', 'names of schools', 'school']`，`'sname'` → `['school name', 'name of school']`。这些完全是 California 学校数据集的列名。

**代码片段**:
```python
# column_order_checker.py L154-160
synonyms = {
    'school name': ['school name', 'name of school', 'names of schools', 'school'],
    'sname': ['school name', 'name of school'],
    'phone': ['phone', 'phone number'],
    'website': ['website', 'website address', 'web address'],
    'open date': ['open date', 'opened', 'opening date'],
    'closed date': ['closed date', 'closed'],
}
```

**影响**: 换数据集后，问题中提到的列名无法匹配到 SELECT 列，导致问题顺序检查失效（但不会产生错误结果，只是跳过检查）。

**改造建议**: 基于 schema 元数据中的 `bird_column_description` 动态构建同义词表——如果某列的 description 包含其他列名，则建立映射。或提取为外部配置文件。

---

### 2.3 Prompt 中的数据集特定示例

**文件**: `SlideSQL/prompts/column_disambiguation.py`  
**行号**: L20-21, L26

**问题**: 列消歧 prompt 中的示例直接引用了 California 学校数据集的表名和列名（satscores, frpm, schools, CDSCode, cds, sname, School, NumTstTakr）。

**代码片段**:
```python
# column_disambiguation.py L20-21
# "if the question asks 'which school has the highest test takers' and satscores 
#  already has both `sname` (school name) and `NumTstTakr` (test taker count), 
#  use `satscores.sname` — do NOT JOIN schools just to get `schools.School`."

# L26
# "if the question is about SAT scores/test takers, prefer satscores columns; 
#  if about enrollment/meals, prefer frpm columns; if about school details/administration, 
#  prefer schools columns"
```

**影响**: LLM 看到这些示例后可能对其他数据集产生偏见，试图套用 satscores/frpm/schools 的模式。

**改造建议**: 将示例改为通用抽象描述，如 "if the question is about domain A, prefer table_a columns; if about domain B, prefer table_b columns"，或根据当前数据集动态生成示例。

---

### 2.4 Prompt 中的数据集特定值映射示例

**文件**: `SlideSQL/prompts/schema_retrieval.py`  
**行号**: L49

**问题**: Schema 检索 prompt 的规则中包含了一个 BIRD/California 数据集特定的值映射示例。

**代码片段**:
```python
# schema_retrieval.py L49
# "Check `note:` and `values:` for code-to-meaning mappings (e.g., DOC=31 means State Special Schools)."
```

**影响**: 影响较小，LLM 可能会过度关注 DOC 类型的编码列。但作为示例，它帮助 LLM 理解 `note:` 和 `values:` 的用法。

**改造建议**: 改为更通用的示例，如 "e.g., status=1 means Active"。

---

### 2.5 Prompt 中的数据集特定值引用

**文件**: `SlideSQL/prompts/sql_writing.py`  
**行号**: L19

**问题**: SQL 写作 prompt 中引用了 California 学校数据集的 DOC 编码值。

**代码片段**:
```python
# sql_writing.py L19
# "Numeric values unquoted: `DOC = 54` not `DOC = '54'`."
```

**影响**: 影响较小，但 LLM 可能误以为所有数据集都有类似的编码列。

**改造建议**: 改为通用示例，如 "Numeric values unquoted: `status = 1` not `status = '1'`"。

---

### 2.6 Prompt 中的数据集特定 JOIN 示例

**文件**: `SlideSQL/prompts/query_planning.py`  
**行号**: L35

**问题**: 查询规划 prompt 中的 LEFT JOIN 示例直接引用了 California 学校数据集的场景。

**代码片段**:
```python
# query_planning.py L35
# "LEFT JOIN: Use LEFT JOIN when the question asks about entities that MAY NOT have 
#  related data (e.g., 'schools and their SAT scores' — some schools may not have SAT data)."
```

**影响**: 影响较小，但示例不够通用。

**改造建议**: 改为通用示例，如 "e.g., 'customers and their orders' — some customers may not have orders"。

---

### 2.7 `_fix_count_star` 中主键列名后缀判断

**文件**: `SlideSQL/agents/sql_postprocessor.py`  
**行号**: L82-88

**问题**: `_fix_count_star()` 函数中通过列名后缀 `id` 或 `code` 来判断主键列，这是一种启发式规则，对 California 学校数据集有效（CDSCode, School_id 等），但对其他命名习惯的数据集可能失效。

**代码片段**:
```python
# sql_postprocessor.py L82-88
for jc in join_cols:
    if jc.lower().endswith("id") or jc.lower().endswith("code"):
        pk_col = jc
        break
if not pk_col:
    cols = t.get("columns", [])
    for c in cols:
        if isinstance(c, str) and (c.lower().endswith("id") or c.lower().endswith("code")):
            pk_col = c
            break
```

**影响**: 如果新数据集的主键列名不以 `id` 或 `code` 结尾（如 `pk`、`seq`、`number`），则 COUNT(*) 不会被替换为 COUNT(specific_column)。

**改造建议**: 优先使用 schema 元数据中的 `is_pk` 标记来识别主键列，而非依赖列名后缀启发式。

---

### 2.8 `_build_question_pattern_hints` 中的预聚合列检测

**文件**: `SlideSQL/agents/column_disambiguator.py`  
**行号**: L237-241

**问题**: 检测预聚合列时，通过列名中是否包含 `avg`、`average`、`scr`、`score`、`rate` 来判断，其中 `scr` 是 California 学校数据集 SAT 分数列的缩写习惯（如 AvgScrMath, AvgScrRead）。

**代码片段**:
```python
# column_disambiguator.py L237-241
if any(p in col_lower for p in ["avg", "average", "scr", "score", "rate"]) and cinfo.get("type", "").upper() in ("INTEGER", "REAL"):
    lines.append(f"- Column `{tname}.{cname}` appears to be a pre-aggregated value...")
```

**影响**: `scr` 这个模式过于特定，其他数据集不太可能有此缩写。而 `score` 和 `rate` 虽然通用，但也可能误判（如 `discount_rate` 不是预聚合值）。

**改造建议**: 移除 `scr` 模式，增加基于 schema 元数据中 `llm_column_category` 字段的判断（如果有 `pre_aggregated` 类别标记）。

---

## 3. 🟢 轻微 — 通用但可优化（低优先级）

### 3.1 `BENCHMARK_DEV_DIR` 路径硬编码

**文件**: 多个 agent 文件  
**行号**: `schema_retriever.py` L17-18, `sql_postprocessor.py` L12-13, `sql_executor.py` L10-11, `ex_evaluator.py` L10-11, `reflection.py` L12-13, `sql_generator.py` L13-14

**问题**: 多个 agent 文件中重复定义了 `BENCHMARK_DEV_DIR`，虽然都支持环境变量 `SLIDESQL_BENCHMARK_DIR` 覆盖，但默认值指向 `benchmark/dev`，且路径计算方式不一致（有的用 `Path`，有的用 `os.path`）。

**代码片段**:
```python
# schema_retriever.py L17-18
BENCHMARK_DEV_DIR = Path(__file__).resolve().parent.parent.parent / "benchmark" / "dev"
BENCHMARK_DEV_DIR = BENCHMARK_DEV_DIR.resolve()

# schema_loader.py L10-13
BENCHMARK_DEV_DIR = os.getenv(
    "SLIDESQL_BENCHMARK_DIR",
    os.path.join(os.path.dirname(__file__), "..", "..", "benchmark", "dev"),
)
```

**影响**: 路径计算方式不统一，且 `schema_retriever.py` 等文件不支持环境变量覆盖。切换数据集目录时需要修改多处代码。

**改造建议**: 统一在 `config/settings.py` 中定义一次 `BENCHMARK_DEV_DIR`，所有 agent 从该处导入，且统一支持环境变量覆盖。

---

### 3.2 `STOPWORDS` 集合（英文专属）

**文件**: `SlideSQL/agents/schema_retriever.py`  
**行号**: L20-40

**问题**: 停用词集合完全基于英文，对中文/日文/其他语言的问题无效。

**代码片段**:
```python
# schema_retriever.py L20-40
STOPWORDS = {
    "the", "a", "an", "is", "are", "was", "were", "be", "been", "being",
    "have", "has", "had", "do", "does", "did", "will", "would", "could",
    ...
}
```

**影响**: 如果数据集的问题是非英文的，tokenization 和 n-gram 匹配会包含大量噪声词。

**改造建议**: 根据问题语言动态选择停用词表，或使用多语言停用词库（如 NLTK 的 stopwords）。

---

### 3.3 `_tokenize` 函数（英文分词）

**文件**: `SlideSQL/agents/schema_retriever.py`  
**行号**: L43-46

**问题**: 分词函数使用 `[a-z0-9_]+` 正则，只能处理英文和数字，无法处理中文、日文等 CJK 字符。

**代码片段**:
```python
# schema_retriever.py L43-46
def _tokenize(text: str) -> list[str]:
    text = text.lower()
    tokens = re.findall(r"[a-z0-9_]+", text)
    return [t for t in tokens if t not in STOPWORDS and t not in PUNKS and len(t) > 1]
```

**影响**: CJK 语言的问题无法被正确分词，schema linking 完全失效。

**改造建议**: 增加语言检测，对 CJK 文本使用 jieba/MeCab 等分词器。

---

### 3.4 SQLite 专属的 SQL 方言

**文件**: 多个 prompt 文件和 agent 文件

**问题**: 整个流程假设数据库为 SQLite，包括 `sqlite3.connect()`、`PRAGMA table_info()`、`STRFTIME` 日期函数、`CAST(...AS REAL)` 等。如果目标数据库是 MySQL/PostgreSQL，所有执行和验证逻辑都需要修改。

**影响**: 无法直接用于非 SQLite 数据集。

**改造建议**: 抽象数据库连接层，支持多种数据库后端。这是较大的架构改动，优先级取决于是否需要支持多数据库。

---

### 3.5 `_parse_value_description` 中的排除词

**文件**: `SlideSQL/agents/schema_retriever.py` L155, `SlideSQL/agents/schema_loader.py` L175

**问题**: 解析值描述时硬编码了一组排除词 `"y", "n", "not useful", "unuseful", "same as 1"`，这些是 BIRD 数据集中常见的低质量描述。

**代码片段**:
```python
# schema_retriever.py L155
if display_val and len(display_val) > 2 and display_val.lower() not in (
    "y", "n", "not useful", "unuseful", "same as 1"
):
```

**影响**: 影响较小，其他数据集可能有不同的低质量描述模式。

**改造建议**: 提取为配置项，或增加更通用的质量过滤规则（如描述长度 < 3 个字符且非数字）。

---

### 3.6 `AGENT_TEMPERATURES` 中的模型名硬编码

**文件**: `SlideSQL/config/settings.py`  
**行号**: L18-23

**问题**: 温度配置中的 key 是 agent 步骤名，虽然不是数据集特定的，但如果新增或重命名 agent 步骤，需要同步修改此处。

**代码片段**:
```python
# settings.py L18-23
AGENT_TEMPERATURES = {
    "schema_retriever": 0,
    "sql_generation": 0,
    "sql_revision": 0,
    "sql_validator": 0,
    "reflection": 0,
}
```

**影响**: 影响较小，新增 agent 时容易遗漏。

**改造建议**: 提供默认温度值，未配置的 agent 自动使用默认值。

---

### 3.7 `LLM_MODEL_CONFIG` 中的模型配置

**文件**: `SlideSQL/config/settings.py`  
**行号**: L25-40

**问题**: 硬编码了几个特定模型的上下文长度和 tokenizer 名称，新增模型需要手动添加。

**代码片段**:
```python
# settings.py L25-40
LLM_MODEL_CONFIG = {
    "deepseek-ai/DeepSeek-V3.1-Terminus": {
        "max_context_tokens": 65536,
        "tokenizer_name": "cl100k_base",
    },
    "deepseek-ai/DeepSeek-V3": {
        "max_context_tokens": 65536,
        "tokenizer_name": "cl100k_base",
    },
    "gpt-4o": {
        "max_context_tokens": 128000,
        "tokenizer_name": "o200k_base",
    },
    ...
}
```

**影响**: 使用未列出的模型时，会回退到 `DEFAULT_MODEL_CONFIG`，可能导致 token 计数不准确。

**改造建议**: 支持通过环境变量或配置文件添加模型配置，或通过 API 自动获取模型上下文长度。

---

## 4. 汇总表

| # | 严重度 | 文件 | 行号 | 硬编码内容 | 泛化影响 |
|---|--------|------|------|-----------|---------|
| 1.1 | 🔴严重 | column_disambiguator.py | L279-280 | `base_map` 列名同义词映射 | 一致冗余列合并失效 |
| 1.2 | 🔴严重 | schema_retriever.py | L288 | `.CDSCode`/`.cds` 排除 | FK 列被误判为不一致 |
| 1.3 | 🔴严重 | schema_retriever.py | L295-300 | `geo_col_map` 地理概念映射 | evidence 地理概念无法识别 |
| 1.4 | ~~🔴严重~~ ✅已修复 | llm_io.py | L57 | `"bird_dev"` 文件名前缀 | ~~日志文件名混淆~~ → 已参数化 |
| 1.5 | ~~🔴严重~~ ✅已修复 | server.py | L262 | `dataset.json` + BIRD 字段格式 | ~~数据集加载失败~~ → 已支持多数据集 |
| 1.6 | 🔴严重 | step5_bird_description.py | 全文件 | BIRD CSV 描述格式依赖 | 列描述元数据缺失 |
| 1.7 | 🔴严重 | step1_basic_ddl.py | L24-25, L48-52 | BIRD schema.json 格式依赖 | DDL 提取无法运行 |
| 2.1 | 🟡中等 | column_order_checker.py | L9-18 | 美国地址列顺序 | 地址列顺序检查失效 |
| 2.2 | 🟡中等 | column_order_checker.py | L154-160 | 列名同义词映射 | 问题顺序检查失效 |
| 2.3 | ~~🟡中等~~ ✅已修复 | column_disambiguation.py (prompt) | L20-21, L26 | satscores/frpm/schools 示例 | ~~LLM 产生数据集偏见~~ → Spider prompt 已隔离 |
| 2.4 | ~~🟡中等~~ ✅已修复 | schema_retrieval.py (prompt) | L49 | DOC=31 示例 | ~~LLM 过度关注编码列~~ → Spider prompt 已隔离 |
| 2.5 | ~~🟡中等~~ ✅已修复 | sql_writing.py (prompt) | L19 | DOC=54 示例 | ~~LLM 误判编码列~~ → Spider prompt 已隔离 |
| 2.6 | ~~🟡中等~~ ✅已修复 | query_planning.py (prompt) | L35 | schools/SAT scores 示例 | ~~示例不够通用~~ → Spider prompt 已隔离 |
| 2.7 | 🟡中等 | sql_postprocessor.py | L82-88 | `id`/`code` 后缀判断主键 | COUNT(*)替换失效 |
| 2.8 | 🟡中等 | column_disambiguator.py | L237-241 | `scr` 预聚合列检测 | 误判或漏判预聚合列 |
| 3.1 | 🟢轻微 | 多个 agent 文件 | 多处 | `BENCHMARK_DEV_DIR` 重复定义 | 路径管理不统一 |
| 3.2 | 🟢轻微 | schema_retriever.py | L20-40 | 英文停用词 | 非英文问题匹配降级 |
| 3.3 | 🟢轻微 | schema_retriever.py | L43-46 | 英文分词 | CJK 问题无法分词 |
| 3.4 | 🟢轻微 | 多个文件 | 多处 | SQLite 方言假设 | 非 SQLite 数据库无法执行 |
| 3.5 | 🟢轻微 | schema_retriever.py, schema_loader.py | L155, L175 | 值描述排除词 | 低质量描述过滤不完整 |
| 3.6 | 🟢轻微 | settings.py | L18-23 | agent 温度配置 | 新增 agent 需手动配置 |
| 3.7 | 🟢轻微 | settings.py | L25-40 | 模型配置硬编码 | 新模型 token 计数不准 |

---

## 5. 泛化改造优先级建议

### 第一优先级（阻塞泛化）
1. **统一 `BENCHMARK_DEV_DIR`**：集中到 `config/settings.py`，所有 agent 统一导入
2. **移除 `base_map` 硬编码**：改为基于 schema 元数据自动推导同义列
3. **移除 `.CDSCode`/`.cds` 硬编码**：改为基于 `is_fk` 标记动态排除
4. **移除 `geo_col_map` 硬编码**：改为基于列描述动态构建
5. **数据集适配层**：支持 BIRD/Spider/WikiSQL 等不同格式的数据集加载

### 第二优先级（提升通用性）
6. **Prompt 示例通用化**：将所有数据集特定示例替换为通用抽象示例
7. **`make_filename` 参数化**：日志文件名前缀改为可配置
8. **主键识别改进**：优先使用 `is_pk` 标记而非列名后缀启发式
9. **地址列顺序可配置化**：支持不同地区的地址格式

### 第三优先级（长期优化）
10. **多语言支持**：分词和停用词支持 CJK 等语言
11. **多数据库支持**：抽象数据库连接层
12. **metadata_enhance 通用化**：支持从不同来源获取列描述
