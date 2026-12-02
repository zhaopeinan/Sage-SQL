import json
import logging
import sqlite3
from pathlib import Path

from SlideSQL.agents.state import AgentState, StopExecution
from SlideSQL.config.dataset_config import get_db_sqlite_path
from SlideSQL.config.settings import invoke_llm_with_retry, AGENT_TEMPERATURES
from SlideSQL.llm_io import record_llm_io
from SlideSQL.agents.llm_io_log import log_llm_io
from SlideSQL.prompts.loader import get_prompt
from SlideSQL.stop_event import should_stop

logger = logging.getLogger(__name__)


def _execute_sql_safe(sql: str, db_path: Path) -> dict:
    try:
        conn = sqlite3.connect(str(db_path))
        cursor = conn.cursor()
        cursor.execute(sql)
        rows = cursor.fetchall()
        columns = [desc[0] for desc in cursor.description] if cursor.description else []
        conn.close()
        return {"columns": columns, "rows": rows, "row_count": len(rows), "error": None}
    except Exception as e:
        return {"columns": [], "rows": [], "row_count": 0, "error": str(e)}


def _format_llm_io(records: list[dict]) -> str:
    if not records:
        return "(No LLM I/O records available)"

    parts = []
    for i, rec in enumerate(records, 1):
        step = rec.get("step", "unknown")
        inp = rec.get("input", "")
        out = rec.get("output", "")
        ts = rec.get("timestamp", "")

        inp_preview = inp[:3000] + "..." if len(inp) > 3000 else inp
        out_preview = out[:2000] + "..." if len(out) > 2000 else out

        parts.append(f"### Step {i}: {step} (at {ts})")
        parts.append(f"**LLM Input:**\n{inp_preview}")
        parts.append(f"**LLM Output:**\n{out_preview}")
        parts.append("")

    return "\n".join(parts)


def _format_result(result: dict) -> str:
    if result["error"]:
        return f"Execution Error: {result['error']}"
    columns = result["columns"]
    rows = result["rows"]
    preview_rows = rows[:20]
    lines = [f"Columns: {columns}", f"Total rows: {result['row_count']}"]
    if preview_rows:
        lines.append(f"First {len(preview_rows)} rows:")
        for row in preview_rows:
            lines.append(f"  {list(row)}")
    return "\n".join(lines)


def reflection_node(state: AgentState) -> dict:
    if should_stop():
        raise StopExecution()

    ablation = state.get("ablation_config", {})
    if not ablation.get("reflection", True):
        logger.info("[reflection] Skipped (ablation: reflection=False)")
        return {"reflection": None}

    ex_score = state.get("ex_score", 0)
    if ex_score == 1:
        logger.info("  -> Reflection: EX=1, skipping")
        return {"reflection": None}

    question = state.get("question", "")
    evidence = state.get("evidence", "")
    db_id = state.get("db_id", "")
    dataset_key = state.get("dataset_key", "")
    pred_sql = state.get("sql_query", "")
    gold_sql = state.get("gold_query", "")
    llm_io_records = state.get("llm_io_records", [])

    db_path = get_db_sqlite_path(db_id)
    if not db_path.exists():
        logger.error("  -> Reflection: database not found: %s", db_path)
        return {"reflection": {"error": "database not found"}}

    logger.info("Reflecting on EX=0 result for db=%s ...", db_id)

    pred_result = _execute_sql_safe(pred_sql, db_path)
    gold_result = _execute_sql_safe(gold_sql, db_path)

    llm_io_text = _format_llm_io(llm_io_records)

    prompt = get_prompt("reflection", dataset_key).format(
        question=question,
        evidence=evidence if evidence else "(No external evidence provided)",
        db_id=db_id,
        pred_sql=pred_sql,
        gold_sql=gold_sql,
        pred_result=_format_result(pred_result),
        gold_result=_format_result(gold_result),
        llm_io_text=llm_io_text,
    )

    logger.info("[reflection] LLM input: %d chars", len(prompt))
    log_llm_io("reflection", "input", prompt)

    content = invoke_llm_with_retry(prompt, temperature=AGENT_TEMPERATURES["reflection"])

    if content.startswith("```"):
        first_newline = content.index("\n") + 1
        last_backtick = content.rfind("```")
        content = content[first_newline:last_backtick].strip()

    try:
        parsed = json.loads(content)
    except json.JSONDecodeError:
        logger.warning("  -> Reflection output is not valid JSON, storing as raw string")
        parsed = {"raw_analysis": content}

    if isinstance(parsed, dict):
        cat = parsed.get("error_category", "?")
        step = parsed.get("root_cause_step", "?")
        summary = f"category={cat}, root_cause={step}"
        logger.info("[reflection] LLM output: %s", summary)
        log_llm_io("reflection", "output", json.dumps(parsed, ensure_ascii=False, indent=2), summary)
    else:
        logger.info("[reflection] LLM output: %s", str(parsed)[:200])
        log_llm_io("reflection", "output", str(parsed))

    records = state.get("llm_io_records", [])
    record_llm_io(records, "reflection", prompt, content)

    return {"reflection": parsed, "llm_io_records": records}
