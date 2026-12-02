"""
Step 4: 列示例值增强 — 为每列采样代表性值

策略:
- 数值列 (unique_count > 20): 分位代表值 — 取 min, p25, p50, p75, max 附近的值
  (data_range 已有精确统计量，sample_values 提供直观的值示例)
- TEXT/日期列 (unique_count > 20): 随机采样不同非空值
- 低基数列 (unique_count ≤ 20): 删除 sample_values (与 distinct_values 冗余)

读取现有 JSON，更新 sample_values 字段后写回。
"""

import json
import os
import sqlite3

DDL_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "benchmark", "dev", "dev_ddl")
DB_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "benchmark", "dev", "dev_databases")

NUMERIC_TYPES = {"INTEGER", "INT", "REAL", "FLOAT", "DOUBLE", "NUMERIC", "DECIMAL", "BIGINT", "SMALLINT", "TINYINT", "MEDIUMINT"}
TEXT_TYPES = {"TEXT", "VARCHAR", "CHAR", "CLOB", "STRING"}
DATE_TYPES = {"DATE", "DATETIME", "TIMESTAMP", "TIME"}

SAMPLE_LIMIT = 10
MAX_VALUE_LEN = 40
LOW_CARDINALITY_THRESHOLD = 20


def classify_type(col_type: str) -> str:
    upper = col_type.upper().strip()
    for t in NUMERIC_TYPES:
        if upper.startswith(t):
            return "numeric"
    for t in DATE_TYPES:
        if upper.startswith(t):
            return "date"
    for t in TEXT_TYPES:
        if upper.startswith(t):
            return "text"
    return "text"


def get_numeric_sample_values(db_path: str, table_name: str, col_name: str, total_count: int) -> list:
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()

    try:
        offsets = set()
        if total_count >= 5:
            offsets = {0, max(1, int(total_count * 0.25) - 1), max(1, int(total_count * 0.50) - 1), max(1, int(total_count * 0.75) - 1), total_count - 1}
        elif total_count >= 1:
            offsets = {0, total_count - 1}

        values = []
        for offset in sorted(offsets):
            cursor.execute(
                f"SELECT `{col_name}` FROM `{table_name}` "
                f"WHERE `{col_name}` IS NOT NULL "
                f"ORDER BY `{col_name}` "
                f"LIMIT 1 OFFSET {offset}"
            )
            row = cursor.fetchone()
            if row and row[0] is not None:
                val_str = str(row[0])
                if len(val_str) > MAX_VALUE_LEN:
                    val_str = val_str[:MAX_VALUE_LEN] + "..."
                if val_str not in values:
                    values.append(val_str)

        return values
    except sqlite3.Error as e:
        print(f"  [WARN] {table_name}.{col_name}: {e}")
        return []
    finally:
        conn.close()


def get_random_sample_values(db_path: str, table_name: str, col_name: str) -> list:
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()

    try:
        query = f"""
            SELECT `{col_name}`
            FROM (
                SELECT DISTINCT `{col_name}`
                FROM `{table_name}`
                WHERE `{col_name}` IS NOT NULL AND `{col_name}` != ''
            ) AS unique_values
            ORDER BY RANDOM()
            LIMIT {SAMPLE_LIMIT};
        """
        cursor.execute(query)
        values = []
        for row in cursor.fetchall():
            s = str(row[0]) if row[0] is not None else ""
            if len(s) > MAX_VALUE_LEN:
                s = s[:MAX_VALUE_LEN] + "..."
            values.append(s)
        return values

    except sqlite3.Error as e:
        print(f"  [WARN] {table_name}.{col_name}: {e}")
        return []
    finally:
        conn.close()


def main():
    ddl_dir = os.path.abspath(DDL_DIR)
    db_dir = os.path.abspath(DB_DIR)

    json_files = sorted(f for f in os.listdir(ddl_dir) if f.endswith(".json"))

    for json_file in json_files:
        json_path = os.path.join(ddl_dir, json_file)
        with open(json_path, "r", encoding="utf-8") as f:
            data = json.load(f)

        db_id = data["db_id"]
        db_path = os.path.join(db_dir, db_id, f"{db_id}.sqlite")
        if not os.path.exists(db_path):
            print(f"[SKIP] {db_id}: SQLite not found")
            continue

        print(f"[Processing] {db_id} ...")

        numeric_count = 0
        text_date_count = 0
        removed_count = 0

        for table_name, table_info in data["tables"].items():
            for col_name, col_info in table_info["columns"].items():
                col_type = col_info.get("type", "TEXT")
                type_class = classify_type(col_type)
                distribution = col_info.get("distribution", {})
                unique_count = distribution.get("unique_count", 0)
                total_count = distribution.get("total_count", 0)

                if unique_count <= LOW_CARDINALITY_THRESHOLD:
                    if "sample_values" in col_info:
                        del col_info["sample_values"]
                    removed_count += 1
                elif type_class == "numeric":
                    sample_values = get_numeric_sample_values(db_path, table_name, col_name, total_count)
                    col_info["sample_values"] = sample_values
                    numeric_count += 1
                else:
                    sample_values = get_random_sample_values(db_path, table_name, col_name)
                    col_info["sample_values"] = sample_values
                    text_date_count += 1

        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)

        col_count = sum(len(t["columns"]) for t in data["tables"].values())
        print(f"  -> numeric: {numeric_count}, text_date: {text_date_count}, removed(low_card): {removed_count}")

    print("\n[Done] All databases processed.")


if __name__ == "__main__":
    main()
