import json
import logging
import math
import sqlite3
from pathlib import Path
from threading import Lock

import pandas as pd

from sage_sql.agents.spider_process_sql import Schema, get_schema, get_sql
from sage_sql.agents.state import AgentState, StopExecution
from sage_sql.config.dataset_config import (
    DATASET_BIRD_DEV,
    DATASET_SPIDER_DEV,
    DATASET_SPIDER_TEST,
    DATASET_DBQA,
    DATASET_SPIDER2_LITE,
    get_dataset_paths,
    get_db_sqlite_path,
    get_runtime_dataset,
    get_spider2_db_type,
    get_spider2_gold_results,
    get_spider2_gold_sql,
)
from sage_sql.stop_event import should_stop

logger = logging.getLogger(__name__)

EVALUATION_TIMEOUT = 30.0

# Spider evaluation behavior follows the provided official-like script.
DISABLE_VALUE = True
DISABLE_DISTINCT = True
TABLE_TYPE = {
    "sql": "sql",
    "table_unit": "table_unit",
}
AGG_OPS = ("none", "max", "min", "count", "sum", "avg")

_SPIDER_KMAP_CACHE: dict[str, dict[str, dict[str, str]]] = {}
_SPIDER_KMAP_LOCK = Lock()


def _execute_sql(sql: str, db_path: Path) -> tuple[list[tuple], int]:
    conn = sqlite3.connect(str(db_path))
    cursor = conn.cursor()
    cursor.execute(sql)
    results = cursor.fetchall()
    col_count = len(cursor.description) if cursor.description else 0
    conn.close()
    return results, col_count


def _bird_exec_match(predicted_rows: list[tuple], gold_rows: list[tuple]) -> int:
    # Keep BIRD behavior: set comparison (ignores order and duplicates).
    return 1 if set(predicted_rows) == set(gold_rows) else 0


def _empty_sql_ast() -> dict:
    return {
        "except": None,
        "from": {
            "conds": [],
            "table_units": [],
        },
        "groupBy": [],
        "having": [],
        "intersect": None,
        "limit": None,
        "orderBy": [],
        "select": [False, []],
        "union": None,
        "where": [],
    }


def _spider_tables_json_path(dataset_key: str) -> Path:
    dataset_root = get_dataset_paths(dataset_key).dataset_json.parent
    if dataset_key == DATASET_SPIDER_TEST:
        table_path = dataset_root / "test_tables.json"
        if table_path.exists():
            return table_path
    return dataset_root / "tables.json"


def build_valid_col_units(table_units: list, schema: Schema) -> list[str]:
    col_ids = [table_unit[1] for table_unit in table_units if table_unit[0] == TABLE_TYPE["table_unit"]]
    prefixes = [col_id[:-2] for col_id in col_ids]
    valid_col_units = []
    for value in schema.idMap.values():
        if "." in value and value[: value.index(".")] in prefixes:
            valid_col_units.append(value)
    return valid_col_units


def rebuild_cond_unit_val(cond_unit):
    if cond_unit is None or not DISABLE_VALUE:
        return cond_unit

    not_op, op_id, val_unit, val1, val2 = cond_unit
    if type(val1) is not dict:
        val1 = None
    else:
        val1 = rebuild_sql_val(val1)
    if type(val2) is not dict:
        val2 = None
    else:
        val2 = rebuild_sql_val(val2)
    return not_op, op_id, val_unit, val1, val2


def rebuild_condition_val(condition):
    if condition is None or not DISABLE_VALUE:
        return condition

    res = []
    for idx, it in enumerate(condition):
        if idx % 2 == 0:
            res.append(rebuild_cond_unit_val(it))
        else:
            res.append(it)
    return res


def rebuild_sql_val(sql):
    if sql is None or not DISABLE_VALUE:
        return sql

    sql["from"]["conds"] = rebuild_condition_val(sql["from"]["conds"])
    sql["having"] = rebuild_condition_val(sql["having"])
    sql["where"] = rebuild_condition_val(sql["where"])
    sql["intersect"] = rebuild_sql_val(sql["intersect"])
    sql["except"] = rebuild_sql_val(sql["except"])
    sql["union"] = rebuild_sql_val(sql["union"])

    return sql


def rebuild_col_unit_col(valid_col_units, col_unit, kmap):
    if col_unit is None:
        return col_unit

    agg_id, col_id, distinct = col_unit
    if col_id in kmap and col_id in valid_col_units:
        col_id = kmap[col_id]
    if DISABLE_DISTINCT:
        distinct = None
    return agg_id, col_id, distinct


def rebuild_val_unit_col(valid_col_units, val_unit, kmap):
    if val_unit is None:
        return val_unit

    unit_op, col_unit1, col_unit2 = val_unit
    col_unit1 = rebuild_col_unit_col(valid_col_units, col_unit1, kmap)
    col_unit2 = rebuild_col_unit_col(valid_col_units, col_unit2, kmap)
    return unit_op, col_unit1, col_unit2


def rebuild_table_unit_col(valid_col_units, table_unit, kmap):
    if table_unit is None:
        return table_unit

    table_type, col_unit_or_sql = table_unit
    if isinstance(col_unit_or_sql, tuple):
        col_unit_or_sql = rebuild_col_unit_col(valid_col_units, col_unit_or_sql, kmap)
    return table_type, col_unit_or_sql


def rebuild_cond_unit_col(valid_col_units, cond_unit, kmap):
    if cond_unit is None:
        return cond_unit

    not_op, op_id, val_unit, val1, val2 = cond_unit
    val_unit = rebuild_val_unit_col(valid_col_units, val_unit, kmap)
    return not_op, op_id, val_unit, val1, val2


def rebuild_condition_col(valid_col_units, condition, kmap):
    for idx in range(len(condition)):
        if idx % 2 == 0:
            condition[idx] = rebuild_cond_unit_col(valid_col_units, condition[idx], kmap)
    return condition


def rebuild_select_col(valid_col_units, sel, kmap):
    if sel is None:
        return sel
    distinct, selected_items = sel
    new_list = []
    for item in selected_items:
        agg_id, val_unit = item
        new_list.append((agg_id, rebuild_val_unit_col(valid_col_units, val_unit, kmap)))
    if DISABLE_DISTINCT:
        distinct = None
    return distinct, new_list


def rebuild_from_col(valid_col_units, from_clause, kmap):
    if from_clause is None:
        return from_clause

    from_clause["table_units"] = [
        rebuild_table_unit_col(valid_col_units, table_unit, kmap)
        for table_unit in from_clause["table_units"]
    ]
    from_clause["conds"] = rebuild_condition_col(valid_col_units, from_clause["conds"], kmap)
    return from_clause


def rebuild_group_by_col(valid_col_units, group_by, kmap):
    if group_by is None:
        return group_by

    return [rebuild_col_unit_col(valid_col_units, col_unit, kmap) for col_unit in group_by]


def rebuild_order_by_col(valid_col_units, order_by, kmap):
    if order_by is None or len(order_by) == 0:
        return order_by

    direction, val_units = order_by
    new_val_units = [rebuild_val_unit_col(valid_col_units, val_unit, kmap) for val_unit in val_units]
    return direction, new_val_units


def rebuild_sql_col(valid_col_units, sql, kmap):
    if sql is None:
        return sql

    sql["select"] = rebuild_select_col(valid_col_units, sql["select"], kmap)
    sql["from"] = rebuild_from_col(valid_col_units, sql["from"], kmap)
    sql["where"] = rebuild_condition_col(valid_col_units, sql["where"], kmap)
    sql["groupBy"] = rebuild_group_by_col(valid_col_units, sql["groupBy"], kmap)
    sql["orderBy"] = rebuild_order_by_col(valid_col_units, sql["orderBy"], kmap)
    sql["having"] = rebuild_condition_col(valid_col_units, sql["having"], kmap)
    sql["intersect"] = rebuild_sql_col(valid_col_units, sql["intersect"], kmap)
    sql["except"] = rebuild_sql_col(valid_col_units, sql["except"], kmap)
    sql["union"] = rebuild_sql_col(valid_col_units, sql["union"], kmap)

    return sql


def has_agg(unit):
    return unit[0] != AGG_OPS.index("none")


def build_foreign_key_map(entry: dict) -> dict[str, str]:
    cols_orig = entry["column_names_original"]
    tables_orig = entry["table_names_original"]

    cols = []
    for col_orig in cols_orig:
        if col_orig[0] >= 0:
            table_name = tables_orig[col_orig[0]]
            col_name = col_orig[1]
            cols.append("__" + table_name.lower() + "." + col_name.lower() + "__")
        else:
            cols.append("__all__")

    def keyset_in_list(k1, k2, k_list):
        for k_set in k_list:
            if k1 in k_set or k2 in k_set:
                return k_set
        new_k_set = set()
        k_list.append(new_k_set)
        return new_k_set

    foreign_key_list = []
    for key1, key2 in entry["foreign_keys"]:
        key_set = keyset_in_list(key1, key2, foreign_key_list)
        key_set.add(key1)
        key_set.add(key2)

    foreign_key_map = {}
    for key_set in foreign_key_list:
        sorted_list = sorted(list(key_set))
        canonical_idx = sorted_list[0]
        for idx in sorted_list:
            foreign_key_map[cols[idx]] = cols[canonical_idx]

    return foreign_key_map


def build_foreign_key_map_from_json(table_path: Path) -> dict[str, dict[str, str]]:
    with open(table_path, encoding="utf-8") as f:
        data = json.load(f)
    tables = {}
    for entry in data:
        tables[entry["db_id"]] = build_foreign_key_map(entry)
    return tables


def _get_spider_kmaps(dataset_key: str) -> dict[str, dict[str, str]]:
    table_path = _spider_tables_json_path(dataset_key).resolve()
    cache_key = str(table_path)

    with _SPIDER_KMAP_LOCK:
        cached = _SPIDER_KMAP_CACHE.get(cache_key)
        if cached is not None:
            return cached

    if not table_path.exists():
        logger.warning("  -> EX Spider: table json not found: %s", table_path)
        kmaps = {}
    else:
        kmaps = build_foreign_key_map_from_json(table_path)

    with _SPIDER_KMAP_LOCK:
        _SPIDER_KMAP_CACHE[cache_key] = kmaps
    return kmaps


def eval_exec_match(db: str, p_str: str, g_str: str, pred: dict, gold: dict) -> bool:
    conn = sqlite3.connect(db)
    cursor = conn.cursor()
    try:
        try:
            cursor.execute(p_str)
            p_res = cursor.fetchall()
        except Exception:
            return False

        cursor.execute(g_str)
        q_res = cursor.fetchall()

        def res_map(res, val_units):
            result_map = {}
            for idx, val_unit in enumerate(val_units):
                key = (
                    tuple(val_unit[1])
                    if not val_unit[2]
                    else (val_unit[0], tuple(val_unit[1]), tuple(val_unit[2]))
                )
                result_map[key] = [row[idx] for row in res]
            return result_map

        p_val_units = [unit[1] for unit in pred["select"][1]]
        q_val_units = [unit[1] for unit in gold["select"][1]]
        return res_map(p_res, p_val_units) == res_map(q_res, q_val_units)
    finally:
        conn.close()


def _spider_exec_match(predicted_sql: str, gold_sql: str, db_path: Path, dataset_key: str, db_id: str) -> int:
    schema = Schema(get_schema(str(db_path)))

    try:
        g_sql = get_sql(schema, gold_sql)
    except Exception as exc:
        logger.warning("  -> EX Spider: failed to parse gold SQL: %s", exc)
        return 0

    try:
        p_sql = get_sql(schema, predicted_sql)
    except Exception:
        # Keep behavior of official evaluator loop: invalid prediction -> empty SQL AST.
        p_sql = _empty_sql_ast()

    kmaps = _get_spider_kmaps(dataset_key)
    kmap = kmaps.get(db_id, {})

    g_valid_col_units = build_valid_col_units(g_sql["from"]["table_units"], schema)
    g_sql = rebuild_sql_val(g_sql)
    g_sql = rebuild_sql_col(g_valid_col_units, g_sql, kmap)

    p_valid_col_units = build_valid_col_units(p_sql["from"]["table_units"], schema)
    p_sql = rebuild_sql_val(p_sql)
    p_sql = rebuild_sql_col(p_valid_col_units, p_sql, kmap)

    try:
        return 1 if eval_exec_match(str(db_path), predicted_sql, gold_sql, p_sql, g_sql) else 0
    except Exception as exc:
        logger.warning("  -> EX Spider: execution comparison failed: %s", exc)
        return 0


_SPIDER2_EVAL_CACHE: dict[str, dict] = {}
_SPIDER2_EVAL_LOCK = Lock()


def _load_spider2_eval_standards() -> dict:
    with _SPIDER2_EVAL_LOCK:
        if _SPIDER2_EVAL_CACHE:
            return _SPIDER2_EVAL_CACHE
    paths = get_dataset_paths(DATASET_SPIDER2_LITE)
    eval_jsonl = paths.gold_result_dir.parent / "spider2lite_eval.jsonl" if paths.gold_result_dir else None
    if not eval_jsonl or not eval_jsonl.exists():
        return {}
    standards = {}
    with open(eval_jsonl, encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            item = json.loads(line)
            standards[item["instance_id"]] = item
    with _SPIDER2_EVAL_LOCK:
        _SPIDER2_EVAL_CACHE.update(standards)
    return standards


def _spider2_compare_pandas(pred_df: pd.DataFrame, gold_df: pd.DataFrame,
                             condition_cols=None, ignore_order: bool = False) -> int:
    tolerance = 1e-2

    def normalize(value):
        if pd.isna(value):
            return 0
        return value

    def vectors_match(v1, v2, tol=tolerance, ignore_order_=False):
        v1 = [normalize(x) for x in v1]
        v2 = [normalize(x) for x in v2]
        if ignore_order_:
            v1 = sorted(v1, key=lambda x: (x is None, str(x), isinstance(x, (int, float))))
            v2 = sorted(v2, key=lambda x: (x is None, str(x), isinstance(x, (int, float))))
        if len(v1) != len(v2):
            return False
        for a, b in zip(v1, v2):
            if pd.isna(a) and pd.isna(b):
                continue
            if isinstance(a, (int, float)) and isinstance(b, (int, float)):
                if not math.isclose(float(a), float(b), abs_tol=tol):
                    return False
            elif str(a).strip().strip('"') != str(b).strip().strip('"'):
                return False
        return True

    if condition_cols:
        if not isinstance(condition_cols, (list, tuple)):
            condition_cols = [condition_cols]
        try:
            int_cols = [int(c) for c in condition_cols]
            gold_cols = gold_df.iloc[:, int_cols]
        except (ValueError, IndexError):
            gold_cols = gold_df
    else:
        gold_cols = gold_df

    pred_cols = pred_df
    t_gold_list = gold_cols.transpose().values.tolist()
    t_pred_list = pred_cols.transpose().values.tolist()

    for gold_vector in t_gold_list:
        if not any(vectors_match(gold_vector, pred_vector, ignore_order_=ignore_order) for pred_vector in t_pred_list):
            return 0
    return 1


def _spider2_compare_with_gold_csvs(pred_rows: list[tuple], gold_csv_paths: list[str],
                                     condition_cols=None, ignore_order: bool = False) -> int:
    if not pred_rows or not gold_csv_paths:
        return 0

    try:
        pred_df = pd.DataFrame(pred_rows)
    except Exception:
        return 0

    has_multi_cond = isinstance(condition_cols, list) and condition_cols and isinstance(condition_cols[0], list)
    if has_multi_cond and len(gold_csv_paths) > 1:
        for i, csv_path in enumerate(gold_csv_paths):
            try:
                gold_df = pd.read_csv(csv_path)
            except Exception:
                continue
            if gold_df.empty:
                continue
            cond = condition_cols[i] if i < len(condition_cols) else None
            score = _spider2_compare_pandas(pred_df, gold_df, cond, ignore_order)
            if score == 1:
                return 1
    else:
        for csv_path in gold_csv_paths:
            try:
                gold_df = pd.read_csv(csv_path)
            except Exception:
                continue
            if gold_df.empty:
                continue
            score = _spider2_compare_pandas(pred_df, gold_df, condition_cols, ignore_order)
            if score == 1:
                return 1
    return 0


def ex_evaluator_node(state: AgentState) -> dict:
    if should_stop():
        raise StopExecution()

    predicted_sql = state.get("sql_query", "")
    gold_sql = state.get("gold_query", "")
    db_id = state.get("db_id", "")

    if not predicted_sql:
        logger.warning("  -> EX: missing predicted SQL, score=0")
        return {"ex_score": 0}

    db_path = get_db_sqlite_path(db_id)

    dataset_key = get_runtime_dataset()
    logger.info("Evaluating EX on %s ... (dataset=%s)", db_id, dataset_key)

    if dataset_key == DATASET_SPIDER2_LITE:
        instance_id = state.get("instance_id", "")
        db_type = get_spider2_db_type(instance_id) if instance_id else "sqlite"

        eval_standards = _load_spider2_eval_standards()
        standard = eval_standards.get(instance_id, {})
        condition_cols = standard.get("condition_cols")
        ignore_order = standard.get("ignore_order", False)

        gold_csv_paths = get_spider2_gold_results(instance_id)

        if db_type == "snowflake":
            from sage_sql.agents.sql_executor import _execute_snowflake_sql
            result = _execute_snowflake_sql(predicted_sql, db_id)
            if isinstance(result, str):
                logger.warning("  -> EX Spider2: Snowflake execution failed: %s", result[:100])
                return {"ex_score": 0}
            predicted_res, _ = result
            if gold_csv_paths:
                score = _spider2_compare_with_gold_csvs(
                    predicted_res, gold_csv_paths, condition_cols, ignore_order,
                )
                logger.info(
                    "  -> EX Spider2 score: %d (Snowflake+goldCSV, pred %d rows, %d CSVs)",
                    score, len(predicted_res), len(gold_csv_paths),
                )
                return {"ex_score": score}
            logger.info(
                "  -> EX Spider2: Snowflake database (%s), no gold CSV, ex_score=-1",
                instance_id,
            )
            return {"ex_score": -1}

        if db_type == "bigquery":
            logger.info(
                "  -> EX Spider2: %s database (%s), cannot execute locally, ex_score=-1",
                db_type, instance_id,
            )
            return {"ex_score": -1}

        if not db_path.exists():
            logger.warning("  -> EX Spider2: SQLite database not found: %s", db_path)
            return {"ex_score": 0}

        try:
            predicted_res, _ = _execute_sql(predicted_sql, db_path)
        except Exception as exc:
            logger.warning("  -> EX Spider2: predicted SQL execution failed: %s", exc)
            return {"ex_score": 0}

        if gold_csv_paths:
            score = _spider2_compare_with_gold_csvs(
                predicted_res, gold_csv_paths, condition_cols, ignore_order,
            )
            logger.info(
                "  -> EX Spider2 score: %d (SQLite+goldCSV, pred %d rows, %d CSVs)",
                score, len(predicted_res), len(gold_csv_paths),
            )
            return {"ex_score": score}

        if gold_sql:
            try:
                gold_res, _ = _execute_sql(gold_sql, db_path)
                score = _bird_exec_match(predicted_res, gold_res)
                logger.info(
                    "  -> EX Spider2 score: %d (SQLite+goldSQL, pred %d rows, gold %d rows)",
                    score, len(predicted_res), len(gold_res),
                )
                return {"ex_score": score}
            except Exception as exc:
                logger.warning("  -> EX Spider2: gold SQL execution failed: %s", exc)

        logger.warning("  -> EX Spider2: no gold CSV or gold SQL for %s", instance_id)
        return {"ex_score": 0}

    if not db_path.exists():
        logger.error("  -> EX: database not found: %s", db_path)
        return {"ex_score": 0}

    if dataset_key == DATASET_BIRD_DEV:
        try:
            predicted_res, _ = _execute_sql(predicted_sql, db_path)
        except Exception as exc:
            logger.warning("  -> EX: predicted SQL execution failed: %s", exc)
            return {"ex_score": 0}

        try:
            gold_res, _ = _execute_sql(gold_sql, db_path)
        except Exception as exc:
            logger.warning("  -> EX: gold SQL execution failed: %s", exc)
            return {"ex_score": 0}

        score = _bird_exec_match(predicted_res, gold_res)
        logger.info(
            "  -> EX score: %d (predicted %d rows, gold %d rows)",
            score,
            len(predicted_res),
            len(gold_res),
        )
        return {"ex_score": score}

    if dataset_key in (DATASET_SPIDER_DEV, DATASET_SPIDER_TEST):
        score = _spider_exec_match(predicted_sql, gold_sql, db_path, dataset_key, db_id)
        logger.info("  -> EX score: %d (Spider-style evaluator)", score)
        return {"ex_score": score}

    if dataset_key == DATASET_DBQA:
        try:
            predicted_res, _ = _execute_sql(predicted_sql, db_path)
        except Exception as exc:
            logger.warning("  -> EX: predicted SQL execution failed: %s", exc)
            return {"ex_score": 0}
        try:
            gold_res, _ = _execute_sql(gold_sql, db_path)
        except Exception as exc:
            logger.warning("  -> EX: gold SQL execution failed: %s", exc)
            return {"ex_score": 0}
        score = _bird_exec_match(predicted_res, gold_res)
        logger.info("  -> EX score: %d (DBQA, BIRD-style match)", score, len(predicted_res), len(gold_res))
        return {"ex_score": score}

    # Fallback to BIRD behavior for unknown dataset keys.
    try:
        predicted_res, _ = _execute_sql(predicted_sql, db_path)
        gold_res, _ = _execute_sql(gold_sql, db_path)
    except Exception as exc:
        logger.warning("  -> EX: fallback execution failed: %s", exc)
        return {"ex_score": 0}
    score = _bird_exec_match(predicted_res, gold_res)
    logger.info("  -> EX score: %d (fallback behavior)", score)
    return {"ex_score": score}
