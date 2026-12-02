"""
Step 5: BIRD原始列描述增强 — 从 database_description CSV 读取列描述

CSV 格式: original_column_name, column_name, column_description, data_format, value_description

为每列增加:
- bird_column_name: BIRD 提供的列名（自然语言）
- bird_column_description: BIRD 提供的列描述
- bird_value_description: BIRD 提供的值描述（如枚举值含义）
- bird_unit: 从 value_description 中提取的单位信息 (如 US dollar, month)
- bird_value_mapping: 从 value_description 中提取的枚举映射 (如 A->contract finished)

注意: CSV 中的 data_format 字段与 PRAGMA type 高度冗余 (99% 相同)，
且 BIRD 标注质量不如 SQLite 实际类型，因此不保留 bird_data_format。

读取现有 JSON，增加字段后写回。
"""

import csv
import json
import os
import re

DDL_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "benchmark", "dev", "dev_ddl")
DB_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "benchmark", "dev", "dev_databases")


def extract_unit(value_description: str) -> str | None:
    m = re.search(r"[Uu]nit\s*[：:]\s*(.+?)(?:\n|$)", value_description)
    if m:
        unit = m.group(1).strip().rstrip(".,; ")
        if unit:
            return unit
    m = re.search(r"the unit is\s+(.+?)(?:\n|$)", value_description, re.IGNORECASE)
    if m:
        unit = m.group(1).strip().rstrip(".,; ")
        if unit:
            return unit
    return None


def extract_value_mapping(value_description: str) -> dict | None:
    mapping = {}

    patterns = [
        r"""["'\u201c](\w+)["'\u201d]\s*(?:stands for|means)\s*(.+?)(?:\n|;|$)""",
        r"(\d+)\s*=\s*(.+?)(?:\n|;|$)",
    ]

    for pattern in patterns:
        for m in re.finditer(pattern, value_description):
            key = m.group(1).strip()
            val = m.group(2).strip().rstrip(".,; ")
            if key and val and len(val) < 100:
                mapping[key] = val

    return mapping if mapping else None


def read_csv_description(csv_path: str) -> dict:
    result = {}
    encodings = ["utf-8-sig", "utf-8", "cp1252", "latin-1"]
    for enc in encodings:
        try:
            with open(csv_path, "r", encoding=enc) as f:
                reader = csv.DictReader(f)
                for row in reader:
                    col_name = row.get("original_column_name", "").strip()
                    if not col_name:
                        continue
                    result[col_name] = {
                        "column_name": row.get("column_name", "").strip(),
                        "column_description": row.get("column_description", "").strip(),
                        "data_format": row.get("data_format", "").strip(),
                        "value_description": row.get("value_description", "").strip(),
                    }
            return result
        except (UnicodeDecodeError, csv.Error):
            continue
        except Exception as e:
            print(f"  [WARN] Failed to read {csv_path} with {enc}: {e}")
            continue
    print(f"  [WARN] Failed to read {csv_path} with all encodings")
    return result


def main():
    ddl_dir = os.path.abspath(DDL_DIR)
    db_dir = os.path.abspath(DB_DIR)

    json_files = sorted(f for f in os.listdir(ddl_dir) if f.endswith(".json"))

    for json_file in json_files:
        json_path = os.path.join(ddl_dir, json_file)
        with open(json_path, "r", encoding="utf-8") as f:
            data = json.load(f)

        db_id = data["db_id"]
        desc_dir = os.path.join(db_dir, db_id, "database_description")
        if not os.path.isdir(desc_dir):
            print(f"[SKIP] {db_id}: no database_description directory")
            continue

        print(f"[Processing] {db_id} ...")

        csv_files = [f for f in os.listdir(desc_dir) if f.endswith(".csv")]
        table_descriptions = {}
        for csv_file in csv_files:
            table_name = csv_file[:-4]
            csv_path = os.path.join(desc_dir, csv_file)
            table_descriptions[table_name] = read_csv_description(csv_path)

        matched = 0
        unmatched = 0
        unit_count = 0
        mapping_count = 0

        for table_name, table_info in data["tables"].items():
            desc = table_descriptions.get(table_name, {})
            for col_name, col_info in table_info["columns"].items():
                col_info.pop("bird_data_format", None)

                col_desc = desc.get(col_name)
                if col_desc:
                    col_info["bird_column_name"] = col_desc["column_name"] if col_desc["column_name"] else None
                    col_info["bird_column_description"] = col_desc["column_description"] if col_desc["column_description"] else None
                    col_info["bird_value_description"] = col_desc["value_description"] if col_desc["value_description"] else None

                    unit = extract_unit(col_desc["value_description"]) if col_desc["value_description"] else None
                    col_info["bird_unit"] = unit
                    if unit:
                        unit_count += 1

                    value_mapping = extract_value_mapping(col_desc["value_description"]) if col_desc["value_description"] else None
                    col_info["bird_value_mapping"] = value_mapping
                    if value_mapping:
                        mapping_count += 1

                    matched += 1
                else:
                    col_info["bird_column_name"] = None
                    col_info["bird_column_description"] = None
                    col_info["bird_value_description"] = None
                    col_info["bird_unit"] = None
                    col_info["bird_value_mapping"] = None
                    unmatched += 1

        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)

        print(f"  -> matched: {matched}, unmatched: {unmatched}, units: {unit_count}, value_mappings: {mapping_count}")

    print("\n[Done] All databases processed.")


if __name__ == "__main__":
    main()
