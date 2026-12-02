"""
Step 6: LLM列级业务语义增强 — 为每列生成 Format/语义描述 + 字段类别分类

参考 MCI-SQL 的 enhance_schema_with_column_description 和 XiYan-DBDescGen 的 fields_category，
对每个表:
1. 基于规则为每列分类: Code / Enum / DateTime / Text / Measure
2. 收集该表所有列的丰富元数据（类型、采样值、BIRD描述、枚举映射、单位、统计量等）
3. 调用 LLM 生成每列的 Format + 语义描述
4. 为每列增加 llm_column_category 和 llm_format_description 字段

字段类别定义 (参考 XiYan-DBDescGen):
- Code: 标识符/编码列 (如 account_id, CDSCode)
- Enum: 低基数枚举列 (如 status, frequency)
- DateTime: 日期时间列
- Text: 自由文本列 (如 name, description)
- Measure: 可聚合的度量值列 (如 amount, salary)

读取现有 JSON，增加字段后写回。
"""

import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

DDL_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "benchmark", "dev", "dev_ddl")
DB_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "benchmark", "dev", "dev_databases")

NUMERIC_TYPES = {"INTEGER", "INT", "REAL", "FLOAT", "DOUBLE", "NUMERIC", "DECIMAL", "BIGINT", "SMALLINT", "TINYINT", "MEDIUMINT"}
DATE_TYPES = {"DATE", "DATETIME", "TIMESTAMP", "TIME"}
TEXT_TYPES = {"TEXT", "VARCHAR", "CHAR", "CLOB", "STRING"}

ENUM_UNIQUE_THRESHOLD = 20

PROMPT_TEMPLATE = """You are a database expert. For each table column, given its metadata and sample data, generate a concise description covering:
1. **Format**: How the value is constructed (pattern, structure, encoding)
2. **Semantics**: What the column represents in business context

# Rules:
1. Output a JSON object where keys are column names and values are description strings.
2. Each description should be under 30 words, combining format and semantics.
3. For Code/identifier columns, focus on structure (e.g., "14-digit code: first 2 = county, next 5 = district, last 7 = school").
4. For Enum columns, describe the value set briefly (e.g., "Czech frequency codes: POPLATEK MESICNE=monthly, POPLATEK TYDNE=weekly, POPLATEK PO OBRATU=per-turnover").
5. For DateTime columns, specify the format pattern (e.g., "ISO 8601 date YYYY-MM-DD").
6. For Measure columns, include unit and precision (e.g., "Loan amount in Czech koruna, whole numbers").
7. For Text columns, describe the content pattern (e.g., "Person names in Title Case, format: First Last").
8. Do NOT output anything besides the JSON object.

# Example

Input columns metadata:
{{
  "student_id": {{"type": "CHAR(10)", "category": "Code", "is_pk": true, "sample": ["2023001001", "2023001002", "2023001003"]}},
  "name": {{"type": "VARCHAR(50)", "category": "Text", "sample": ["John Smith", "Alice Johnson", "Michael Brown"]}},
  "birth_date": {{"type": "DATE", "category": "DateTime", "sample": ["2004-05-12", "2003-11-23", "2005-07-19"]}},
  "gpa": {{"type": "REAL", "category": "Measure", "sample": ["3.5", "3.8", "2.9"], "range": {{"min": 0.0, "max": 4.0}}}},
  "status": {{"type": "TEXT", "category": "Enum", "distinct_values": ["active", "inactive", "graduated"], "value_mapping": {{"active": "Currently enrolled", "inactive": "Not enrolled", "graduated": "Completed degree"}}}}
}}

Expected output:
```json
{{
  "student_id": "10-digit code: first 4 digits = admission year, last 6 = serial number",
  "name": "Person name in Title Case format: First Last",
  "birth_date": "ISO 8601 date YYYY-MM-DD",
  "gpa": "Grade point average on 0.0-4.0 scale, one decimal place",
  "status": "Enrollment status: active=Currently enrolled, inactive=Not enrolled, graduated=Completed degree"
}}
```

Now process the following columns:

Table: {table_name}
Columns metadata:
{columns_metadata}

Output:
"""

from sage_sql.metadata_enhance.llm_parallel import (
    LLMKeyRotator,
    create_client,
    get_llm_concurrency,
)


def classify_column(col_name: str, col_info: dict) -> str:
    col_type = col_info.get("type", "TEXT").upper().strip()
    distribution = col_info.get("distribution", {})
    unique_count = distribution.get("unique_count", 0)
    total_count = distribution.get("total_count", 1)
    unique_ratio = distribution.get("unique_ratio", 0)
    is_pk = col_info.get("is_pk", False)
    is_fk = col_info.get("is_fk", False)

    for dt in DATE_TYPES:
        if col_type.startswith(dt):
            return "DateTime"

    is_numeric = False
    for nt in NUMERIC_TYPES:
        if col_type.startswith(nt):
            is_numeric = True
            break

    if is_pk or is_fk:
        if is_numeric and unique_ratio > 0.5:
            return "Code"

    if unique_count <= ENUM_UNIQUE_THRESHOLD and unique_count > 0:
        if not is_numeric:
            return "Enum"
        if is_numeric and unique_count <= 10 and unique_ratio < 0.05:
            return "Enum"

    if is_numeric:
        if unique_ratio > 0.3:
            return "Measure"
        if unique_count > ENUM_UNIQUE_THRESHOLD:
            return "Measure"

    name_lower = col_name.lower()
    id_patterns = ["_id", "id_", "code", "no", "num", "key", "cds"]
    for p in id_patterns:
        if name_lower.endswith(p) or name_lower.startswith(p):
            if unique_ratio > 0.5:
                return "Code"

    return "Text"


def build_columns_metadata(table_name: str, table_info: dict) -> dict:
    result = {}
    for col_name, col_info in table_info["columns"].items():
        meta = {
            "type": col_info.get("type", "TEXT"),
            "category": col_info.get("llm_column_category", "Text"),
        }

        if col_info.get("is_pk"):
            meta["is_pk"] = True
        if col_info.get("is_fk"):
            meta["is_fk"] = True
            fk_ref = col_info.get("fk_reference")
            if fk_ref:
                meta["fk_reference"] = fk_ref

        sample = col_info.get("sample_values")
        if sample:
            meta["sample"] = sample

        distinct = col_info.get("distinct_values")
        if distinct:
            meta["distinct_values"] = distinct

        bird_desc = col_info.get("bird_column_description")
        if bird_desc:
            meta["bird_description"] = bird_desc

        bird_name = col_info.get("bird_column_name")
        if bird_name and bird_name != col_name:
            meta["bird_name"] = bird_name

        value_mapping = col_info.get("bird_value_mapping")
        if value_mapping:
            meta["value_mapping"] = value_mapping

        unit = col_info.get("bird_unit")
        if unit:
            meta["unit"] = unit

        value_desc = col_info.get("bird_value_description")
        if value_desc:
            meta["value_description"] = value_desc

        data_range = col_info.get("data_range")
        if data_range:
            range_info = {}
            for k in ["min", "max", "avg", "p50"]:
                if k in data_range:
                    range_info[k] = data_range[k]
            if range_info:
                meta["range"] = range_info

        distribution = col_info.get("distribution", {})
        unique_count = distribution.get("unique_count")
        if unique_count is not None:
            meta["unique_count"] = unique_count

        result[col_name] = meta

    return result


def extract_json_descriptions(llm_response: str) -> dict:
    json_match = re.search(r"```json\s*(.*?)\s*```", llm_response, re.DOTALL | re.IGNORECASE)
    if json_match:
        try:
            return json.loads(json_match.group(1))
        except json.JSONDecodeError:
            pass

    try:
        return json.loads(llm_response)
    except json.JSONDecodeError:
        pass

    return {}


def call_llm_with_retry(rotator: LLMKeyRotator, prompt: str, max_retries: int = 3) -> str:
    for attempt in range(max_retries):
        cfg = rotator.next_config()
        client = create_client(cfg)
        try:
            response = client.chat.completions.create(
                model=cfg.model,
                messages=[{"role": "user", "content": prompt}],
                temperature=0.1,
            )
            return response.choices[0].message.content
        except Exception as e:
            print(
                f"    [RETRY {attempt+1}/{max_retries}] "
                f"LLM call failed (key#{cfg.key_index + 1}): {e}"
            )
            time.sleep(2)
    return ""


BATCH_COLUMN_THRESHOLD = 40
BATCH_SIZE = 30


def _process_table_in_batches(rotator: LLMKeyRotator, table_name: str, table_info: dict) -> tuple[int, int]:
    """对单张表生成 llm_format_description，列数超过阈值时拆批处理"""
    col_names = list(table_info["columns"].keys())
    col_count = len(col_names)

    if col_count <= BATCH_COLUMN_THRESHOLD:
        columns_metadata = build_columns_metadata(table_name, table_info)
        prompt = PROMPT_TEMPLATE.format(
            table_name=table_name,
            columns_metadata=json.dumps(columns_metadata, indent=2, ensure_ascii=False),
        )
        llm_response = call_llm_with_retry(rotator, prompt)

        if not llm_response:
            for col_info in table_info["columns"].values():
                col_info["llm_format_description"] = None
            return 0, col_count

        descriptions = extract_json_descriptions(llm_response)
        matched = 0
        for col_name, col_info in table_info["columns"].items():
            desc = descriptions.get(col_name)
            col_info["llm_format_description"] = desc
            if desc:
                matched += 1
        return matched, col_count - matched

    # 列数超过阈值，拆批处理
    total_matched = 0
    total_unmatched = 0
    num_batches = (col_count + BATCH_SIZE - 1) // BATCH_SIZE
    print(f"  {table_name}: {col_count}列 > {BATCH_COLUMN_THRESHOLD}阈值, 拆分{num_batches}批处理")

    for batch_idx in range(num_batches):
        start = batch_idx * BATCH_SIZE
        end = min(start + BATCH_SIZE, col_count)
        batch_cols = col_names[start:end]

        batch_table_info = {"columns": {c: table_info["columns"][c] for c in batch_cols}}
        columns_metadata = build_columns_metadata(table_name, batch_table_info)
        prompt = PROMPT_TEMPLATE.format(
            table_name=table_name,
            columns_metadata=json.dumps(columns_metadata, indent=2, ensure_ascii=False),
        )
        llm_response = call_llm_with_retry(rotator, prompt)

        if not llm_response:
            for c in batch_cols:
                table_info["columns"][c]["llm_format_description"] = None
            total_unmatched += len(batch_cols)
            print(f"    批次{batch_idx+1}/{num_batches} (列{start+1}-{end}): LLM返回空")
            continue

        descriptions = extract_json_descriptions(llm_response)
        matched = 0
        for c in batch_cols:
            desc = descriptions.get(c)
            table_info["columns"][c]["llm_format_description"] = desc
            if desc:
                matched += 1
        unmatched = len(batch_cols) - matched
        total_matched += matched
        total_unmatched += unmatched
        print(f"    批次{batch_idx+1}/{num_batches} (列{start+1}-{end}): matched={matched}, unmatched={unmatched}")

    return total_matched, total_unmatched


def process_json_file(json_path: str, rotator: LLMKeyRotator) -> tuple[str, int, int]:
    with open(json_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    db_id = data["db_id"]
    print(f"[Processing] {db_id} ...")

    total_category = {}
    total_matched = 0
    total_unmatched = 0

    for table_name, table_info in data["tables"].items():
        for col_name, col_info in table_info["columns"].items():
            category = classify_column(col_name, col_info)
            col_info["llm_column_category"] = category
            total_category[category] = total_category.get(category, 0) + 1

        matched, unmatched = _process_table_in_batches(rotator, table_name, table_info)
        total_matched += matched
        total_unmatched += unmatched
        col_count = len(table_info["columns"])
        if col_count <= BATCH_COLUMN_THRESHOLD:
            print(f"  {table_name}: matched={matched}, unmatched={unmatched}")

    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)

    cat_str = ", ".join(f"{k}={v}" for k, v in sorted(total_category.items()))
    print(f"  -> categories: {cat_str}")
    print(f"  -> llm_format: matched={total_matched}, unmatched={total_unmatched}")
    return db_id, total_matched, total_unmatched


def main():
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(__file__), "..", "..", ".env"))

    ddl_dir = os.path.abspath(DDL_DIR)
    json_files = sorted(f for f in os.listdir(ddl_dir) if f.endswith(".json"))
    json_paths = [os.path.join(ddl_dir, f) for f in json_files]

    rotator = LLMKeyRotator.from_env()
    concurrency = min(get_llm_concurrency(default=9), max(1, len(json_paths)))
    print(f"[INFO] llm keys={rotator.key_count}, concurrency={concurrency}")

    if concurrency == 1:
        for json_path in json_paths:
            process_json_file(json_path, rotator)
    else:
        with ThreadPoolExecutor(max_workers=concurrency) as executor:
            futures = [executor.submit(process_json_file, p, rotator) for p in json_paths]
            for future in as_completed(futures):
                try:
                    future.result()
                except Exception as e:
                    print(f"[ERROR] processing failed: {e}")

    print("\n[Done] All databases processed.")


if __name__ == "__main__":
    main()
