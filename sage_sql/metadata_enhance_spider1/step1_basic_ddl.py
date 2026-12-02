"""
Step 1 (Spider): 基础DDL提取

从 Spider 的 tables.json / test_tables.json + SQLite 数据库提取：
- 列类型
- PK/FK 关系

输出到：
- dev  -> spider_data/dev_ddl/{db_id}.json
- test -> spider_data/test_ddl/{db_id}.json
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from sage_sql.metadata_enhance_spider1.common import (
    build_common_parser,
    find_db_path,
    resolve_target_paths,
)


def load_schema(schema_path: Path) -> list[dict]:
    with schema_path.open("r", encoding="utf-8") as f:
        return json.load(f)


def _load_sqlite_type_map(db_path: Path, table_names: list[str]) -> dict[str, dict[str, str]]:
    conn = sqlite3.connect(str(db_path))
    cursor = conn.cursor()
    out: dict[str, dict[str, str]] = {}

    try:
        for table_name in table_names:
            try:
                cursor.execute(f"PRAGMA table_info(`{table_name}`)")
                rows = cursor.fetchall()
            except sqlite3.Error:
                rows = []
            type_map: dict[str, str] = {}
            for row in rows:
                # cid, name, type, notnull, dflt_value, pk
                col_name = row[1]
                col_type = row[2] or "TEXT"
                type_map[col_name] = col_type
            out[table_name] = type_map
    finally:
        conn.close()

    return out


def extract_basic_ddl(db_info: dict, db_path: Path) -> dict:
    db_id = db_info["db_id"]
    table_names_original = db_info["table_names_original"]
    column_names_original = db_info["column_names_original"]
    column_types = db_info["column_types"]
    primary_keys = db_info["primary_keys"]
    foreign_keys = db_info["foreign_keys"]

    sqlite_type_map = _load_sqlite_type_map(db_path, table_names_original)

    pk_set = set()
    for pk in primary_keys:
        if isinstance(pk, list):
            for idx in pk:
                pk_set.add(idx)
        else:
            pk_set.add(pk)

    fk_map: dict[int, int] = {}
    for source_idx, target_idx in foreign_keys:
        # 与原版兼容，单列只保留一个目标引用
        if source_idx not in fk_map:
            fk_map[source_idx] = target_idx

    tables: dict[str, dict] = {}
    for table_idx, table_name in enumerate(table_names_original):
        columns: dict[str, dict] = {}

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

            declared_type = column_types[col_idx] if col_idx < len(column_types) else "TEXT"
            sqlite_type = sqlite_type_map.get(table_name, {}).get(col_name)
            final_type = sqlite_type if sqlite_type else str(declared_type).upper()

            columns[col_name] = {
                "type": final_type,
                "is_pk": is_pk,
                "is_fk": is_fk,
                "fk_reference": fk_reference,
            }

        tables[table_name] = {"columns": columns}

    return {"db_id": db_id, "tables": tables}


def process_split(spider_root: Path, split: str) -> None:
    paths = resolve_target_paths(spider_root, split)[0]

    paths.ddl_dir.mkdir(parents=True, exist_ok=True)

    if not paths.tables_json.exists():
        raise FileNotFoundError(f"Schema file not found: {paths.tables_json}")

    schema_data = load_schema(paths.tables_json)

    print(f"[INFO] split={paths.split}, tables={paths.tables_json}")
    print(f"[INFO] db_dir={paths.db_dir}")
    print(f"[INFO] output={paths.ddl_dir}")

    processed = 0
    skipped = 0

    for db_info in schema_data:
        db_id = db_info["db_id"]
        db_path = find_db_path(paths.db_dir, db_id)

        if db_path is None:
            print(f"[SKIP] {db_id}: SQLite file not found under {paths.db_dir / db_id}")
            skipped += 1
            continue

        print(f"[Processing] {db_id} ({db_path.name}) ...")
        result = extract_basic_ddl(db_info, db_path)

        output_path = paths.ddl_dir / f"{db_id}.json"
        with output_path.open("w", encoding="utf-8") as f:
            json.dump(result, f, indent=2, ensure_ascii=False)

        table_count = len(result["tables"])
        col_count = sum(len(t["columns"]) for t in result["tables"].values())
        print(f"  -> {table_count} tables, {col_count} columns -> {output_path}")
        processed += 1

    print(f"\n[Done] split={paths.split}, processed={processed}, skipped={skipped}")


def main() -> None:
    parser = build_common_parser("step1_basic_ddl")
    args = parser.parse_args()

    spider_root = Path(args.spider_root)
    if args.split == "all":
        for split in ("dev", "test"):
            process_split(spider_root, split)
    else:
        process_split(spider_root, args.split)


if __name__ == "__main__":
    main()
