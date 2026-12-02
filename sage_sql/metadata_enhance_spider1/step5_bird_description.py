"""
Step 5 (Spider): 列语义描述增强（Spider 无 BIRD CSV）

为兼容 sage_sql 下游字段，补齐：
- bird_column_name
- bird_column_description
- bird_value_description
- bird_unit
- bird_value_mapping

策略：基于列名/表名/低基数值自动生成，不依赖 database_description CSV。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from sage_sql.metadata_enhance_spider1.common import build_common_parser, resolve_target_paths


def humanize_identifier(name: str) -> str:
    text = re.sub(r"_+", " ", name).strip()
    text = re.sub(r"\s+", " ", text)
    return text


def infer_unit(col_name: str) -> str | None:
    c = col_name.lower()
    unit_hints = {
        "price": "currency",
        "amount": "currency",
        "cost": "currency",
        "salary": "currency",
        "rate": "ratio",
        "ratio": "ratio",
        "percent": "percentage",
        "percentage": "percentage",
        "score": "score",
        "age": "years",
        "year": "year",
        "date": "date",
        "time": "time",
        "lat": "latitude",
        "latitude": "latitude",
        "lng": "longitude",
        "lon": "longitude",
        "longitude": "longitude",
    }
    for key, unit in unit_hints.items():
        if key in c:
            return unit
    return None


def infer_value_mapping(distinct_values: list[str] | None) -> dict | None:
    if not distinct_values:
        return None

    values = [str(v).strip() for v in distinct_values if v is not None]
    if not values:
        return None

    value_set = {v.lower() for v in values}

    yn_sets = [
        {"0", "1"},
        {"n", "y"},
        {"no", "yes"},
        {"false", "true"},
        {"f", "t"},
    ]
    for s in yn_sets:
        if value_set.issubset(s):
            canonical = {
                "0": "No",
                "1": "Yes",
                "n": "No",
                "y": "Yes",
                "no": "No",
                "yes": "Yes",
                "false": "No",
                "true": "Yes",
                "f": "No",
                "t": "Yes",
            }
            return {v: canonical.get(v.lower(), v) for v in values}

    # 对极低基数离散列给出 identity mapping，帮助下游 value linking
    if 2 <= len(values) <= 8:
        return {v: v for v in values}

    return None


def process_split(spider_root: Path, split: str) -> None:
    paths = resolve_target_paths(spider_root, split)[0]

    if not paths.ddl_dir.exists():
        print(f"[SKIP] split={paths.split}: ddl dir not found: {paths.ddl_dir}")
        return

    json_files = sorted(paths.ddl_dir.glob("*.json"))
    if not json_files:
        print(f"[SKIP] split={paths.split}: no JSON found in {paths.ddl_dir}")
        return

    print(f"[INFO] split={paths.split}, input={paths.ddl_dir}")

    for json_path in json_files:
        with json_path.open("r", encoding="utf-8") as f:
            data = json.load(f)

        db_id = data.get("db_id", json_path.stem)
        print(f"[Processing] {db_id} ...")

        matched = 0
        for table_name, table_info in data.get("tables", {}).items():
            table_human = humanize_identifier(table_name)

            for col_name, col_info in table_info.get("columns", {}).items():
                col_human = humanize_identifier(col_name)
                col_type = str(col_info.get("type", "TEXT")).upper()
                is_pk = bool(col_info.get("is_pk", False))
                is_fk = bool(col_info.get("is_fk", False))

                if is_pk:
                    role = "primary key"
                elif is_fk:
                    role = "foreign key"
                else:
                    role = "column"

                col_info["bird_column_name"] = col_human
                col_info["bird_column_description"] = (
                    f"{col_human} ({role}) in table {table_human}; data type {col_type}."
                )

                distinct_values = col_info.get("distinct_values")
                value_mapping = infer_value_mapping(distinct_values)

                if value_mapping:
                    preview_items = list(value_mapping.items())[:6]
                    rendered = "; ".join([f"{k}={v}" for k, v in preview_items])
                    col_info["bird_value_description"] = f"Possible values: {rendered}."
                else:
                    col_info["bird_value_description"] = None

                col_info["bird_unit"] = infer_unit(col_name)
                col_info["bird_value_mapping"] = value_mapping
                matched += 1

        with json_path.open("w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)

        print(f"  -> columns enhanced: {matched}")

    print(f"[Done] split={paths.split}")


def main() -> None:
    parser = build_common_parser("step5_bird_description")
    args = parser.parse_args()

    spider_root = Path(args.spider_root)
    if args.split == "all":
        for split in ("dev", "test"):
            process_split(spider_root, split)
    else:
        process_split(spider_root, args.split)


if __name__ == "__main__":
    main()
