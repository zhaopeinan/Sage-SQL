"""
Step 8: 冗余列检测与一致性验证

对每个数据库:
1. 用 LLM 识别语义相同但分布在不同表中的冗余列（传入丰富列元数据）
2. 通过 SQL JOIN 验证冗余列的数据一致性（优先使用 FK 关系作为 JOIN key）
3. 分类为: consistency_redundant (数据一致) / inconsistency_redundant (数据不一致)
4. 为每列附加列级冗余信息 (redundant_with)

为 JSON 增加:
- db_level.redundant_columns.consistency: [[col1, col2, key1, key2], ...]
- db_level.redundant_columns.inconsistency: [[col1, col2, key1, key2], ...]
- column_level.redundant_with: [col, ...] (与该列冗余的其他列)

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


def build_enriched_schema(data: dict) -> str:
    parts = []
    for table_name, table_info in data["tables"].items():
        cols = []
        pk_cols = []
        for col_name, col_info in table_info["columns"].items():
            col_str = f"    {col_name} {col_info.get('type', 'TEXT')}"
            annotations = []
            if col_info.get("is_pk"):
                annotations.append("PK")
                pk_cols.append(col_name)
            if col_info.get("is_fk") and col_info.get("fk_reference"):
                annotations.append(f"FK->{col_info['fk_reference']}")
            bird_desc = col_info.get("bird_column_description")
            if bird_desc:
                annotations.append(f"desc:{bird_desc}")
            bird_vm = col_info.get("bird_value_mapping")
            if bird_vm:
                vm_str = json.dumps(bird_vm, ensure_ascii=False)
                if len(vm_str) > 80:
                    vm_str = vm_str[:77] + "..."
                annotations.append(f"values:{vm_str}")
            sample = col_info.get("sample_values")
            if sample:
                s = json.dumps(sample[:3], ensure_ascii=False)
                annotations.append(f"sample:{s}")
            distinct = col_info.get("distinct_values")
            if distinct and len(distinct) <= 10:
                annotations.append(f"distinct:{json.dumps(distinct, ensure_ascii=False)}")
            if annotations:
                col_str += "  -- " + ", ".join(annotations)
            cols.append(col_str)
        if pk_cols:
            cols.append(f"    PRIMARY KEY ({', '.join(pk_cols)})")
        parts.append(f"CREATE TABLE {table_name} (\n" + ",\n".join(cols) + "\n);")
    return "\n\n".join(parts)


def build_fk_join_map(data: dict) -> dict:
    fk_map = {}
    for table_name, table_info in data["tables"].items():
        for col_name, col_info in table_info["columns"].items():
            fk_ref = col_info.get("fk_reference")
            if fk_ref:
                ref_parts = fk_ref.split(".")
                if len(ref_parts) == 2:
                    ref_table, ref_col = ref_parts
                    fk_map[(table_name, ref_table)] = {
                        "left_key": f"{table_name}.{col_name}",
                        "right_key": f"{ref_table}.{ref_col}",
                    }
                    fk_map[(ref_table, table_name)] = {
                        "left_key": f"{ref_table}.{ref_col}",
                        "right_key": f"{table_name}.{col_name}",
                    }
    return fk_map


def identify_redundant_columns(rotator: LLMKeyRotator, db_id: str, schema: str) -> list:
    prompt = f"""You are a database expert. Given the database schema below, identify pairs of columns across different tables that represent the same real-world attribute (semantically redundant columns).

Database: {db_id}

Schema (with annotations):
{schema}

Rules:
1. Only identify columns from DIFFERENT tables (not within the same table).
2. The columns must represent the same real-world concept (e.g., both store district IDs, both store player names).
3. For each pair, provide the JOIN keys that connect the two tables.
4. Output a JSON array: [["table1.column1", "table2.column2", "table1.join_key", "table2.join_key"], ...]
5. If no redundant columns exist, output an empty array [].
6. Output ONLY the JSON array, nothing else.

Example output:
```json
[["orders.customer_id", "customers.customer_id", "orders.customer_id", "customers.customer_id"], ["orders.region", "regions.name", "orders.customer_id", "regions.region_id"]]
```

Now identify redundant columns:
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

    return []


def fix_join_keys_with_fk(redundant_items: list, fk_map: dict) -> list:
    fixed = []
    for item in redundant_items:
        if len(item) != 4:
            continue

        col1_parts = item[0].split(".")
        col2_parts = item[1].split(".")
        if len(col1_parts) < 2 or len(col2_parts) < 2:
            fixed.append(item)
            continue

        table1, table2 = col1_parts[0], col2_parts[0]
        fk_info = fk_map.get((table1, table2))

        if fk_info:
            fixed_item = [item[0], item[1], fk_info["left_key"], fk_info["right_key"]]
            fixed.append(fixed_item)
        else:
            fixed.append(item)

    return fixed


def check_consistency(db_path: str, redundant_items: list) -> tuple:
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()

    consistency_list = []
    inconsistency_list = []

    for item in redundant_items:
        if len(item) < 4:
            continue

        try:
            col1_parts = item[0].split(".")
            col2_parts = item[1].split(".")
            key1_parts = item[2].split(".")
            key2_parts = item[3].split(".")

            if len(col1_parts) < 2 or len(col2_parts) < 2 or len(key1_parts) < 2 or len(key2_parts) < 2:
                continue

            table1, column1 = col1_parts[0], col1_parts[1]
            table2, column2 = col2_parts[0], col2_parts[1]
            key1_table, key1 = key1_parts[0], key1_parts[1]
            key2_table, key2 = key2_parts[0], key2_parts[1]

            t1 = f"`{table1}`"
            t2 = f"`{table2}`"
            c1 = f"`{column1}`"
            c2 = f"`{column2}`"
            k1 = f"`{key1}`"
            k2 = f"`{key2}`"

            if table1 == table2:
                sql = (
                    f"SELECT COUNT(*) FROM `{table1}` a "
                    f"WHERE a.{c1} IS NOT NULL AND a.{c2} IS NOT NULL AND a.{c1} <> a.{c2}"
                )
            else:
                sql = (
                    f"SELECT COUNT(*) FROM {t1} a "
                    f"JOIN {t2} b ON a.{k1} = b.{k2} "
                    f"WHERE a.{c1} IS NOT NULL AND b.{c2} IS NOT NULL AND a.{c1} <> b.{c2}"
                )

            cursor.execute(sql)
            mismatch_count = cursor.fetchone()[0]

            if mismatch_count == 0:
                consistency_list.append(item)
            else:
                inconsistency_list.append(item)
        except Exception as e:
            print(f"  [WARN] Consistency check failed for {item}: {e}")

    conn.close()
    return consistency_list, inconsistency_list


def build_column_redundancy_map(consistency_list: list, inconsistency_list: list) -> dict:
    redundancy_map = {}
    for item in consistency_list + inconsistency_list:
        if len(item) < 2:
            continue
        col1, col2 = item[0], item[1]
        if col1 not in redundancy_map:
            redundancy_map[col1] = []
        if col2 not in redundancy_map[col1]:
            redundancy_map[col1].append(col2)
        if col2 not in redundancy_map:
            redundancy_map[col2] = []
        if col1 not in redundancy_map[col2]:
            redundancy_map[col2].append(col1)
    return redundancy_map


def process_json_file(json_path: str, db_dir: str, rotator: LLMKeyRotator) -> tuple[str, int, int]:
    with open(json_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    db_id = data["db_id"]
    db_path = os.path.join(db_dir, db_id, f"{db_id}.sqlite")
    if not os.path.exists(db_path):
        print(f"[SKIP] {db_id}: SQLite not found")
        return db_id, 0, 0

    print(f"[Processing] {db_id} ...")

    schema_text = build_enriched_schema(data)
    fk_map = build_fk_join_map(data)

    redundant_items = identify_redundant_columns(rotator, db_id, schema_text)
    print(f"  LLM identified {len(redundant_items)} potential redundant column pairs")

    redundant_items = fix_join_keys_with_fk(redundant_items, fk_map)

    consistency_list, inconsistency_list = check_consistency(db_path, redundant_items)

    print(f"  Consistency: {len(consistency_list)}, Inconsistency: {len(inconsistency_list)}")

    redundancy_map = build_column_redundancy_map(consistency_list, inconsistency_list)

    for table_name, table_info in data["tables"].items():
        for col_name, col_info in table_info["columns"].items():
            full_col = f"{table_name}.{col_name}"
            col_info["redundant_with"] = redundancy_map.get(full_col, None)

    if "redundant_columns" not in data:
        data["redundant_columns"] = {}
    data["redundant_columns"]["consistency"] = consistency_list
    data["redundant_columns"]["inconsistency"] = inconsistency_list

    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)

    return db_id, len(consistency_list), len(inconsistency_list)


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
