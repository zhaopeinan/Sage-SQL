"""
Step 9: 基础DDL增强 — 补充表级和列级的基础元数据

新增字段:
- 表级: row_count (行数), primary_key (复合主键列表), referenced_by (反向FK引用), description (LLM表描述)
- 列级: not_null (是否非空), default_value (默认值)

读取现有 JSON，增加字段后写回。
"""

import json
import os
import re
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

DDL_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "benchmark", "dev", "dev_ddl")
DB_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "benchmark", "dev", "dev_databases")

from SlideSQL.metadata_enhance.llm_parallel import (
    LLMKeyRotator,
    create_client,
    get_llm_concurrency,
)


def get_table_pragma_info(db_path: str, table_name: str) -> dict:
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()

    cursor.execute(f"PRAGMA table_info(`{table_name}`)")
    pragma_rows = cursor.fetchall()

    columns_info = {}
    pk_cols = []
    for row in pragma_rows:
        cid, name, col_type, notnull, dflt_value, pk = row
        columns_info[name] = {
            "not_null": bool(notnull),
            "default_value": dflt_value,
        }
        if pk > 0:
            pk_cols.append((pk, name))

    pk_cols.sort(key=lambda x: x[0])
    primary_key = [name for _, name in pk_cols]

    conn.close()
    return {
        "columns_info": columns_info,
        "primary_key": primary_key,
    }


def get_row_count(db_path: str, table_name: str) -> int:
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    cursor.execute(f"SELECT COUNT(*) FROM `{table_name}`")
    count = cursor.fetchone()[0]
    conn.close()
    return count


def compute_referenced_by(data: dict) -> dict:
    referenced_by = {}
    for table_name, table_info in data["tables"].items():
        for col_name, col_info in table_info["columns"].items():
            if col_info.get("is_fk") and col_info.get("fk_reference"):
                ref = col_info["fk_reference"]
                if "." in ref:
                    ref_table, ref_col = ref.split(".", 1)
                else:
                    ref_table = ref
                    ref_col = col_name

                if ref_table not in referenced_by:
                    referenced_by[ref_table] = []
                referenced_by[ref_table].append(f"{table_name}.{col_name}->{ref_col}")

    return referenced_by


def build_enriched_ddl_for_llm(data: dict) -> str:
    parts = []
    for table_name, table_info in data["tables"].items():
        cols = []
        pk_cols = []
        for col_name, col_info in table_info["columns"].items():
            col_line = f"    {col_name} {col_info.get('type', 'TEXT')}"
            annotations = []
            if col_info.get("is_pk"):
                annotations.append("PK")
                pk_cols.append(col_name)
            if col_info.get("is_fk") and col_info.get("fk_reference"):
                annotations.append(f"FK->{col_info['fk_reference']}")
            if col_info.get("not_null"):
                annotations.append("NOT NULL")
            bird_desc = col_info.get("bird_column_description")
            if bird_desc:
                annotations.append(f"desc:{bird_desc}")
            llm_fmt = col_info.get("llm_format_description")
            if llm_fmt:
                annotations.append(f"fmt:{llm_fmt}")
            sample = col_info.get("sample_values")
            if sample:
                s = json.dumps(sample[:3], ensure_ascii=False)
                annotations.append(f"sample:{s}")
            if annotations:
                col_line += "  -- " + ", ".join(annotations)
            cols.append(col_line)
        if pk_cols:
            cols.append(f"    PRIMARY KEY ({', '.join(pk_cols)})")
        parts.append(f"CREATE TABLE {table_name} (\n" + ",\n".join(cols) + "\n);")
    return "\n\n".join(parts)


def generate_table_descriptions_with_llm(rotator: LLMKeyRotator, db_id: str, data: dict) -> dict:
    ddl_text = build_enriched_ddl_for_llm(data)

    prompt = f"""You are a database expert. Given the database schema below (with column annotations), generate a brief description for each table.

Database: {db_id}

Schema:
{ddl_text}

Rules:
1. Each description should be 1-2 sentences explaining the table's purpose and what kind of data it stores.
2. Use the column annotations (PK, FK, desc, fmt, sample) to understand the table's role.
3. Output a JSON object where keys are table names and values are description strings.
4. Output ONLY the JSON object, nothing else.

Example:
```json
{{"orders": "Stores customer purchase orders with payment and shipping details", "customers": "Contains customer demographic and contact information"}}
```

Now generate descriptions:
"""

    for attempt in range(3):
        cfg = rotator.next_config()
        client = create_client(cfg)
        try:
            response = client.chat.completions.create(
                model=cfg.model,
                messages=[{"role": "user", "content": prompt}],
                temperature=0.1,
            )
            result = response.choices[0].message.content

            match = re.search(r"```json\s*(.*?)\s*```", result, re.DOTALL)
            if match:
                return json.loads(match.group(1).strip())

            try:
                return json.loads(result.strip())
            except json.JSONDecodeError:
                continue
        except Exception as e:
            print(
                f"  [RETRY {attempt+1}/3] LLM call failed "
                f"(key#{cfg.key_index + 1}): {e}"
            )
            time.sleep(2)

    return {}


def process_json_file(json_path: str, db_dir: str, rotator: LLMKeyRotator) -> tuple[str, int, int]:
    with open(json_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    db_id = data["db_id"]
    db_path = os.path.join(db_dir, db_id, f"{db_id}.sqlite")
    if not os.path.exists(db_path):
        print(f"[SKIP] {db_id}: SQLite not found")
        return db_id, 0, 0

    print(f"[Processing] {db_id} ...")

    for table_name, table_info in data["tables"].items():
        pragma_info = get_table_pragma_info(db_path, table_name)
        row_count = get_row_count(db_path, table_name)

        table_info["row_count"] = row_count
        table_info["primary_key"] = pragma_info["primary_key"]

        for col_name, col_pragma in pragma_info["columns_info"].items():
            if col_name in table_info["columns"]:
                table_info["columns"][col_name]["not_null"] = col_pragma["not_null"]
                table_info["columns"][col_name]["default_value"] = col_pragma["default_value"]

    referenced_by = compute_referenced_by(data)
    for table_name in data["tables"]:
        data["tables"][table_name]["referenced_by"] = referenced_by.get(table_name, [])

    table_descriptions = generate_table_descriptions_with_llm(rotator, db_id, data)
    for table_name, desc in table_descriptions.items():
        if table_name in data["tables"]:
            data["tables"][table_name]["description"] = desc

    for table_name in data["tables"]:
        if "description" not in data["tables"][table_name]:
            data["tables"][table_name]["description"] = ""

    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)

    table_count = len(data["tables"])
    desc_count = sum(1 for t in data["tables"].values() if t.get("description"))
    print(f"  -> {table_count} tables, {desc_count} with descriptions")
    return db_id, table_count, desc_count


def main():
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(__file__), "..", "..", ".env"))

    ddl_dir = os.path.abspath(DDL_DIR)
    db_dir = os.path.abspath(DB_DIR)
    json_files = sorted(f for f in os.listdir(ddl_dir) if f.endswith(".json"))
    json_paths = [os.path.join(ddl_dir, f) for f in json_files]

    rotator = LLMKeyRotator.from_env()
    concurrency = min(get_llm_concurrency(default=9), max(1, len(json_paths)))
    print(f"[INFO] llm keys={rotator.key_count}, concurrency={concurrency}")

    if concurrency == 1:
        for json_path in json_paths:
            process_json_file(json_path, db_dir, rotator)
    else:
        with ThreadPoolExecutor(max_workers=concurrency) as executor:
            futures = [executor.submit(process_json_file, p, db_dir, rotator) for p in json_paths]
            for future in as_completed(futures):
                try:
                    future.result()
                except Exception as e:
                    print(f"[ERROR] processing failed: {e}")

    print("\n[Done] All databases processed.")


if __name__ == "__main__":
    main()
