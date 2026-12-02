import json
import logging
import re
import sqlite3

from collections import Counter

from SlideSQL.config.dataset_config import DATASET_DBQA, DATASET_SPIDER2_LITE, get_ddl_json_path, get_db_sqlite_path, get_runtime_dataset

logger = logging.getLogger(__name__)

_SHARDED_PATTERNS = [
    re.compile(r"^(.+)_(\d{8})$"),
    re.compile(r"^(.+)_(\d{6})$"),
    re.compile(r"^(.+)_(\d{4}_q[1-4])$"),
    re.compile(r"^(.+)_(\d{4})$"),
]


def _detect_sharded_groups(tables: dict) -> dict[str, list[str]]:
    prefix_map: dict[str, list[str]] = {}
    for table_name in tables:
        for pat in _SHARDED_PATTERNS:
            m = pat.match(table_name)
            if m:
                prefix = m.group(1)
                suffix = m.group(2)
                if suffix.isdigit() and len(suffix) == 4 and int(suffix) < 1990:
                    continue
                prefix_map.setdefault(prefix, []).append(table_name)
                break
    return {p: ts for p, ts in prefix_map.items() if len(ts) >= 3}


def _columns_match(cols_a: dict, cols_b: dict) -> bool:
    keys_a = set(cols_a.keys())
    keys_b = set(cols_b.keys())
    if keys_a == keys_b:
        return True
    if len(keys_a & keys_b) >= len(keys_a) * 0.8:
        return True
    return False


def _merge_sharded_tables(data: dict) -> dict:
    tables = data.get("tables", {})
    sharded_groups = _detect_sharded_groups(tables)
    if not sharded_groups:
        return data

    merged_count = 0
    for prefix, sharded_names in sharded_groups.items():
        representative = sharded_names[0]
        if representative not in tables:
            continue

        rep_info = tables[representative]
        all_same = all(
            _columns_match(rep_info.get("columns", {}), tables.get(sn, {}).get("columns", {}))
            for sn in sharded_names[1:]
        )
        if not all_same:
            continue

        merged_table = dict(rep_info)
        merged_table["_sharded_count"] = len(sharded_names)
        merged_table["_sharded_pattern"] = f"{prefix}_YYYYMMDD"
        merged_table["_sharded_tables"] = sharded_names

        desc = merged_table.get("description", "")
        shard_note = f"[Date-sharded table: {len(sharded_names)} partitions like {prefix}_YYYYMMDD]"
        if desc:
            merged_table["description"] = f"{desc} {shard_note}"
        else:
            merged_table["description"] = shard_note

        for sn in sharded_names:
            del tables[sn]
        tables[prefix] = merged_table
        merged_count += len(sharded_names) - 1

    if merged_count > 0:
        logger.info("[schema_loader] Merged %d sharded tables into %d groups for db=%s",
                     merged_count, len(sharded_groups), data.get("db_id", "?"))
    return data


def _format_redundant_with(redundant: list[str]) -> str:
    if len(redundant) >= 2:
        return f"redundant_with:{','.join(redundant)} (use this column directly, do NOT JOIN the other table)"
    return f"redundant_with:{redundant[0]} (use this column directly, do NOT JOIN the other table)"


def _enrich_dbqa_schema(data: dict) -> dict:
    """DBQA 专用 schema 增强：
    1. 为缺少 distinct_values/sample_values 的 Enum 列填充实际 distinct 值
    2. 验证 redundant_with 标注——如果两端实际值类型不匹配则移除
    """
    db_id = data.get("db_id", "")
    db_path = get_db_sqlite_path(db_id, DATASET_DBQA)
    if not db_path.exists():
        return data

    try:
        conn = sqlite3.connect(str(db_path))
        cursor = conn.cursor()
    except Exception:
        return data

    try:
        for table_name, table_info in data.get("tables", {}).items():
            try:
                cursor.execute(f'SELECT COUNT(*) FROM [{table_name}]')
                row_count = cursor.fetchone()[0]
                table_info["_row_count"] = row_count
            except Exception:
                pass

            columns = table_info.get("columns", {})
            col_names_in_table = list(columns.keys())

            cursor.execute(f"PRAGMA table_info([{table_name}])")
            pragma_cols = {row[1]: row[2] for row in cursor.fetchall()}

            for col_name, col_info in columns.items():
                cat = col_info.get("llm_column_category", "")
                has_samples = bool(col_info.get("sample_values"))
                has_distinct = bool(col_info.get("distinct_values"))
                has_bird_vm = bool(col_info.get("bird_value_mapping"))
                has_bird_vd = bool(col_info.get("bird_value_description"))

                for key in ("distinct_values", "sample_values"):
                    vals = col_info.get(key)
                    if vals and isinstance(vals, list):
                        cleaned = []
                        dirty = False
                        for v in vals:
                            if isinstance(v, str) and ("\r" in v or "\n" in v):
                                dirty = True
                                cleaned.append(v.replace("\r", "").replace("\n", "").strip())
                            else:
                                cleaned.append(v)
                        if dirty:
                            col_info[key] = cleaned
                            col_info["_has_dirty_whitespace"] = True

                if cat == "Enum" and not has_samples and not has_distinct and not has_bird_vm and not has_bird_vd:
                    try:
                        cursor.execute(f'SELECT DISTINCT [{col_name}] FROM [{table_name}] WHERE [{col_name}] IS NOT NULL AND [{col_name}] != "" LIMIT 30')
                        distinct_vals = [row[0] for row in cursor.fetchall()]
                        if distinct_vals:
                            col_info["distinct_values"] = distinct_vals
                            if not col_info.get("sample_values"):
                                col_info["sample_values"] = distinct_vals[:10]
                            logger.info("[dbqa_schema] Populated distinct_values for %s.%s: %s", table_name, col_name, distinct_vals[:5])
                    except Exception:
                        pass

                if not has_samples and not has_distinct and not has_bird_vm and not has_bird_vd:
                    try:
                        cursor.execute(f'SELECT COUNT(DISTINCT [{col_name}]) FROM [{table_name}] WHERE [{col_name}] IS NOT NULL')
                        unique_count = cursor.fetchone()[0]
                        if 2 <= unique_count <= 30:
                            cursor.execute(f'SELECT DISTINCT [{col_name}] FROM [{table_name}] WHERE [{col_name}] IS NOT NULL LIMIT 30')
                            distinct_vals = [row[0] for row in cursor.fetchall()]
                            if distinct_vals:
                                col_info["distinct_values"] = distinct_vals
                                if not col_info.get("sample_values"):
                                    col_info["sample_values"] = distinct_vals[:10]
                                logger.info("[dbqa_schema] Populated distinct_values for low-cardinality %s.%s (%d unique): %s", table_name, col_name, unique_count, distinct_vals[:5])
                    except Exception:
                        pass

            redundant_to_remove = []
            for col_name, col_info in columns.items():
                rw_list = col_info.get("redundant_with")
                if not rw_list:
                    continue
                if not isinstance(rw_list, list):
                    rw_list = [rw_list]

                validated = []
                for rw_ref in rw_list:
                    if "." not in rw_ref:
                        validated.append(rw_ref)
                        continue
                    ref_table, ref_col = rw_ref.split(".", 1)
                    ref_table_info = data.get("tables", {}).get(ref_table, {})
                    ref_col_info = ref_table_info.get("columns", {}).get(ref_col, {})

                    my_type = col_info.get("type", "TEXT").upper()
                    ref_type = ref_col_info.get("type", "TEXT").upper()
                    if my_type in ("TEXT", "VARTEXT") and ref_type in ("INTEGER", "INT", "REAL"):
                        logger.info("[dbqa_schema] Removing invalid redundant_with: %s.%s -> %s (TEXT vs numeric type)", table_name, col_name, rw_ref)
                        redundant_to_remove.append((col_name, rw_ref))
                        continue
                    if my_type in ("INTEGER", "INT", "REAL") and ref_type in ("TEXT", "VARTEXT"):
                        logger.info("[dbqa_schema] Removing invalid redundant_with: %s.%s -> %s (numeric vs TEXT type)", table_name, col_name, rw_ref)
                        redundant_to_remove.append((col_name, rw_ref))
                        continue

                    my_distinct = col_info.get("distinct_values") or col_info.get("sample_values") or []
                    ref_distinct = ref_col_info.get("distinct_values") or ref_col_info.get("sample_values") or []

                    if my_distinct and ref_distinct:
                        my_sample = str(my_distinct[0])
                        ref_sample = str(ref_distinct[0])
                        my_is_num = my_sample.lstrip("-").replace(".", "").isdigit()
                        ref_is_num = ref_sample.lstrip("-").replace(".", "").isdigit()
                        if my_is_num != ref_is_num:
                            logger.info("[dbqa_schema] Removing invalid redundant_with: %s.%s -> %s (value type mismatch: %s vs %s)", table_name, col_name, rw_ref, my_sample, ref_sample)
                            redundant_to_remove.append((col_name, rw_ref))
                            continue
                        my_vals = {str(v).strip().lower() for v in my_distinct}
                        ref_vals = {str(v).strip().lower() for v in ref_distinct}
                        if my_vals and ref_vals and not my_vals.intersection(ref_vals):
                            logger.info("[dbqa_schema] Removing invalid redundant_with: %s.%s -> %s (no value overlap: %s vs %s)", table_name, col_name, rw_ref, my_sample, ref_sample)
                            redundant_to_remove.append((col_name, rw_ref))
                            continue

                    validated.append(rw_ref)

                if len(validated) < len(rw_list):
                    if validated:
                        col_info["redundant_with"] = validated
                    else:
                        col_info.pop("redundant_with", None)

        invalid_pairs = set()
        for col_name, rw_ref in redundant_to_remove:
            invalid_pairs.add((f"{table_name}.{col_name}", rw_ref))
            invalid_pairs.add((rw_ref, f"{table_name}.{col_name}"))

        rc = data.get("redundant_columns", {})
        cons = rc.get("consistency", [])
        if cons and invalid_pairs:
            filtered = []
            for item in cons:
                pair_key = (item[0], item[1])
                pair_key_rev = (item[1], item[0])
                if pair_key not in invalid_pairs and pair_key_rev not in invalid_pairs:
                    filtered.append(item)
                else:
                    logger.info("[dbqa_schema] Removing invalid redundant_columns entry: %s ≡ %s", item[0], item[1])
            rc["consistency"] = filtered

    finally:
        conn.close()

    referenced_tables = {}
    for table_name, table_info in data.get("tables", {}).items():
        columns = table_info.get("columns", {})
        for col_name, col_info in columns.items():
            rw_list = col_info.get("redundant_with")
            if not rw_list:
                continue
            if not isinstance(rw_list, list):
                rw_list = [rw_list]
            for rw_ref in rw_list:
                if "." not in rw_ref:
                    continue
                ref_table, ref_col = rw_ref.split(".", 1)
                if ref_table == table_name:
                    continue
                if ref_table not in referenced_tables:
                    referenced_tables[ref_table] = {"ref_cols": set(), "source_tables": {}}
                referenced_tables[ref_table]["ref_cols"].add(ref_col)
                if table_name not in referenced_tables[ref_table]["source_tables"]:
                    referenced_tables[ref_table]["source_tables"][table_name] = set()
                referenced_tables[ref_table]["source_tables"][table_name].add(col_name)

    for ref_table, ref_info in referenced_tables.items():
        ref_table_info = data.get("tables", {}).get(ref_table, {})
        if ref_table_info.get("_is_derived"):
            continue
        ref_columns = ref_table_info.get("columns", {})
        non_pk_fk_cols = {cn for cn, ci in ref_columns.items() if not ci.get("is_pk") and not ci.get("is_fk")}
        ref_cols_set = ref_info["ref_cols"]
        uncovered_cols = non_pk_fk_cols - ref_cols_set
        ref_row_count = ref_table_info.get("_row_count", 0)
        if ref_row_count <= 0:
            continue
        for src_table in ref_info["source_tables"]:
            src_table_info = data.get("tables", {}).get(src_table, {})
            src_row_count = src_table_info.get("_row_count", 0)
            if src_row_count > 0 and ref_row_count < src_row_count * 0.1:
                if not uncovered_cols:
                    ref_table_info["_is_derived"] = True
                    ref_table_info["_derived_from"] = src_table
                    logger.info("[dbqa_schema] Marked %s as DERIVED from %s (%d vs %d rows, all %d data cols covered by redundant_with)", ref_table, src_table, ref_row_count, src_row_count, len(non_pk_fk_cols))
                    break
                else:
                    ref_desc = (ref_table_info.get("description") or "").lower()
                    derived_keywords = ["aggregat", "summar", "target", "subset", "derived", "materialized"]
                    if any(kw in ref_desc for kw in derived_keywords):
                        ref_table_info["_is_derived"] = True
                        ref_table_info["_derived_from"] = src_table
                        logger.info("[dbqa_schema] Marked %s as DERIVED from %s (%d vs %d rows, description suggests derived table)", ref_table, src_table, ref_row_count, src_row_count)
                        break

    return data


_SQLITE_TYPE_MAP = {
    "jsonb": "TEXT",
    "json": "TEXT",
    "boolean": "INTEGER",
    "point": "TEXT",
    "bigint": "INTEGER",
    "smallint": "INTEGER",
    "double precision": "REAL",
    "bytea": "BLOB",
    "uuid": "TEXT",
}


def _convert_sqlite_types(data: dict) -> dict:
    db_type = data.get("db_type", "")
    if db_type != "sqlite":
        return data

    has_json_col = False
    for table_info in data.get("tables", {}).values():
        for col_info in table_info.get("columns", {}).values():
            orig = col_info.get("type", "")
            low = orig.lower().strip()

            mapped = _SQLITE_TYPE_MAP.get(low)
            if mapped:
                col_info["type"] = mapped
                if low in ("jsonb", "json"):
                    has_json_col = True
                    col_info["_original_type"] = orig
                    col_info["llm_format_description"] = (
                        col_info.get("llm_format_description", "")
                        + " [JSON text: use json_extract(col,'$.key') to access fields]"
                    ).strip()
                continue

            if re.match(r"^character\s*\(\d+\)$", low):
                col_info["type"] = "TEXT"
                col_info["_original_type"] = orig
            elif re.match(r"^character\s+varying\s*\(\d+\)$", low):
                col_info["type"] = "TEXT"
                col_info["_original_type"] = orig
            elif re.match(r"^numeric\s*\(\d+,\s*\d+\)$", low):
                col_info["type"] = "REAL"
                col_info["_original_type"] = orig
            elif re.match(r"^timestamp", low):
                col_info["type"] = "TEXT"
                col_info["_original_type"] = orig

    if has_json_col and "sqlite_json_hint" not in data:
        data["sqlite_json_hint"] = True

    return data


def load_enhanced_schema(db_id: str) -> dict:
    json_path = get_ddl_json_path(db_id)
    if not json_path.exists():
        alt_path = json_path.parent / f"sf_{db_id}.json"
        if alt_path.exists():
            json_path = alt_path
        else:
            raise FileNotFoundError(f"Enhanced schema JSON not found: {json_path} or {alt_path}")

    with open(json_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    if get_runtime_dataset() == DATASET_DBQA:
        data = _enrich_dbqa_schema(data)

    if get_runtime_dataset() == DATASET_SPIDER2_LITE:
        data = _convert_sqlite_types(data)
        data = _merge_sharded_tables(data)

    return data


def load_raw_schema(db_id: str) -> dict:
    return load_enhanced_schema(db_id)


def _clean_text(s: str) -> str:
    s = s.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    s = s.replace("\xa0", " ")
    s = re.sub(r" {2,}", " ", s)
    return s.strip()


def format_raw_schema(raw_schema: dict) -> str:
    return format_schema_for_linking(raw_schema)

def format_schema_for_linking(data: dict, ablation_config: dict | None = None) -> str:
    abl = ablation_config or {}
    show_column_content = abl.get("column_content", True)
    show_struct_relation = abl.get("struct_relation", True)

    lines: list[str] = []
    lines.append(f"Database: {data['db_id']}")

    db_type = data.get("db_type", "")
    if db_type:
        lines.append(f"DB Type: {db_type}")
        if db_type == "snowflake":
            lines.append("Note: Always double-quote column names (e.g., \"column_name\"). Column names are case-sensitive in Snowflake — unquoted identifiers are uppercased. Use fully-qualified table names as shown in the schema (e.g., DB.SCHEMA.TABLE). Wrap each part of a qualified name in double quotes if it contains lowercase characters (e.g., \"DB\".\"SCHEMA\".\"TABLE\").")
        elif db_type == "bigquery":
            lines.append("Note: Use short table names in SQL (e.g., 'sales' not 'project.dataset.sales'). Table qualification will be added automatically.")
        elif db_type == "sqlite":
            sqlite_notes = ["Note: This is a SQLite database. Use SQLite-compatible SQL syntax."]
            if data.get("sqlite_json_hint"):
                sqlite_notes.append("For JSON columns stored as text, use json_extract(col, '$.key') instead of ->> or ->.")
            sqlite_notes.append("Use strftime() for date/time operations. Use REAL for decimal numbers.")
            lines.append(" ".join(sqlite_notes))

    lines.append("")

    cr = data.get("cardinality_relationships", {}) if show_struct_relation else {}
    rc = data.get("redundant_columns", {}) if show_struct_relation else {}

    for table_name, table_info in data["tables"].items():
        display_name = table_name
        if db_type == "snowflake":
            proj_ds = table_info.get("proj_dataset", "")
            if proj_ds:
                display_name = f'{proj_ds}."{table_name}"'
            else:
                display_name = f'"{table_name}"'
        lines.append(f"Table: {display_name}")

        if show_struct_relation:
            pk_cols = table_info.get("primary_key", [])
            if pk_cols:
                lines.append(f"  Primary Key: {', '.join(pk_cols)}")

            ref_by = table_info.get("referenced_by", [])
            if ref_by:
                lines.append(f"  Referenced By: {', '.join(ref_by)}")

            desc = table_info.get("description", "")
            if desc:
                lines.append(f"  Description: {_clean_text(desc)}")

        lines.append("  Columns:")
        for col_name, col_info in table_info["columns"].items():
            display_col = f'"{col_name}"' if db_type == "snowflake" else col_name
            parts = [f"    {display_col} ({col_info.get('type', 'TEXT')})"]

            annotations = []

            if col_info.get("is_pk"):
                annotations.append("PK")
            if col_info.get("is_fk") and col_info.get("fk_reference"):
                annotations.append(f"FK→{col_info['fk_reference']}")

            if show_column_content:
                category = col_info.get("llm_column_category")
                if category:
                    annotations.append(category)

                llm_fmt = col_info.get("llm_format_description")
                if llm_fmt:
                    annotations.append(_clean_text(llm_fmt))

            bird_desc = col_info.get("bird_column_description") or col_info.get("description")
            if bird_desc and bird_desc.lower() != col_name.lower():
                cleaned = _clean_text(bird_desc)
                llm_fmt = col_info.get("llm_format_description") if show_column_content else None
                if not llm_fmt or cleaned.lower() not in llm_fmt.lower():
                    annotations.append(f"desc:{cleaned}")

            bird_vd = col_info.get("bird_value_description")
            if bird_vd:
                cleaned_vd = _clean_text(str(bird_vd))
                if len(cleaned_vd) > 500:
                    cleaned_vd = cleaned_vd[:497] + "..."
                llm_fmt = col_info.get("llm_format_description") if show_column_content else None
                if not llm_fmt or cleaned_vd.lower() not in llm_fmt.lower():
                    annotations.append(f"note:{cleaned_vd}")

            bird_vm = col_info.get("bird_value_mapping")
            if bird_vm:
                vm_str = json.dumps(bird_vm, ensure_ascii=False)
                if len(vm_str) > 100:
                    vm_str = vm_str[:97] + "..."
                annotations.append(f"values:{vm_str}")
            elif show_column_content:
                distinct = col_info.get("distinct_values")
                if distinct and len(distinct) <= 10:
                    annotations.append(f"distinct:{json.dumps(distinct, ensure_ascii=False)}")

            if show_column_content:
                sample = col_info.get("sample_values")
                if sample and not bird_vm and not distinct:
                    s = json.dumps(sample[:3], ensure_ascii=False)
                    annotations.append(f"sample:{s}")

                data_range = col_info.get("data_range")
                if data_range:
                    range_parts = []
                    for k in ["min", "max"]:
                        if k in data_range:
                            range_parts.append(f"{k}={data_range[k]}")
                    if range_parts:
                        annotations.append(f"range[{', '.join(range_parts)}]")

            if show_struct_relation:
                redundant = col_info.get("redundant_with")
                if redundant:
                    annotations.append(_format_redundant_with(redundant))

            if annotations:
                parts.append("  -- " + " | ".join(annotations))

            lines.append("".join(parts))

        lines.append("")

    if cr.get("cardinality", {}).get("1:1"):
        lines.append("1:1 Relationships:")
        for pair in cr["cardinality"]["1:1"]:
            lines.append(f"  {pair[0]} ↔ {pair[1]}")
        lines.append("")

    if cr.get("cardinality", {}).get("N:1"):
        lines.append("N:1 Relationships (non-trivial, PK→non-PK is N:1 by default):")
        for pair in cr["cardinality"]["N:1"]:
            lines.append(f"  {pair[0]} → {pair[1]}")
        lines.append("")

    cons = rc.get("consistency", [])
    incons = rc.get("inconsistency", [])
    if cons:
        lines.append("Consistent Redundant Columns (data is identical, use either freely):")
        for item in cons:
            lines.append(f"  {item[0]} ≡ {item[1]}")
        lines.append("")
    if incons:
        lines.append("Inconsistent Redundant Columns (data differs, choose carefully):")
        for item in incons:
            lines.append(f"  {item[0]} ≈ {item[1]}")
        lines.append("")

    return "\n".join(lines)


def _parse_value_description(bvd: str) -> list[tuple[str, str]]:
    """解析bird_value_description中的值映射，返回[(db_value, display_value), ...]"""
    mappings = []
    patterns = [
        r"[•\-\*]\s*(\d{1,3})\s*[-–—]\s*([^\n·,;]+?)(?:\s*[·,;]|\s*\n|\s*$)",
        r"(\d+)\s*=\s*([^\n·,;]+?)(?:\s*[·,;]|\s*$)",
        r"([A-Z])\s*=\s*([^\n·,;]+?)(?:\s*[·,;]|\s*$)",
    ]
    for pat in patterns:
        for m in re.finditer(pat, bvd):
            db_val = m.group(1).strip()
            display_val = m.group(2).strip().rstrip("*")
            if display_val and len(display_val) > 2 and display_val.lower() not in (
                "y", "n", "not useful", "unuseful", "same as 1"
            ):
                if not any(existing[0] == db_val for existing in mappings):
                    mappings.append((db_val, display_val))
    return mappings


def _extract_join_paths(data: dict, relevant_tables: list[str] | None = None) -> list[str]:
    """从schema中提取表之间的JOIN路径信息，用于指导LLM正确JOIN"""
    tables_set = set(relevant_tables) if relevant_tables else set(data["tables"].keys())
    join_paths = []
    seen_pairs = set()

    for table_name, table_info in data["tables"].items():
        if table_name not in tables_set:
            continue
        for col_name, col_info in table_info["columns"].items():
            if col_info.get("is_fk") and col_info.get("fk_reference"):
                fk_ref = col_info["fk_reference"]
                # fk_ref 格式: "table.column" 或 "table(col)"
                ref_table = fk_ref.split(".")[0].split("(")[0]
                if ref_table in tables_set and ref_table != table_name:
                    pair_key = tuple(sorted([table_name, ref_table]))
                    if pair_key not in seen_pairs:
                        seen_pairs.add(pair_key)
                        # 找到两个表之间的FK列
                        fk_col = f"{table_name}.{col_name}"
                        ref_col = fk_ref
                        join_paths.append(f"{table_name}.{col_name} = {ref_col}")

    return join_paths


def format_schema_for_generation(
    data: dict,
    relevant_tables: list[str] | None = None,
    relevant_columns: dict[str, list[str]] | None = None,
    ablation_config: dict | None = None,
) -> str:
    """生成DDL格式的schema文本。

    Args:
        data: 增强schema数据
        relevant_tables: 需要包含的表名列表
        relevant_columns: 每个表需要包含的列名列表 {table_name: [col1, col2, ...]}
            如果为None，则包含所有列；如果为空列表，则只包含PK/FK列
        ablation_config: 消融实验配置，控制是否输出增强字段
    """
    abl = ablation_config or {}
    show_column_content = abl.get("column_content", True)
    show_struct_relation = abl.get("struct_relation", True)

    lines: list[str] = []
    lines.append(f"Database: {data['db_id']}")

    db_type = data.get("db_type", "")
    if db_type:
        lines.append(f"-- DB Type: {db_type}")
        if db_type == "snowflake":
            lines.append('-- Note: ALWAYS double-quote column names. Column names are case-sensitive — unquoted identifiers are uppercased. Use fully-qualified table names as shown in DDL (e.g., DB.SCHEMA."TABLE"). Tables may reside in different schemas within the same database.')
        elif db_type == "bigquery":
            lines.append("-- Note: Use short table names in SQL. Table qualification will be added automatically.")

    lines.append("")

    tables_to_include = relevant_tables or list(data["tables"].keys())

    for table_name in tables_to_include:
        if table_name not in data["tables"]:
            continue
        table_info = data["tables"][table_name]

        # 确定该表需要输出的列
        table_relevant_cols = None
        if relevant_columns is not None:
            table_relevant_cols = relevant_columns.get(table_name)

        table_desc = table_info.get("description", "")
        row_count = table_info.get("_row_count")
        is_derived = table_info.get("_is_derived", False)
        derived_from = table_info.get("_derived_from", "")
        desc_parts = []
        if table_desc:
            cleaned_desc = _clean_text(table_desc)
            if len(cleaned_desc) > 400:
                cleaned_desc = cleaned_desc[:397] + "..."
            desc_parts.append(cleaned_desc)
        if row_count is not None:
            desc_parts.append(f"[{row_count:,} rows]")
        if is_derived and derived_from:
            desc_parts.append(f"DERIVED/AGGREGATED from {derived_from} — prefer {derived_from} for most queries")
        if desc_parts:
            lines.append(f"-- {' | '.join(desc_parts)}")

        display_table_name = table_name
        if db_type == "snowflake":
            proj_ds = table_info.get("proj_dataset", "")
            if proj_ds:
                display_table_name = f'{proj_ds}."{table_name}"'
            else:
                display_table_name = f'"{table_name}"'
        lines.append(f"CREATE TABLE {display_table_name} (")

        col_lines = []
        pk_cols = table_info.get("primary_key", [])
        for col_name, col_info in table_info["columns"].items():
            if table_relevant_cols is not None:
                is_pk = col_info.get("is_pk", False)
                is_fk = col_info.get("is_fk", False)
                col_in_relevant = col_name in table_relevant_cols
                if not col_in_relevant and not is_pk and not is_fk:
                    continue
            display_col_name = f'"{col_name}"' if db_type == "snowflake" else col_name
            col_type = col_info.get('type', 'TEXT')
            col_line = f"  {display_col_name} {col_type}"
            annotations = []

            if db_type == "snowflake" and col_type.upper() in ("VARIANT", "ARRAY", "OBJECT"):
                annotations.append("semi-structured: use LATERAL FLATTEN or col:key::TYPE")

            if db_type == "snowflake" and col_type.upper() in ("NUMBER", "INTEGER", "INT", "NUMERIC", "DECIMAL"):
                if re.search(r'date|time|year', col_name, re.IGNORECASE):
                    annotations.append("INTEGER date (YYYYMMDD): compare as numbers, e.g. BETWEEN 20100101 AND 20181231; extract year with FLOOR(col/10000)")

            if col_info.get("is_pk"):
                annotations.append("PK")
            if col_info.get("is_fk") and col_info.get("fk_reference"):
                annotations.append(f"FK→{col_info['fk_reference']}")

            # ColumnContent 消融：llm_format_description, llm_column_category, 值域, 分布
            if show_column_content:
                llm_fmt = col_info.get("llm_format_description")
                if llm_fmt:
                    annotations.append(_clean_text(llm_fmt))

                category = col_info.get("llm_column_category")
                if category and not llm_fmt:
                    annotations.append(category)

            bird_desc = col_info.get("bird_column_description") or col_info.get("description")
            if bird_desc and bird_desc.lower() != col_name.lower():
                cleaned = _clean_text(bird_desc)
                llm_fmt = col_info.get("llm_format_description") if show_column_content else None
                if not llm_fmt or cleaned.lower() not in llm_fmt.lower():
                    annotations.append(f"desc:{cleaned}")

            bird_vd = col_info.get("bird_value_description")
            vd_mappings = _parse_value_description(str(bird_vd)) if bird_vd else []
            if vd_mappings:
                vm_dict = {db_val: display_val for db_val, display_val in vd_mappings}
                vm_str = json.dumps(vm_dict, ensure_ascii=False)
                if len(vm_str) > 300:
                    vm_str = vm_str[:297] + "..."
                annotations.append(f"values:{vm_str}")
                if bird_vd:
                    desc_lines = []
                    for line in str(bird_vd).split("\n"):
                        stripped = line.strip()
                        if not stripped:
                            continue
                        if re.match(r'^[•\-\*]\s*\d', stripped) or re.match(r'^\d+\s*[-–—=]', stripped):
                            continue
                        desc_lines.append(stripped)
                    if desc_lines:
                        cleaned_vd = _clean_text(" ".join(desc_lines))
                        if len(cleaned_vd) > 300:
                            cleaned_vd = cleaned_vd[:297] + "..."
                        llm_fmt = col_info.get("llm_format_description") if show_column_content else None
                        if cleaned_vd and (not llm_fmt or cleaned_vd.lower() not in llm_fmt.lower()):
                            annotations.append(f"note:{cleaned_vd}")
            elif bird_vd:
                cleaned_vd = _clean_text(str(bird_vd))
                if len(cleaned_vd) > 500:
                    cleaned_vd = cleaned_vd[:497] + "..."
                llm_fmt = col_info.get("llm_format_description") if show_column_content else None
                if not llm_fmt or cleaned_vd.lower() not in llm_fmt.lower():
                    annotations.append(f"note:{cleaned_vd}")

            bird_vm = col_info.get("bird_value_mapping")
            if bird_vm:
                vm_str = json.dumps(bird_vm, ensure_ascii=False)
                if len(vm_str) > 300:
                    vm_str = vm_str[:297] + "..."
                annotations.append(f"values:{vm_str}")
            elif not vd_mappings and show_column_content:
                distinct = col_info.get("distinct_values")
                if distinct and len(distinct) <= 30:
                    annotations.append(f"distinct:{json.dumps(distinct, ensure_ascii=False)}")

            if show_column_content:
                sample = col_info.get("sample_values")
                if sample and not bird_vm and not vd_mappings:
                    unique_count = col_info.get("distribution", {}).get("unique_count", 999)
                    n_samples = 10 if unique_count <= 60 else 5
                    s = json.dumps(sample[:n_samples], ensure_ascii=False)
                    annotations.append(f"sample:{s}")

            if col_info.get("_has_dirty_whitespace"):
                annotations.append("⚠ values contain hidden whitespace — use LIKE or TRIM() for matching")

            # StructRelation 消融：redundant_with
            if show_struct_relation:
                redundant = col_info.get("redundant_with")
                if redundant:
                    annotations.append(_format_redundant_with(redundant))

            if annotations:
                col_line += "  -- " + " | ".join(annotations)
            col_lines.append(col_line)

        if pk_cols and show_struct_relation:
            col_lines.append(f"  PRIMARY KEY ({', '.join(pk_cols)})")

        lines.append(",\n".join(col_lines))
        lines.append(");")
        lines.append("")

    # 添加JOIN路径信息
    join_paths = _extract_join_paths(data, tables_to_include)
    if join_paths:
        lines.append("Available JOIN paths (use these to connect tables):")
        for jp in join_paths:
            lines.append(f"  {jp}")
        lines.append("")

    if show_struct_relation:
        cr = data.get("cardinality_relationships", {})
        cross_table_n1 = []
        for pair in cr.get("cardinality", {}).get("N:1", []):
            t1 = pair[0].split(".")[0]
            t2 = pair[1].split(".")[0]
            if t1 != t2:
                cross_table_n1.append(pair)

        if cross_table_n1:
            lines.append("Cross-table Relationships:")
            for pair in cross_table_n1:
                lines.append(f"  {pair[0]} → {pair[1]}")
            lines.append("")

        rc = data.get("redundant_columns", {})
        cons = rc.get("consistency", [])
        if cons:
            lines.append("Consistent Redundant Columns:")
            for item in cons:
                lines.append(f"  {item[0]} ≡ {item[1]}")
            lines.append("")

    return "\n".join(lines)


def format_schema_compact(
    data: dict,
    relevant_tables: list[str] | None = None,
    ablation_config: dict | None = None,
) -> str:
    """生成精简的schema文本，只包含列名+类型+关键注释（note/values），用于validator。

    与format_schema_for_generation不同，这个函数：
    - 不输出llm_format_description、sample、distinct等冗长注释
    - 只保留note和values（validator需要这些来检查值映射）
    - 输出格式更紧凑
    """
    abl = ablation_config or {}
    show_struct_relation = abl.get("struct_relation", True)

    lines: list[str] = []
    lines.append(f"Database: {data['db_id']}")
    lines.append("")

    tables_to_include = relevant_tables or list(data["tables"].keys())

    for table_name in tables_to_include:
        if table_name not in data["tables"]:
            continue
        table_info = data["tables"][table_name]

        lines.append(f"CREATE TABLE {table_name} (")

        col_lines = []
        pk_cols = table_info.get("primary_key", [])
        for col_name, col_info in table_info["columns"].items():
            col_line = f"  {col_name} {col_info.get('type', 'TEXT')}"
            annotations = []

            if col_info.get("is_pk"):
                annotations.append("PK")
            if col_info.get("is_fk") and col_info.get("fk_reference"):
                annotations.append(f"FK→{col_info['fk_reference']}")

            # 只保留note和values（validator检查值映射需要）
            bird_vd = col_info.get("bird_value_description")
            if bird_vd:
                cleaned_vd = _clean_text(str(bird_vd))
                if len(cleaned_vd) > 200:
                    cleaned_vd = cleaned_vd[:197] + "..."
                annotations.append(f"note:{cleaned_vd}")

            bird_vm = col_info.get("bird_value_mapping")
            if bird_vm:
                vm_str = json.dumps(bird_vm, ensure_ascii=False)
                if len(vm_str) > 200:
                    vm_str = vm_str[:197] + "..."
                annotations.append(f"values:{vm_str}")

            # redundant_with受struct_relation消融控制
            if show_struct_relation:
                redundant = col_info.get("redundant_with")
                if redundant:
                    annotations.append(_format_redundant_with(redundant))

            if annotations:
                col_line += "  -- " + " | ".join(annotations)
            col_lines.append(col_line)

        if pk_cols and show_struct_relation:
            col_lines.append(f"  PRIMARY KEY ({', '.join(pk_cols)})")

        lines.append(",\n".join(col_lines))
        lines.append(");")
        lines.append("")

    # 添加JOIN路径
    join_paths = _extract_join_paths(data, tables_to_include)
    if join_paths:
        lines.append("Available JOIN paths:")
        for jp in join_paths:
            lines.append(f"  {jp}")
        lines.append("")

    return "\n".join(lines)
