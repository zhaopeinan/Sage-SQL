import json
import logging
import sqlite3
from collections import Counter
from pathlib import Path

from SlideSQL.agents.schema_loader import format_schema_for_generation
from SlideSQL.agents.state import AgentState, StopExecution
from SlideSQL.config.dataset_config import get_db_sqlite_path, get_spider2_db_type, DATASET_SPIDER2_LITE
from SlideSQL.config.settings import (
    invoke_llm_with_retry,
    AGENT_TEMPERATURES,
    count_tokens,
    get_prompt_rot_config,
)
from SlideSQL.llm_io import record_llm_io
from SlideSQL.agents.llm_io_log import log_llm_io
from SlideSQL.prompts.loader import get_prompt
from SlideSQL.stop_event import should_stop

logger = logging.getLogger(__name__)

SELF_CONSISTENCY_ENABLED = False
NUM_CANDIDATES = 3


def _extract_relevant_tables(relevant_schema) -> list[str] | None:
    if not isinstance(relevant_schema, dict):
        return None
    tables = relevant_schema.get("relevant_tables")
    if not tables or not isinstance(tables, list):
        return None
    return [t["table_name"] for t in tables if isinstance(t, dict) and "table_name" in t]


def _extract_relevant_columns(relevant_schema) -> dict[str, list[str]]:
    if not isinstance(relevant_schema, dict):
        return {}
    tables = relevant_schema.get("relevant_tables", [])
    result = {}
    for t in tables:
        if isinstance(t, dict):
            tname = t.get("table_name", "")
            cols = t.get("columns", [])
            if tname and cols:
                result[tname] = cols
    return result


def _format_relevant_schema(relevant_schema) -> str:
    if isinstance(relevant_schema, dict):
        return json.dumps(relevant_schema, ensure_ascii=False, indent=2)
    return str(relevant_schema)


def _clean_sql(sql: str) -> str:
    if sql.startswith("```"):
        first_newline = sql.index("\n") + 1
        last_backtick = sql.rfind("```")
        sql = sql[first_newline:last_backtick].strip()
    if sql.endswith(";"):
        sql = sql[:-1].strip()
    return sql


def _execute_sql_safe(sql: str, db_path: Path) -> frozenset | None:
    try:
        conn = sqlite3.connect(str(db_path))
        cursor = conn.cursor()
        cursor.execute(sql)
        rows = cursor.fetchall()
        conn.close()
        return frozenset(str(r) for r in rows)
    except Exception:
        return None


def _select_best_sql(candidates: list[dict], db_id: str) -> str:
    db_path = get_db_sqlite_path(db_id)
    if not db_path.exists():
        return candidates[0]["sql"] if candidates else ""

    result_groups: dict[frozenset, list[str]] = {}
    for cand in candidates:
        sql = cand["sql"]
        result = _execute_sql_safe(sql, db_path)
        if result is not None:
            if result not in result_groups:
                result_groups[result] = []
            result_groups[result].append(sql)

    if not result_groups:
        return candidates[0]["sql"] if candidates else ""

    best_result = max(result_groups.keys(), key=lambda r: len(result_groups[r]))
    best_sql = result_groups[best_result][0]

    if len(result_groups) > 1:
        group_sizes = sorted([(len(v), k) for k, v in result_groups.items()], reverse=True)
        logger.info("[self_consistency] %d groups: %s", len(result_groups),
                     [s for s, _ in group_sizes])

    return best_sql


def _build_sql_prompt(
    question: str,
    evidence: str,
    relevant_schema: str,
    schema_ddl: str,
    disambiguation_hints: str,
    execution_error: str,
    sql_query: str,
    dataset_key: str,
    db_type: str | None = None,
) -> str:
    effective_key = dataset_key
    if dataset_key == DATASET_SPIDER2_LITE and db_type == "snowflake":
        effective_key = "spider2_lite_snowflake"
    rs_text = _format_relevant_schema(relevant_schema) if isinstance(relevant_schema, dict) else relevant_schema
    if execution_error:
        return get_prompt("sql_revision", effective_key).format(
            question=question,
            evidence=evidence if evidence else "(No external evidence provided)",
            relevant_schema=rs_text,
            schema_ddl=schema_ddl,
            sql_query=sql_query,
            execution_error=execution_error,
        )
    return get_prompt("sql_generation", effective_key).format(
        question=question,
        evidence=evidence if evidence else "(No external evidence provided)",
        relevant_schema=rs_text,
        schema_ddl=schema_ddl,
        disambiguation_hints=disambiguation_hints if disambiguation_hints else "(No column disambiguation needed)",
    )


def _split_tables_into_windows(
    relevant_tables: list[str],
    raw_schema: dict,
    question: str,
    evidence: str,
    relevant_schema_str: str,
    disambiguation_hints: str,
    execution_error: str,
    sql_query: str,
    dataset_key: str,
    ablation: dict,
    max_tokens: int,
) -> list[tuple[str, str]]:
    windows: list[tuple[str, str, str]] = []
    current_tables: list[str] = []

    for table_name in relevant_tables:
        trial_tables = current_tables + [table_name]
        trial_ddl = format_schema_for_generation(raw_schema, trial_tables, ablation_config=ablation)
        trial_prompt = _build_sql_prompt(
            question, evidence, relevant_schema_str, trial_ddl,
            disambiguation_hints, execution_error, sql_query, dataset_key,
            db_type=db_type,
        )
        trial_tokens = count_tokens(trial_prompt)

        if trial_tokens > max_tokens and current_tables:
            windows.append((list(current_tables), trial_ddl))
            current_tables = [table_name]
        else:
            current_tables.append(table_name)

    if current_tables:
        final_ddl = format_schema_for_generation(raw_schema, current_tables, ablation_config=ablation)
        windows.append((list(current_tables), final_ddl))

    return windows


def sql_generator_node(state: AgentState) -> dict:
    if should_stop():
        raise StopExecution()

    question = state.get("question", "")
    evidence = state.get("evidence", "")
    relevant_schema = state.get("relevant_schema", "")
    execution_error = state.get("execution_error", "")
    sql_query = state.get("sql_query", "")
    raw_schema = state.get("raw_schema", "")
    disambiguation_hints = state.get("disambiguation_hints", "")
    db_id = state.get("db_id", "")
    dataset_key = state.get("dataset_key", "")
    instance_id = state.get("instance_id", "")
    db_type = None
    if dataset_key == DATASET_SPIDER2_LITE and instance_id:
        db_type = get_spider2_db_type(instance_id)

    relevant_tables = _extract_relevant_tables(relevant_schema)

    ablation = state.get("ablation_config", {})
    schema_ddl = ""
    if isinstance(raw_schema, dict):
        schema_ddl = format_schema_for_generation(raw_schema, relevant_tables, ablation_config=ablation)

    relevant_schema_str = _format_relevant_schema(relevant_schema)

    prompt = _build_sql_prompt(
        question, evidence, relevant_schema_str, schema_ddl,
        disambiguation_hints, execution_error, sql_query, dataset_key,
        db_type=db_type,
    )

    rot_config = get_prompt_rot_config()
    max_tokens = rot_config["sql_generation_max_tokens"]

    if execution_error:
        step_name = "sql_revision"
    else:
        step_name = "sql_generation"

    prompt_tokens = count_tokens(prompt)

    if prompt_tokens <= max_tokens:
        logger.info("[%s] Single call: db=%s, prompt_tokens=%d (threshold=%d)",
                     step_name, db_id, prompt_tokens, max_tokens)
        logger.info("[%s] LLM input: %d chars", step_name, len(prompt))
        log_llm_io(step_name, "input", prompt)

        sql = _clean_sql(invoke_llm_with_retry(prompt, temperature=AGENT_TEMPERATURES.get(step_name, 0)))

        logger.info("[%s] LLM output: %s", step_name, sql.replace("\n", " ")[:200])
        log_llm_io(step_name, "output", sql)

        records = state.get("llm_io_records", [])
        record_llm_io(records, step_name, prompt, sql)

        return {"sql_query": sql, "execution_error": "", "llm_io_records": records}

    logger.info("[%s] Sliding window: db=%s, prompt_tokens=%d > threshold=%d",
                 step_name, db_id, prompt_tokens, max_tokens)

    if not relevant_tables or not isinstance(raw_schema, dict):
        logger.warning("[%s] Prompt exceeds limit but cannot split (no relevant_tables or raw_schema), truncating DDL",
                        step_name)
        max_ddl_chars = int(len(schema_ddl) * max_tokens / prompt_tokens * 0.8)
        schema_ddl = schema_ddl[:max_ddl_chars] + "\n-- [SCHEMA TRUNCATED due to token limit]\n"
        prompt = _build_sql_prompt(
            question, evidence, relevant_schema_str, schema_ddl,
            disambiguation_hints, execution_error, sql_query, dataset_key,
            db_type=db_type,
        )
        logger.info("[%s] Truncated DDL, new prompt: %d chars", step_name, len(prompt))
        log_llm_io(step_name, "input", prompt)

        sql = _clean_sql(invoke_llm_with_retry(prompt, temperature=AGENT_TEMPERATURES.get(step_name, 0)))

        logger.info("[%s] LLM output: %s", step_name, sql.replace("\n", " ")[:200])
        log_llm_io(step_name, "output", sql)

        records = state.get("llm_io_records", [])
        record_llm_io(records, step_name, prompt, sql)

        return {"sql_query": sql, "execution_error": "", "llm_io_records": records}

    windows = _split_tables_into_windows(
        relevant_tables, raw_schema, question, evidence,
        relevant_schema_str, disambiguation_hints, execution_error, sql_query,
        dataset_key, ablation, max_tokens,
    )
    logger.info("[%s] Split into %d windows (%d tables total)",
                 step_name, len(windows), len(relevant_tables))

    records = state.get("llm_io_records", [])
    all_candidates = []
    prev_sql_summary = ""

    for win_idx, (win_tables, win_ddl) in enumerate(windows):
        win_relevant_schema = relevant_schema_str
        if prev_sql_summary:
            win_relevant_schema += f"\n\n## Previously Generated SQL (from earlier windows)\n{prev_sql_summary}\n"

        win_prompt = _build_sql_prompt(
            question, evidence, win_relevant_schema, win_ddl,
            disambiguation_hints, execution_error, sql_query, dataset_key,
            db_type=db_type,
        )

        win_step = f"{step_name}_w{win_idx+1}"
        logger.info("[%s] Window %d/%d: %d tables, %d tokens",
                     win_step, win_idx+1, len(windows), len(win_tables), count_tokens(win_prompt))
        log_llm_io(win_step, "input", win_prompt)

        sql = _clean_sql(invoke_llm_with_retry(prompt=win_prompt, temperature=AGENT_TEMPERATURES.get(step_name, 0)))
        logger.info("[%s] LLM output: %s", win_step, sql.replace("\n", " ")[:200])
        log_llm_io(win_step, "output", sql)
        record_llm_io(records, win_step, win_prompt, sql)

        all_candidates.append({"sql": sql, "window": win_idx})
        prev_sql_summary = sql[:500]

    db_path = get_db_sqlite_path(db_id)
    if db_path.exists() and len(all_candidates) > 1:
        best_sql = _select_best_sql(all_candidates, db_id)
        logger.info("[%s] Selected SQL from %d window candidates (executable): %s",
                     step_name, len(all_candidates), best_sql.replace("\n", " ")[:200])
    else:
        best_sql = all_candidates[-1]["sql"]
        logger.info("[%s] Using last window SQL (no DB or single candidate): %s",
                     step_name, best_sql.replace("\n", " ")[:200])

    return {"sql_query": best_sql, "execution_error": "", "llm_io_records": records}
