"""
Step 1: 基础DDL提取 — 从 schema.json + SQLite 提取列名、类型、PK/FK
为每个数据库生成 JSON 元数据骨架文件，保存到 benchmark/dev/dev_ddl/

JSON 结构:
{
    "db_id": "xxx",
    "tables": {
        "table_name": {
            "columns": {
                "col_name": {
                    "type": "TEXT",
                    "is_pk": false,
                    "is_fk": false,
                    "fk_reference": null
                }
            }
        }
    }
}
"""

import json
import os
import sqlite3
import sys

SCHEMA_JSON = os.path.join(os.path.dirname(__file__), "..", "..", "benchmark", "dev", "schema.json")
DB_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "benchmark", "dev", "dev_databases")
OUTPUT_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "benchmark", "dev", "dev_ddl")


def load_schema(schema_path: str) -> list:
    with open(schema_path, "r", encoding="utf-8") as f:
        return json.load(f)


def extract_basic_ddl(db_info: dict, db_path: str) -> dict:
    db_id = db_info["db_id"]
    table_names_original = db_info["table_names_original"]
    column_names_original = db_info["column_names_original"]
    column_types = db_info["column_types"]
    primary_keys = db_info["primary_keys"]
    foreign_keys = db_info["foreign_keys"]

    pk_set = set()
    for pk in primary_keys:
        if isinstance(pk, list):
            for idx in pk:
                pk_set.add(idx)
        else:
            pk_set.add(pk)

    fk_map = {}
    for source_idx, target_idx in foreign_keys:
        fk_map[source_idx] = target_idx

    tables = {}
    for table_idx, table_name in enumerate(table_names_original):
        columns = {}
        for col_idx, (t_idx, col_name) in enumerate(column_names_original):
            if t_idx == -1:
                continue
            if t_idx != table_idx:
                continue

            is_pk = col_idx in pk_set
            is_fk = col_idx in fk_map
            fk_reference = None
            if is_fk:
                target_col_idx = fk_map[col_idx]
                target_table_idx = column_names_original[target_col_idx][0]
                target_col_name = column_names_original[target_col_idx][1]
                target_table_name = table_names_original[target_table_idx]
                fk_reference = f"{target_table_name}.{target_col_name}"

            col_type = column_types[col_idx] if col_idx < len(column_types) else "TEXT"

            conn = sqlite3.connect(db_path)
            cursor = conn.cursor()
            cursor.execute(f"PRAGMA table_info(`{table_name}`)")
            pragma_rows = cursor.fetchall()
            conn.close()

            sqlite_type = None
            for row in pragma_rows:
                if row[1] == col_name:
                    sqlite_type = row[2]
                    break

            final_type = sqlite_type if sqlite_type else col_type.upper()

            columns[col_name] = {
                "type": final_type,
                "is_pk": is_pk,
                "is_fk": is_fk,
                "fk_reference": fk_reference,
            }

        tables[table_name] = {
            "columns": columns,
        }

    return {"db_id": db_id, "tables": tables}


def main():
    schema_path = os.path.abspath(SCHEMA_JSON)
    db_dir = os.path.abspath(DB_DIR)
    output_dir = os.path.abspath(OUTPUT_DIR)

    os.makedirs(output_dir, exist_ok=True)

    schema_data = load_schema(schema_path)

    for db_info in schema_data:
        db_id = db_info["db_id"]
        db_path = os.path.join(db_dir, db_id, f"{db_id}.sqlite")

        if not os.path.exists(db_path):
            print(f"[SKIP] {db_id}: SQLite file not found at {db_path}")
            continue

        print(f"[Processing] {db_id} ...")
        result = extract_basic_ddl(db_info, db_path)

        output_path = os.path.join(output_dir, f"{db_id}.json")
        with open(output_path, "w", encoding="utf-8") as f:
            json.dump(result, f, indent=2, ensure_ascii=False)

        table_count = len(result["tables"])
        col_count = sum(len(t["columns"]) for t in result["tables"].values())
        print(f"  -> {table_count} tables, {col_count} columns -> {output_path}")

    print("\n[Done] All databases processed.")


if __name__ == "__main__":
    main()
