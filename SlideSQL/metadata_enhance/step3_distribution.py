"""
Step 3: 分布统计增强 — 为每列添加完整分布信息

字段:
- total_count: 总行数
- unique_count: 非空不同值数量
- null_count: NULL 值数量
- null_ratio: NULL 值比例
- unique_ratio: 区分度 = unique_count / total_count (反映列选择性)
- top_freq_values: 出现频次最高的 K 个值及其计数 [{value, count}, ...]
- empty_count: 空字符串数量 (仅 TEXT 列)

读取现有 JSON，更新 distribution 字段后写回。
"""

import json
import os
import sqlite3

DDL_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "benchmark", "dev", "dev_ddl")
DB_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "benchmark", "dev", "dev_databases")

NUMERIC_TYPES = {"INTEGER", "INT", "REAL", "FLOAT", "DOUBLE", "NUMERIC", "DECIMAL", "BIGINT", "SMALLINT", "TINYINT", "MEDIUMINT"}
TEXT_TYPES = {"TEXT", "VARCHAR", "CHAR", "CLOB", "STRING"}
DATE_TYPES = {"DATE", "DATETIME", "TIMESTAMP", "TIME"}

TOP_K = 5
MAX_FREQ_VALUE_LEN = 80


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


def get_distribution(db_path: str, table_name: str, col_name: str, col_type: str) -> dict:
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    type_class = classify_type(col_type)

    try:
        cursor.execute(f"SELECT COUNT(*) FROM `{table_name}`")
        total_count = cursor.fetchone()[0]

        if total_count == 0:
            result = {
                "total_count": 0,
                "unique_count": 0,
                "null_count": 0,
                "null_ratio": 0.0,
                "unique_ratio": 0.0,
                "top_freq_values": [],
            }
            if type_class == "text":
                result["empty_count"] = 0
            return result

        cursor.execute(
            f"SELECT COUNT(*) FROM `{table_name}` WHERE `{col_name}` IS NULL"
        )
        null_count = cursor.fetchone()[0]

        cursor.execute(
            f"SELECT COUNT(DISTINCT `{col_name}`) FROM `{table_name}` WHERE `{col_name}` IS NOT NULL"
        )
        unique_count = cursor.fetchone()[0]

        null_ratio = round(null_count / total_count, 4) if total_count > 0 else 0.0
        unique_ratio = round(unique_count / total_count, 4) if total_count > 0 else 0.0

        cursor.execute(
            f"SELECT `{col_name}`, COUNT(*) AS cnt FROM `{table_name}` "
            f"WHERE `{col_name}` IS NOT NULL "
            f"GROUP BY `{col_name}` ORDER BY cnt DESC LIMIT {TOP_K}"
        )
        top_freq = []
        for val, cnt in cursor.fetchall():
            val_str = str(val) if val is not None else None
            if val_str and len(val_str) > MAX_FREQ_VALUE_LEN:
                val_str = val_str[:MAX_FREQ_VALUE_LEN] + "..."
            top_freq.append({"value": val_str, "count": cnt})

        result = {
            "total_count": total_count,
            "unique_count": unique_count,
            "null_count": null_count,
            "null_ratio": null_ratio,
            "unique_ratio": unique_ratio,
            "top_freq_values": top_freq,
        }

        if type_class == "text":
            cursor.execute(
                f'SELECT COUNT(*) FROM `{table_name}` WHERE `{col_name}` = ""'
            )
            empty_count = cursor.fetchone()[0]
            result["empty_count"] = empty_count

        return result

    except sqlite3.Error as e:
        print(f"  [WARN] {table_name}.{col_name}: {e}")
        result = {
            "total_count": 0,
            "unique_count": 0,
            "null_count": 0,
            "null_ratio": 0.0,
            "unique_ratio": 0.0,
            "top_freq_values": [],
        }
        if type_class == "text":
            result["empty_count"] = 0
        return result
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

        for table_name, table_info in data["tables"].items():
            for col_name, col_info in table_info["columns"].items():
                col_type = col_info.get("type", "TEXT")
                distribution = get_distribution(db_path, table_name, col_name, col_type)
                col_info["distribution"] = distribution

        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)

        col_count = sum(len(t["columns"]) for t in data["tables"].values())
        print(f"  -> {col_count} columns enhanced with distribution")

    print("\n[Done] All databases processed.")


if __name__ == "__main__":
    main()
