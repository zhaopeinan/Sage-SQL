"""
Step 1 (DBQA): 基础DDL提取 — 直接从 SQLite 数据库提取表名、列名、类型、PK/FK

DBQA 数据集没有 tables.json，需要直接从 SQLite PRAGMA 提取。

输出到: benchmark/DBQA/DBQA_ddl/{db_id}.json
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from SlideSQL.metadata_enhance_dbqa.common import find_db_path, resolve_paths


def extract_basic_ddl(db_path: Path) -> dict:
    conn = sqlite3.connect(str(db_path))
    cursor = conn.cursor()

    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
    table_rows = cursor.fetchall()
    table_names = [r[0] for r in table_rows]

    tables: dict[str, dict] = {}

    for table_name in table_names:
        try:
            cursor.execute(f"PRAGMA table_info(`{table_name}`)")
            col_rows = cursor.fetchall()
        except sqlite3.OperationalError:
            continue

        cursor.execute(f"PRAGMA foreign_key_list(`{table_name}`)")
        fk_rows = cursor.fetchall()

        fk_map: dict[str, str] = {}
        for fk in fk_rows:
            # id, seq, table, from, to, on_update, on_delete, match
            src_col = fk[3]
            ref_table = fk[2]
            ref_col = fk[4]
            fk_map[src_col] = f"{ref_table}.{ref_col}"

        pk_cols: set[str] = set()
        for col in col_rows:
            # cid, name, type, notnull, dflt_value, pk
            if col[5] > 0:
                pk_cols.add(col[1])

        columns: dict[str, dict] = {}
        for col in col_rows:
            col_name = col[1]
            col_type = col[2] or "TEXT"
            is_pk = col_name in pk_cols
            is_fk = col_name in fk_map
            fk_reference = fk_map.get(col_name)

            columns[col_name] = {
                "type": col_type,
                "is_pk": is_pk,
                "is_fk": is_fk,
                "fk_reference": fk_reference,
            }

        tables[table_name] = {"columns": columns}

    conn.close()

    db_id = db_path.parent.name
    return {"db_id": db_id, "tables": tables}


def main() -> None:
    paths = resolve_paths()
    paths.ddl_dir.mkdir(parents=True, exist_ok=True)

    print(f"[INFO] db_dir={paths.db_dir}")
    print(f"[INFO] output={paths.ddl_dir}")

    processed = 0
    skipped = 0

    for db_dir in sorted(paths.db_dir.iterdir()):
        if not db_dir.is_dir():
            continue
        db_id = db_dir.name
        db_path = find_db_path(paths.db_dir, db_id)

        if db_path is None:
            print(f"[SKIP] {db_id}: SQLite file not found")
            skipped += 1
            continue

        print(f"[Processing] {db_id} ({db_path.name}) ...")
        result = extract_basic_ddl(db_path)

        output_path = paths.ddl_dir / f"{db_id}.json"
        with output_path.open("w", encoding="utf-8") as f:
            json.dump(result, f, indent=2, ensure_ascii=False)

        table_count = len(result["tables"])
        col_count = sum(len(t["columns"]) for t in result["tables"].values())
        print(f"  -> {table_count} tables, {col_count} columns -> {output_path}")
        processed += 1

    print(f"\n[Done] processed={processed}, skipped={skipped}")


if __name__ == "__main__":
    main()
