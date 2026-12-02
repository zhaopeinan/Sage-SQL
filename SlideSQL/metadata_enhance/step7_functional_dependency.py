"""
Step 7: 函数依赖与属性比例关系增强

对每个数据库:
1. 发现表内非平凡函数依赖 (A → B)，排除 PK → 非PK 的平凡 FD
2. 利用 FK 信息发现跨表函数依赖
3. 将 FD 转化为属性比例关系 (1:1 / N:1)
4. 为每列附加列级 FD 信息 (determined_by / determines)

为 JSON 增加:
- db_level.functional_dependencies: [[left_col, right_col], ...]
- db_level.cardinality_relationships: {"1:1": [...], "N:1": [...]}
- column_level.determined_by: [col, ...] (哪些列函数决定该列)
- column_level.determines: [col, ...] (该列函数决定哪些列)

读取现有 JSON，增加字段后写回。
"""

import json
import os
import sqlite3
import time
from itertools import combinations

DDL_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "benchmark", "dev", "dev_ddl")
DB_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "benchmark", "dev", "dev_databases")

MAX_LHS_SIZE = 1
MAX_FD_PER_TABLE = 50
MAX_COLUMNS_FOR_FD = 30


def get_column_distribution(db_path: str, table_name: str) -> dict:
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    result = {}

    cursor.execute(f"PRAGMA table_info(`{table_name}`)")
    columns = [row[1] for row in cursor.fetchall()]

    for col in columns:
        cursor.execute(f"SELECT COUNT(DISTINCT `{col}`) FROM `{table_name}` WHERE `{col}` IS NOT NULL")
        unique_count = cursor.fetchone()[0]
        result[col] = unique_count

    conn.close()
    return result


def find_functional_dependencies(db_path: str, table_name: str, pk_cols: set, max_lhs_size: int = 1) -> list:
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()

    cursor.execute(f"PRAGMA table_info(`{table_name}`)")
    columns = [row[1] for row in cursor.fetchall()]

    if len(columns) < 2:
        conn.close()
        return []

    non_pk_cols = [c for c in columns if c not in pk_cols]
    if len(non_pk_cols) > MAX_COLUMNS_FOR_FD:
        print(f"    [SKIP] {table_name}: too many non-PK columns ({len(non_pk_cols)}), skipping FD discovery")
        conn.close()
        return []

    fd_list = []

    for r in range(2, min(max_lhs_size + 2, len(columns) + 1)):
        for comb in combinations(columns, r):
            for rhs in comb:
                lhs = [c for c in comb if c != rhs]

                if lhs[0] in pk_cols and rhs not in pk_cols:
                    continue

                cursor.execute(
                    f"SELECT COUNT(*) FROM ("
                    f"SELECT DISTINCT `{lhs[0]}`, `{rhs}` FROM `{table_name}` "
                    f"WHERE `{lhs[0]}` IS NOT NULL AND `{rhs}` IS NOT NULL"
                    f")"
                )
                pair_distinct = cursor.fetchone()[0]

                cursor.execute(
                    f"SELECT COUNT(DISTINCT `{lhs[0]}`) FROM `{table_name}` "
                    f"WHERE `{lhs[0]}` IS NOT NULL AND `{rhs}` IS NOT NULL"
                )
                lhs_distinct = cursor.fetchone()[0]

                if lhs_distinct == pair_distinct and lhs_distinct > 0:
                    fd_list.append([lhs[0], rhs])

    conn.close()
    return fd_list


def filter_fds(fd_list: list, col_distribution: dict, max_fds: int = MAX_FD_PER_TABLE) -> list:
    filtered = []
    for lhs, rhs in fd_list:
        if col_distribution.get(rhs, 0) > 1:
            filtered.append([lhs, rhs])
        if len(filtered) >= max_fds:
            break
    return filtered


def find_cross_table_fds(data: dict) -> list:
    cross_fds = []
    fk_pairs = {}

    for table_name, table_info in data["tables"].items():
        for col_name, col_info in table_info["columns"].items():
            fk_ref = col_info.get("fk_reference")
            if fk_ref:
                fk_pairs[f"{table_name}.{col_name}"] = fk_ref

    for fk_col, ref_col in fk_pairs.items():
        cross_fds.append([ref_col, fk_col])

    return cross_fds


def compute_cardinality(filtered_fds: list) -> dict:
    fd_set = set((lhs, rhs) for lhs, rhs in filtered_fds)
    visited = set()
    result = {"1:1": [], "N:1": []}

    for lhs, rhs in filtered_fds:
        if (lhs, rhs) in visited or (rhs, lhs) in visited:
            continue
        if (rhs, lhs) in fd_set:
            result["1:1"].append([lhs, rhs])
            visited.add((lhs, rhs))
            visited.add((rhs, lhs))
        else:
            result["N:1"].append([lhs, rhs])
            visited.add((lhs, rhs))

    return result


def build_column_fd_map(all_fds: list) -> dict:
    col_fd_map = {}

    for lhs, rhs in all_fds:
        lhs_key = lhs
        rhs_key = rhs

        if lhs_key not in col_fd_map:
            col_fd_map[lhs_key] = {"determines": [], "determined_by": []}
        if rhs_key not in col_fd_map:
            col_fd_map[rhs_key] = {"determines": [], "determined_by": []}

        if rhs_key not in col_fd_map[lhs_key]["determines"]:
            col_fd_map[lhs_key]["determines"].append(rhs_key)
        if lhs_key not in col_fd_map[rhs_key]["determined_by"]:
            col_fd_map[rhs_key]["determined_by"].append(lhs_key)

    return col_fd_map


def build_cardinality_description(cardinality: dict) -> str:
    parts = []

    if cardinality.get("1:1"):
        parts.append("1:1 relationships (each value of A corresponds to exactly one value of B and vice versa):")
        for pair in cardinality["1:1"]:
            parts.append(f"  {pair[0]} <-> {pair[1]}")

    if cardinality.get("N:1"):
        parts.append("N:1 relationships (multiple values of A may map to the same value of B):")
        for pair in cardinality["N:1"]:
            parts.append(f"  {pair[0]} -> {pair[1]}")

    if not parts:
        return ""

    header = "Cardinality relationships between attributes. " \
             "Pairs not listed are assumed to be N:N. " \
             "PK -> non-PK is N:1 by default and not listed."
    return header + "\n" + "\n".join(parts)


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

        all_fds = []
        all_cardinality = {"1:1": [], "N:1": []}

        for table_name, table_info in data["tables"].items():
            pk_cols = set()
            for col_name, col_info in table_info["columns"].items():
                if col_info.get("is_pk"):
                    pk_cols.add(col_name)

            col_dist = get_column_distribution(db_path, table_name)
            fd_list = find_functional_dependencies(db_path, table_name, pk_cols, MAX_LHS_SIZE)
            filtered_fds = filter_fds(fd_list, col_dist)

            for lhs, rhs in filtered_fds:
                all_fds.append([f"{table_name}.{lhs}", f"{table_name}.{rhs}"])

            cardinality = compute_cardinality(filtered_fds)
            for item in cardinality["1:1"]:
                all_cardinality["1:1"].append([f"{table_name}.{item[0]}", f"{table_name}.{item[1]}"])
            for item in cardinality["N:1"]:
                all_cardinality["N:1"].append([f"{table_name}.{item[0]}", f"{table_name}.{item[1]}"])

            print(f"  {table_name}: FDs={len(filtered_fds)}, 1:1={len(cardinality['1:1'])}, N:1={len(cardinality['N:1'])}")

        cross_fds = find_cross_table_fds(data)
        for ref_col, fk_col in cross_fds:
            all_fds.append([ref_col, fk_col])
            all_cardinality["N:1"].append([ref_col, fk_col])
        if cross_fds:
            print(f"  [cross-table] FDs={len(cross_fds)}")

        cardinality_desc = build_cardinality_description(all_cardinality)

        col_fd_map = build_column_fd_map(all_fds)

        for table_name, table_info in data["tables"].items():
            for col_name, col_info in table_info["columns"].items():
                full_col = f"{table_name}.{col_name}"
                fd_info = col_fd_map.get(full_col, {"determines": [], "determined_by": []})
                col_info["determines"] = fd_info["determines"] if fd_info["determines"] else None
                col_info["determined_by"] = fd_info["determined_by"] if fd_info["determined_by"] else None

        if "cardinality_relationships" not in data:
            data["cardinality_relationships"] = {}
        data["cardinality_relationships"]["functional_dependencies"] = all_fds
        data["cardinality_relationships"]["cardinality"] = all_cardinality
        data["cardinality_relationships"]["description"] = cardinality_desc

        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)

        print(f"  -> FDs: {len(all_fds)}, 1:1: {len(all_cardinality['1:1'])}, N:1: {len(all_cardinality['N:1'])}")
        time.sleep(0.5)

    print("\n[Done] All databases processed.")


if __name__ == "__main__":
    main()
