"""
Step 2: 数据范围增强 — 为数值列和日期列添加 data_range，为低基数 TEXT 列添加 distinct_values

策略:
- 数值列 (INTEGER/REAL/NUMERIC/FLOAT/DOUBLE):
  data_range: {min, max, avg, p25, p50, p75}
- DATE/DATETIME/TIMESTAMP 列:
  data_range: {min, max}
- TEXT 列: 用 LLM 判断是否为日期格式
  - 是日期 → data_range: {min, max} (字典序 MIN/MAX)
  - 非日期 → 移除 data_range; 若 unique_count ≤ MAX_DISTINCT_FOR_ENUM 则添加 distinct_values

读取现有 JSON，更新 data_range / distinct_values 字段后写回。
"""

import json
import os
import re
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

DDL_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "benchmark", "dev", "dev_ddl")
DB_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "benchmark", "dev", "dev_databases")

NUMERIC_TYPES = {"INTEGER", "INT", "REAL", "FLOAT", "DOUBLE", "NUMERIC", "DECIMAL", "BIGINT", "SMALLINT", "TINYINT", "MEDIUMINT"}
TEXT_TYPES = {"TEXT", "VARCHAR", "CHAR", "CLOB", "STRING"}
DATE_TYPES = {"DATE", "DATETIME", "TIMESTAMP", "TIME"}

MAX_VALUE_LEN = 80
SAMPLE_LIMIT = 5
MAX_DISTINCT_FOR_ENUM = 20

from SlideSQL.metadata_enhance.llm_parallel import (
    LLMKeyRotator,
    create_client,
    get_llm_concurrency,
)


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


def _percentile_query(table_name: str, col_name: str, offset: int) -> str:
    return (
        f"SELECT `{col_name}` FROM `{table_name}` "
        f"WHERE `{col_name}` IS NOT NULL "
        f"ORDER BY `{col_name}` "
        f"LIMIT 1 OFFSET {offset}"
    )


def get_numeric_data_range(db_path: str, table_name: str, col_name: str) -> dict:
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    empty = {"min": None, "max": None, "avg": None, "p25": None, "p50": None, "p75": None}

    try:
        cursor.execute(
            f"SELECT COUNT(*) FROM `{table_name}` WHERE `{col_name}` IS NOT NULL"
        )
        count = cursor.fetchone()[0]
        if count == 0:
            return empty

        cursor.execute(
            f"SELECT MIN(`{col_name}`), MAX(`{col_name}`), AVG(`{col_name}`) FROM `{table_name}` WHERE `{col_name}` IS NOT NULL"
        )
        min_val, max_val, avg_val = cursor.fetchone()

        if avg_val is not None:
            avg_val = round(avg_val, 4)

        p25 = p50 = p75 = None
        if count >= 4:
            cursor.execute(_percentile_query(table_name, col_name, max(0, int(count * 0.25) - 1)))
            p25 = cursor.fetchone()[0]
            cursor.execute(_percentile_query(table_name, col_name, max(0, int(count * 0.50) - 1)))
            p50 = cursor.fetchone()[0]
            cursor.execute(_percentile_query(table_name, col_name, max(0, int(count * 0.75) - 1)))
            p75 = cursor.fetchone()[0]
        elif count > 0:
            cursor.execute(_percentile_query(table_name, col_name, 0))
            p50 = cursor.fetchone()[0]

        return {
            "min": min_val,
            "max": max_val,
            "avg": avg_val,
            "p25": p25,
            "p50": p50,
            "p75": p75,
        }
    except sqlite3.Error as e:
        print(f"  [WARN] {table_name}.{col_name}: {e}")
        return empty
    finally:
        conn.close()


def get_date_data_range(db_path: str, table_name: str, col_name: str) -> dict:
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()

    try:
        cursor.execute(
            f'SELECT COUNT(*) FROM `{table_name}` WHERE `{col_name}` IS NOT NULL AND `{col_name}` != ""'
        )
        count = cursor.fetchone()[0]
        if count == 0:
            return {"min": None, "max": None}

        cursor.execute(
            f'SELECT MIN(`{col_name}`), MAX(`{col_name}`) FROM `{table_name}` WHERE `{col_name}` IS NOT NULL AND `{col_name}` != ""'
        )
        min_val, max_val = cursor.fetchone()
        if min_val and len(str(min_val)) > MAX_VALUE_LEN:
            min_val = str(min_val)[:MAX_VALUE_LEN] + "..."
        if max_val and len(str(max_val)) > MAX_VALUE_LEN:
            max_val = str(max_val)[:MAX_VALUE_LEN] + "..."
        return {"min": min_val, "max": max_val}
    except sqlite3.Error as e:
        print(f"  [WARN] {table_name}.{col_name}: {e}")
        return {"min": None, "max": None}
    finally:
        conn.close()


def get_sample_values(db_path: str, table_name: str, col_name: str) -> list:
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
            LIMIT {SAMPLE_LIMIT};
        """
        cursor.execute(query)
        values = [str(row[0]) for row in cursor.fetchall()]
        return values
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def get_distinct_values(db_path: str, table_name: str, col_name: str, unique_count: int) -> list | None:
    if unique_count > MAX_DISTINCT_FOR_ENUM or unique_count <= 0:
        return None

    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()

    try:
        cursor.execute(
            f"SELECT DISTINCT `{col_name}` FROM `{table_name}` WHERE `{col_name}` IS NOT NULL ORDER BY `{col_name}` LIMIT {MAX_DISTINCT_FOR_ENUM}"
        )
        values = [str(row[0]) for row in cursor.fetchall()]
        return values
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def check_date_columns_with_llm(rotator: LLMKeyRotator, db_id: str, text_columns: list) -> set:
    if not text_columns:
        return set()

    col_lines = []
    for table_name, col_name, samples in text_columns:
        sample_str = ", ".join(samples[:5]) if samples else "(no data)"
        col_lines.append(f"- {table_name}.{col_name}: [{sample_str}]")

    columns_text = "\n".join(col_lines)

    prompt = f"""Task Overview:
Below, you are provided with a list of TEXT columns from database "{db_id}", along with a few sample values for each column.
Your task is to determine which columns contain date or datetime values.

A date column should contain values that represent dates, timestamps, or time periods (e.g., "2020-01-01", "2023-05-15 14:30:00", "Jan 2024", "2020-Q1", "1630291200").

Output Format:
In your answer, please enclose the result in a code block:
```json
["table_name.column_name", ...]
```
Only include columns that you are confident contain date/datetime values. If none, output an empty list.

TEXT Columns:
{columns_text}
"""

    try:
        cfg = rotator.next_config()
        client = create_client(cfg)
        response = client.chat.completions.create(
            model=cfg.model,
            messages=[
                {"role": "system", "content": "You are a data science expert specializing in data profiling."},
                {"role": "user", "content": prompt},
            ],
            temperature=0.1,
        )
        result = response.choices[0].message.content

        match = re.search(r"```json\s*(.*?)\s*```", result, re.DOTALL)
        if match:
            date_cols = json.loads(match.group(1).strip())
            return set(date_cols)
        return set()
    except Exception as e:
        print(f"  [WARN] LLM call failed for date detection (db={db_id}): {e}")
        return set()


def process_json_file(json_path: str, db_dir: str, rotator: LLMKeyRotator) -> tuple[str, int, int, int, int]:
    with open(json_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    db_id = data["db_id"]
    db_path = os.path.join(db_dir, db_id, f"{db_id}.sqlite")
    if not os.path.exists(db_path):
        print(f"[SKIP] {db_id}: SQLite not found")
        return db_id, 0, 0, 0, 0

    print(f"[Processing] {db_id} ...")

    text_columns = []
    for table_name, table_info in data["tables"].items():
        for col_name, col_info in table_info["columns"].items():
            col_type = col_info.get("type", "TEXT")
            type_class = classify_type(col_type)

            if type_class == "numeric":
                data_range = get_numeric_data_range(db_path, table_name, col_name)
                col_info["data_range"] = data_range
            elif type_class == "date":
                data_range = get_date_data_range(db_path, table_name, col_name)
                col_info["data_range"] = data_range
            elif type_class == "text":
                samples = get_sample_values(db_path, table_name, col_name)
                text_columns.append((table_name, col_name, samples))

    date_col_set = check_date_columns_with_llm(rotator, db_id, text_columns)

    numeric_count = 0
    date_count = 0
    text_removed_count = 0
    enum_count = 0

    for table_name, col_name, _samples in text_columns:
        col_info = data["tables"][table_name]["columns"][col_name]
        full_name = f"{table_name}.{col_name}"

        if full_name in date_col_set:
            data_range = get_date_data_range(db_path, table_name, col_name)
            col_info["data_range"] = data_range
            date_count += 1
            if "distinct_values" in col_info:
                del col_info["distinct_values"]
        else:
            if "data_range" in col_info:
                del col_info["data_range"]

            unique_count = col_info.get("distribution", {}).get("unique_count", 0)
            distinct_vals = get_distinct_values(db_path, table_name, col_name, unique_count)
            if distinct_vals is not None:
                col_info["distinct_values"] = distinct_vals
                enum_count += 1
            else:
                if "distinct_values" in col_info:
                    del col_info["distinct_values"]

            text_removed_count += 1

    for table_name, table_info in data["tables"].items():
        for col_name, col_info in table_info["columns"].items():
            col_type = col_info.get("type", "TEXT")
            type_class = classify_type(col_type)
            if type_class == "numeric":
                numeric_count += 1
                if "distinct_values" in col_info:
                    del col_info["distinct_values"]

    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)

    print(
        f"  -> numeric: {numeric_count}, date: {date_count}, "
        f"text_removed: {text_removed_count}, enum: {enum_count}"
    )
    return db_id, numeric_count, date_count, text_removed_count, enum_count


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
