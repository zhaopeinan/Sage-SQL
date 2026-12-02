#!/usr/bin/env python3
"""Prompt Evolution Loop for sage_sql NL2SQL Pipeline.

Only evolves prompts (schema_retrieval, sql_generation, sql_revision).
Everything else (model, ablation, pipeline topology) stays fixed.

Usage:
    python -m sage_sql.evolution.run \
        --prompts-dir sage_sql/evolution/prompts_v0 \
        --dataset bird_dev \
        --limit 200 \
        --max-iterations 10 \
        --num-threads 6
"""

import argparse
import json
import logging
import os
import re
import shutil
import sys
import time
import concurrent.futures
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[2] / ".env", override=True)

from sage_sql.agents.schema_loader import load_raw_schema
from sage_sql.agents.state import StopExecution
from sage_sql.config.dataset_config import get_dataset_json_path, get_runtime_dataset, set_runtime_dataset
from sage_sql.config.settings import invoke_llm_with_retry, _get_current_model, count_tokens
from sage_sql.graph import build_graph
from sage_sql.prompts.loader import set_evolution_prompts_dir

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger(__name__)

EVO_LLM_BASE_URL = os.getenv("EVO_LLM_BASE_URL", "https://open.bigmodel.cn/api/paas/v4")
EVO_LLM_API_KEY = os.getenv("EVO_LLM_API_KEY", "")
EVO_LLM_MODEL = os.getenv("EVO_LLM_MODEL", "glm-4-plus")
EVO_LLM_TEMPERATURE = float(os.getenv("EVO_LLM_TEMPERATURE", "0"))
EVO_LLM_MAX_TOKENS = int(os.getenv("EVO_LLM_MAX_TOKENS", "128000"))


def _truncate_evolve_prompt(prompt: str, budget: int) -> str:
    marker = "## Failure Analysis Report"
    idx = prompt.find(marker)
    if idx == -1:
        while count_tokens(prompt) > budget:
            prompt = prompt[: int(len(prompt) * 0.8)]
        return prompt

    before = prompt[:idx]
    after_marker = prompt[idx:]
    after_idx = after_marker.find("\n## ")
    if after_idx != -1:
        after_section = after_marker[after_idx:]
    else:
        after_section = ""

    report_text = after_marker[len(marker): after_idx if after_idx != -1 else len(after_marker)]
    available = budget - count_tokens(before) - count_tokens(after_section) - 100
    if available <= 0:
        return before + after_section

    while count_tokens(report_text) > available and len(report_text) > 200:
        report_text = report_text[: int(len(report_text) * 0.7)]
    report_text = report_text.rstrip() + "\n\n[... truncated to fit context window]"

    return before + marker + report_text + "\n" + after_section


_DB_ENTITY_RE = re.compile(r'\[([^\]]+)\]')
_COMMON_WORDS = frozenset({
    "the", "and", "for", "not", "with", "from", "that", "this", "are", "was",
    "were", "been", "have", "has", "had", "will", "would", "could", "should",
    "may", "might", "must", "shall", "can", "need", "does", "did", "being",
    "having", "doing", "going", "using", "making", "taking", "getting",
    "county", "city", "state", "district", "name", "code", "type", "id",
    "number", "count", "date", "year", "month", "day", "time", "total",
    "average", "sum", "max", "min", "value", "amount", "rate", "percent",
    "list", "find", "show", "get", "use", "add", "set", "put", "run",
    "table", "column", "row", "field", "key", "index", "query", "join",
    "select", "where", "group", "order", "limit", "having", "update",
    "insert", "delete", "create", "drop", "alter", "into", "from",
    # Common BIRD English column names that are not DB-specific signal
    "title", "status", "points", "position", "wins", "rank", "level",
    "score", "salary", "grade", "price",
})
_PLACEHOLDER_RE = re.compile(r"\{[a-zA-Z_][a-zA-Z0-9_]*\}")
_JSON_KEY_LINE_RE = re.compile(r'^\s*"\w+"\s*:')


def _extract_db_ids_from_report(failure_report: str) -> set[str]:
    """Only harvest database ids from [db_id] markers in the failure report."""
    return {m.lower() for m in _DB_ENTITY_RE.findall(failure_report) if m.strip()}


def _schema_entities_for_dbs(db_ids: set[str]) -> set[str]:
    """Blacklist = real table/column/db names from loaded schemas only.

    Fix B: do NOT NLP-harvest free-text 'column X' / 'table Y' from the
    failure report — that was the noisy source that let common words into
    the crusher.
    """
    entities: set[str] = set()
    for db_id in db_ids:
        entities.add(db_id.lower())
        try:
            schema = load_raw_schema(db_id)
        except Exception as e:
            logger.warning("[evolve] schema load failed for %s: %s", db_id, e)
            continue
        tables = schema.get("tables") or {}
        for tname, tinfo in tables.items():
            if isinstance(tname, str) and len(tname.strip()) >= 3:
                entities.add(tname.lower().strip())
            cols = (tinfo or {}).get("columns") or {}
            for cname in cols:
                if isinstance(cname, str) and len(cname.strip()) >= 3:
                    entities.add(cname.lower().strip())
    return {e for e in entities if len(e) >= 3 and e not in _COMMON_WORDS}


def _is_structural_line(line: str) -> bool:
    """Lines the crusher must never delete (Fix B)."""
    s = line.strip()
    if not s:
        return True
    if s.startswith("#"):
        return True
    if s.startswith("```"):
        return True
    if set(s) <= {"-", "=", "*", "_"} and len(s) >= 3:
        return True
    # Pipeline template placeholders — deleting these breaks invoke formatting.
    if _PLACEHOLDER_RE.search(s):
        return True
    # JSON output-schema lines in prompts (e.g. '  "relevant_tables": [')
    if _JSON_KEY_LINE_RE.match(s):
        return True
    return False


def _line_hits_entity(line_lower: str, ent: str) -> bool:
    if " " in ent:
        return ent in line_lower
    return bool(re.search(r"\b" + re.escape(ent) + r"\b", line_lower))


def _extract_db_entities(failure_report: str) -> set[str]:
    """Backward-compatible name: now schema-grounded (Fix B)."""
    return _schema_entities_for_dbs(_extract_db_ids_from_report(failure_report))


def _strip_db_specific_rules(prompts: dict[str, str], failure_report: str) -> dict[str, str]:
    """Remove db-specific rule lines; never delete structural rows (Fix B)."""
    entities = _extract_db_entities(failure_report)
    if not entities:
        return prompts

    cleaned = {}
    for name, text in prompts.items():
        lines = text.split("\n")
        kept = []
        removed = 0
        protected = 0
        for line in lines:
            if _is_structural_line(line):
                # Even if a header/placeholder somehow mentions an entity, keep it.
                if any(_line_hits_entity(line.lower(), ent) for ent in entities):
                    protected += 1
                kept.append(line)
                continue
            line_lower = line.lower()
            hit = any(_line_hits_entity(line_lower, ent) for ent in entities)
            if hit:
                removed += 1
            else:
                kept.append(line)
        if removed > 0 or protected > 0:
            logger.warning(
                "[evolve] Stripped %d db-specific rule(s) from %s "
                "(protected %d structural line(s); entity_vocab=%d)",
                removed, name, protected, len(entities),
            )
        cleaned[name] = "\n".join(kept)
    return cleaned


# Evolution LLM call hygiene: never hang forever on a stuck API socket.
_EVO_LLM_REQUEST_TIMEOUT = float(os.getenv("EVO_LLM_REQUEST_TIMEOUT", "600"))
_EVO_LLM_MAX_ATTEMPTS = int(os.getenv("EVO_LLM_MAX_ATTEMPTS", "3"))
_EVO_PHASE_MAX_FAILURES = int(os.getenv("EVO_PHASE_MAX_FAILURES", "3"))
_EVO_PHASE_RETRY_SLEEP = float(os.getenv("EVO_PHASE_RETRY_SLEEP", "15"))


class EvolutionLLMError(RuntimeError):
    """Raised when the evolution LLM call fails after retries / timeout."""


def _is_glm53(model: str) -> bool:
    return (model or "").lower().startswith("glm-5.3")


def _glm53_extra_body() -> dict:
    """GLM-5.3: thinking is always on; disabled is rejected; default effort is max."""
    effort = (os.getenv("EVO_LLM_REASONING_EFFORT") or "max").strip().lower()
    if effort not in {"low", "high", "max"}:
        logger.warning("[evo-llm] invalid EVO_LLM_REASONING_EFFORT=%s, using max", effort)
        effort = "max"
    return {
        "thinking": {"type": "enabled"},
        "reasoning_effort": effort,
    }


def _extract_llm_text(response) -> str:
    """Prefer visible answer content; GLM-5.3 also returns reasoning_content."""
    content = (getattr(response, "content", None) or "").strip()
    if content:
        return content
    extra = getattr(response, "additional_kwargs", None) or {}
    rc = extra.get("reasoning_content") or ""
    if isinstance(rc, str) and rc.strip():
        logger.warning("[evo-llm] empty content, falling back to reasoning_content")
        return rc.strip()
    return ""


def invoke_evolution_llm(prompt: str, max_retries: int | None = None) -> str:
    """Call the evolution LLM with hard request + wall-clock timeouts.

    Retries automatically on timeout / transport errors. Raises EvolutionLLMError
    after all attempts fail (caller decides consecutive-failure policy).
    """
    from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
    from langchain_openai import ChatOpenAI
    from langchain_core.messages import HumanMessage

    if max_retries is None:
        max_retries = _EVO_LLM_MAX_ATTEMPTS

    base_url = os.getenv("EVO_LLM_BASE_URL", EVO_LLM_BASE_URL)
    api_key = os.getenv("EVO_LLM_API_KEY", EVO_LLM_API_KEY)
    model = os.getenv("EVO_LLM_MODEL", EVO_LLM_MODEL)
    temperature = float(os.getenv("EVO_LLM_TEMPERATURE", str(EVO_LLM_TEMPERATURE)))
    evo_max_tokens = int(os.getenv("EVO_LLM_MAX_TOKENS", str(EVO_LLM_MAX_TOKENS)))
    request_timeout = float(os.getenv("EVO_LLM_REQUEST_TIMEOUT", str(_EVO_LLM_REQUEST_TIMEOUT)))

    if not api_key:
        logger.warning("[evo-llm] EVO_LLM_API_KEY not set, falling back to default LLM")
        return invoke_llm_with_retry(prompt, temperature=0)

    prompt_token_count = count_tokens(prompt)
    input_budget = int(evo_max_tokens * 0.80)
    if prompt_token_count > input_budget:
        logger.warning(
            f"[evo-llm] Prompt too long ({prompt_token_count} tokens > {input_budget} budget). "
            f"Truncating failure report."
        )
        prompt = _truncate_evolve_prompt(prompt, input_budget)

    # GLM-5.3: thinking tokens count toward max_tokens (API *output* budget).
    # Context window is 1M; max *output* is 128K (131072). Do NOT set max_tokens=1M.
    _GLM53_MAX_OUTPUT = 131072
    if _is_glm53(model):
        max_output_tokens = min(_GLM53_MAX_OUTPUT, max(8192, int(evo_max_tokens * 0.20)))
        # Prefer explicit env override for output ceiling when present.
        out_env = os.getenv("EVO_LLM_MAX_OUTPUT_TOKENS")
        if out_env:
            try:
                max_output_tokens = min(_GLM53_MAX_OUTPUT, max(1, int(out_env)))
            except ValueError:
                pass
        extra_body = _glm53_extra_body()
        # Official default temperature is 1.0; 0 fights the thinking decoder.
        if abs(temperature - 0.0) < 1e-9:
            temperature = 1.0
    else:
        max_output_tokens = min(8192, int(evo_max_tokens * 0.20))
        extra_body = None
    # Wall budget slightly above HTTP timeout so httpx can raise first.
    wall_timeout = request_timeout + 30.0

    llm_kwargs = dict(
        model=model,
        base_url=base_url,
        api_key=api_key,
        temperature=temperature,
        max_tokens=max_output_tokens,
        timeout=request_timeout,
        max_retries=0,  # we own retry / consecutive-failure policy
    )
    if extra_body:
        llm_kwargs["extra_body"] = extra_body
    llm = ChatOpenAI(**llm_kwargs)
    messages = [HumanMessage(content=prompt)]
    last_err: Exception | None = None

    for attempt in range(1, max_retries + 1):
        t0 = time.time()
        effort = (extra_body or {}).get("reasoning_effort", "n/a")
        logger.info(
            "[evo-llm] invoke model=%s attempt=%d/%d timeout=%.0fs "
            "prompt_tokens≈%d max_out=%d effort=%s temp=%.2f",
            model, attempt, max_retries, request_timeout,
            prompt_token_count, max_output_tokens, effort, temperature,
        )
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                fut = pool.submit(lambda: _extract_llm_text(llm.invoke(messages)))
                try:
                    text = fut.result(timeout=wall_timeout)
                except FuturesTimeoutError as e:
                    raise TimeoutError(
                        f"evo-LLM wall timeout after {wall_timeout:.0f}s"
                    ) from e
            if not text:
                raise RuntimeError("evo-LLM returned empty content")
            logger.info("[evo-llm] ok in %.1fs (chars=%d)", time.time() - t0, len(text))
            return text
        except Exception as e:
            last_err = e
            delay = min(60.0, 2.0 * (2 ** (attempt - 1)))
            logger.warning(
                "[evo-llm] Attempt %d/%d failed after %.1fs: %s. Auto-recover in %.1fs...",
                attempt, max_retries, time.time() - t0, str(e)[:200], delay,
            )
            if attempt < max_retries:
                time.sleep(delay)

    raise EvolutionLLMError(
        f"[evo-llm] All {max_retries} attempts failed: {last_err}"
    )


EVOLVABLE_PROMPTS = ["schema_retrieval", "sql_generation", "sql_revision"]


def load_prompts(prompts_dir: Path) -> dict[str, str]:
    prompts = {}
    for name in EVOLVABLE_PROMPTS:
        path = prompts_dir / f"{name}.txt"
        if path.exists():
            prompts[name] = path.read_text(encoding="utf-8")
    return prompts


def save_prompts(prompts_dir: Path, prompts: dict[str, str]) -> None:
    prompts_dir.mkdir(parents=True, exist_ok=True)
    for name, content in prompts.items():
        (prompts_dir / f"{name}.txt").write_text(content, encoding="utf-8")


_EVAL_TIMEOUT_SECONDS = 180
_EVAL_PER_ITEM_TIMEOUT = 60
_CHECKPOINT_INTERVAL = 10

# Fix A — evaluation hygiene: treat mass empty predictions as invalid eval.
_EMPTY_RATE_THRESHOLD = 0.05
_TRAILING_EMPTY_RATE = 0.02  # tighter than empty-rate so trailing can fire independently
_MAX_EVAL_RETRIES = 3
_EVAL_RETRY_SLEEP_SECONDS = 30
_CANARY_N = 5


def _is_empty_pred(r: dict) -> bool:
    return not (r.get("pred_query") or "").strip()


def _empty_metrics(results: list[dict]) -> dict:
    """Count empty / silent-empty preds and trailing-empty run length."""
    n_total = len(results)
    n_empty = sum(1 for r in results if _is_empty_pred(r))
    n_silent_empty = sum(
        1 for r in results
        if _is_empty_pred(r) and r.get("status") == "success"
    )
    trailing_empty = 0
    for r in reversed(results):
        if _is_empty_pred(r):
            trailing_empty += 1
        else:
            break
    empty_rate = (n_empty / n_total) if n_total else 0.0
    return {
        "n_empty": n_empty,
        "n_silent_empty": n_silent_empty,
        "trailing_empty_run": trailing_empty,
        "empty_rate": empty_rate,
    }


def _eval_is_invalid(eval_results: dict) -> bool:
    """True if empty-pred contamination exceeds hygiene thresholds.

    Triggers on either:
      - empty_rate > 5%, or
      - trailing empty run > max(5, int(0.02·n))  (API outage signature;
        must be stricter than the rate gate or it is dead code)
    """
    n_total = eval_results.get("n_total", 0) or 0
    if n_total <= 0:
        return True
    empty_rate = float(eval_results.get("empty_rate") or 0.0)
    trailing = int(eval_results.get("trailing_empty_run") or 0)
    trailing_thresh = max(5, int(_TRAILING_EMPTY_RATE * n_total))
    return empty_rate > _EMPTY_RATE_THRESHOLD or trailing > trailing_thresh


def _purge_empty_from_checkpoint(checkpoint_path: Path) -> list:
    """Drop empty-pred rows from checkpoint so they are re-run.

    Returns the purged instance_ids. Rewrites checkpoint with de-duplicated
    non-empty results only (keeps last non-empty row per id if duplicates).
    """
    if not checkpoint_path or not checkpoint_path.exists():
        return []
    completed_ids, results = _load_checkpoint(checkpoint_path)
    empty_ids = [r.get("instance_id") for r in results if _is_empty_pred(r)]
    empty_id_set = {i for i in empty_ids if i is not None}

    kept: list[dict] = []
    seen: set = set()
    # Keep last non-empty result per instance_id
    for r in reversed(results):
        iid = r.get("instance_id")
        if iid is None or iid in empty_id_set or iid in seen:
            continue
        seen.add(iid)
        kept.append(r)
    kept.reverse()
    new_ids = {r["instance_id"] for r in kept}
    _save_checkpoint(checkpoint_path, new_ids, kept)
    logger.warning(
        "[eval] Purged %d empty-pred items from checkpoint for retry "
        "(kept %d/%d)",
        len(empty_id_set), len(kept), len(results),
    )
    return sorted(empty_id_set)


def _save_checkpoint(checkpoint_path: Path, completed_ids: set[int], results: list[dict]) -> None:
    # Instance ids are normally int (BIRD/Spider) or str (DBQA). Never mix.
    data = {
        "completed_instance_ids": sorted(
            completed_ids, key=lambda x: (str(type(x).__name__), str(x))
        ),
        "results": results,
    }
    checkpoint_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _load_checkpoint(checkpoint_path: Path) -> tuple[set[int], list[dict]]:
    if not checkpoint_path.exists():
        return set(), []
    try:
        data = json.loads(checkpoint_path.read_text(encoding="utf-8"))
        return set(data.get("completed_instance_ids", [])), data.get("results", [])
    except Exception:
        return set(), []


def run_evaluation(
    dataset_key: str = "bird_dev",
    limit: int | None = None,
    offset: int = 0,
    num_threads: int = 6,
    ablation_config: dict | None = None,
    checkpoint_path: Path | None = None,
    timeout_seconds: int = _EVAL_TIMEOUT_SECONDS,
    progress_callback=None,
    only_instance_ids: list[int] | None = None,
) -> dict:
    """Run the full pipeline and return per-item results.

    Supports checkpoint/resume: if checkpoint_path is given, completed
    instance_ids are loaded and skipped on restart.
    Supports per-item timeout to avoid hanging.
    """
    dataset_path = get_dataset_json_path(dataset_key)
    with open(dataset_path, encoding="utf-8") as f:
        items = json.load(f)

    if offset:
        items = items[offset:]
    if limit:
        items = items[:limit]
    # Spider (and similar) JSON has no instance_id. Stamp a stable slice-local id
    # so resume / timeout / checkpoint never fall back to "?" or re-enumerate remaining.
    stamped: list[dict] = []
    for i, item in enumerate(items):
        if item.get("instance_id") is None or item.get("instance_id") == "":
            item = dict(item)
            item["instance_id"] = i
        stamped.append(item)
    items = stamped
    if only_instance_ids is not None:
        id_set = set(only_instance_ids)
        items = [item for item in items if item["instance_id"] in id_set]

    completed_ids: set = set()
    results: list[dict] = []

    if checkpoint_path:
        completed_ids, results = _load_checkpoint(checkpoint_path)
        # Drop corrupt timeout markers from older builds ("?" mixed with ints).
        bad = {iid for iid in completed_ids if iid == "?"}
        if bad:
            completed_ids -= bad
            results = [r for r in results if r.get("instance_id") not in bad]
            logger.warning("[eval] Dropped corrupt instance_ids from checkpoint: %s", bad)
        if completed_ids:
            logger.info(f"[eval] Resuming from checkpoint: {len(completed_ids)} already done")

    remaining = [item for item in items if item["instance_id"] not in completed_ids]
    total = len(items)
    already = len(completed_ids)
    n_remaining = len(remaining)
    ablation = ablation_config or {}

    logger.info(f"[eval] Running {n_remaining} remaining items ({already}/{total} already done) with {num_threads} threads, timeout={timeout_seconds}s")

    def process_one(item):
        instance_id = item["instance_id"]
        db_id = item["db_id"]
        raw_schema = load_raw_schema(db_id)

        state = {
            "question": item["question"],
            "evidence": item.get("evidence", ""),
            "db_id": db_id,
            "dataset_key": dataset_key,
            "instance_id": instance_id,
            "gold_query": item.get("query", item.get("SQL", "")),
            "raw_schema": raw_schema,
            "relevant_schema": "",
            "disambiguation_hints": "",
            "sql_analysis": "",
            "sql_query": "",
            "sql_candidates": [],
            "execution_error": "",
            "revision_count": 0,
            "ex_score": 0,
            "errors": [],
            "llm_io_records": [],
            "reflection": None,
            "ablation_config": ablation,
        }

        graph = build_graph()
        t0 = time.time()
        try:
            result_state = graph.invoke(state, {"recursion_limit": 50})
            elapsed = time.time() - t0
            return {
                "instance_id": instance_id,
                "db_id": db_id,
                "question": item["question"],
                "evidence": item.get("evidence", ""),
                "gold_query": item.get("query", item.get("SQL", "")),
                "difficulty": item.get("difficulty", ""),
                "pred_query": result_state.get("sql_query", ""),
                "ex_score": result_state.get("ex_score", 0),
                "revision_count": result_state.get("revision_count", 0),
                "llm_io_records": result_state.get("llm_io_records", []),
                "elapsed_seconds": round(elapsed, 2),
                "status": "success",
            }
        except StopExecution:
            return None
        except Exception as e:
            elapsed = time.time() - t0
            return {
                "instance_id": instance_id,
                "db_id": db_id,
                "question": item["question"],
                "evidence": item.get("evidence", ""),
                "gold_query": item.get("query", item.get("SQL", "")),
                "difficulty": item.get("difficulty", ""),
                "pred_query": "",
                "ex_score": 0,
                "revision_count": 0,
                "llm_io_records": [],
                "elapsed_seconds": round(elapsed, 2),
                "status": "error",
                "error": str(e)[:500],
            }

    new_done = 0
    pool = ThreadPoolExecutor(max_workers=num_threads)
    try:
        # Keep only num_threads futures in flight. Submitting all remaining at once
        # made a single 60s wait-timeout mark EVERY queued item as timed out (P0 bug:
        # 826 empties in minutes with status=timeout / elapsed=0).
        remaining_iter = iter(remaining)
        pending: dict = {}  # future -> (item, start_time)

        def _submit_one() -> bool:
            try:
                item = next(remaining_iter)
            except StopIteration:
                return False
            fut = pool.submit(process_one, item)
            pending[fut] = (item, time.time())
            return True

        while len(pending) < num_threads and _submit_one():
            pass

        while pending:
            done_set, _ = concurrent.futures.wait(
                pending.keys(),
                timeout=30,
                return_when=concurrent.futures.FIRST_COMPLETED,
            )
            if not done_set:
                now = time.time()
                timed_out = [
                    f for f, (_item, t0) in pending.items()
                    if now - t0 >= timeout_seconds
                ]
                if not timed_out:
                    continue
                for future in timed_out:
                    item, t0 = pending.pop(future)
                    future.cancel()
                    instance_id = item["instance_id"]
                    logger.warning(
                        "[eval] Item %s timed out after %.0fs",
                        instance_id, now - t0,
                    )
                    results.append({
                        "instance_id": instance_id,
                        "db_id": item.get("db_id", "?"),
                        "question": item.get("question", "")[:80],
                        "evidence": item.get("evidence", ""),
                        "gold_query": item.get("query", item.get("SQL", "")),
                        "difficulty": item.get("difficulty", ""),
                        "pred_query": "",
                        "ex_score": 0,
                        "revision_count": 0,
                        "llm_io_records": [],
                        "elapsed_seconds": round(now - t0, 2),
                        "status": "timeout",
                        "error": f"Per-item timeout after {timeout_seconds}s",
                    })
                    completed_ids.add(instance_id)
                    new_done += 1
                    if progress_callback:
                        try:
                            progress_callback(already + new_done, total)
                        except Exception:
                            pass
                    _submit_one()
                if checkpoint_path:
                    _save_checkpoint(checkpoint_path, completed_ids, results)
                continue

            for future in done_set:
                item, _t0 = pending.pop(future)
                try:
                    result = future.result(timeout=5)
                except Exception as e:
                    instance_id = item["instance_id"]
                    logger.warning(f"[eval] Item {instance_id} failed: {e}")
                    result = {
                        "instance_id": instance_id,
                        "db_id": item.get("db_id", "?"),
                        "question": item.get("question", "")[:80],
                        "evidence": item.get("evidence", ""),
                        "gold_query": item.get("query", item.get("SQL", "")),
                        "difficulty": item.get("difficulty", ""),
                        "pred_query": "",
                        "ex_score": 0,
                        "revision_count": 0,
                        "llm_io_records": [],
                        "elapsed_seconds": 0,
                        "status": "timeout",
                        "error": str(e)[:200],
                    }

                if result is not None:
                    results.append(result)
                    completed_ids.add(result["instance_id"])
                    new_done += 1

                total_done = already + new_done
                if progress_callback:
                    try:
                        progress_callback(total_done, total)
                    except Exception:
                        pass
                if new_done % _CHECKPOINT_INTERVAL == 0 and checkpoint_path:
                    _save_checkpoint(checkpoint_path, completed_ids, results)
                    n_pass = sum(1 for r in results if r.get("ex_score", 0) == 1)
                    logger.info(
                        f"[eval] Checkpoint saved: {total_done}/{total} done, "
                        f"EX so far: {n_pass}/{len(results)}"
                    )
                _submit_one()
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    if checkpoint_path:
        _save_checkpoint(checkpoint_path, completed_ids, results)

    n_pass = sum(1 for r in results if r.get("ex_score", 0) == 1)
    n_error = sum(1 for r in results if r.get("status") in ("error", "timeout"))
    n_total = len(results)
    empty = _empty_metrics(results)

    return {
        "results": results,
        "ex_accuracy": n_pass / n_total if n_total > 0 else 0,
        "n_pass": n_pass,
        "n_total": n_total,
        "n_error": n_error,
        "n_empty": empty["n_empty"],
        "n_silent_empty": empty["n_silent_empty"],
        "trailing_empty_run": empty["trailing_empty_run"],
        "empty_rate": empty["empty_rate"],
        "eval_invalid": False,
    }


def _classify_failure(pred: str, gold: str) -> list[str]:
    """Classify the type(s) of failure by comparing predicted and gold SQL."""
    tags = []
    pred_lower = pred.lower().strip()
    gold_lower = gold.lower().strip()

    pred_tables = set(re.findall(r'\bfrom\s+(\w+)', pred_lower))
    pred_tables |= set(re.findall(r'\bjoin\s+(\w+)', pred_lower))
    gold_tables = set(re.findall(r'\bfrom\s+(\w+)', pred_lower.replace(gold_lower, '')))
    gold_tables_real = set(re.findall(r'\bfrom\s+(\w+)', gold_lower))
    gold_tables_real |= set(re.findall(r'\bjoin\s+(\w+)', gold_lower))

    if pred_tables != gold_tables_real:
        if pred_tables - gold_tables_real:
            tags.append("extra_table")
        if gold_tables_real - pred_tables:
            tags.append("missing_table")

    pred_cols = set(re.findall(r'(?:select|where|order by|group by|having)\s+([\w.`]+)', pred_lower))
    gold_cols = set(re.findall(r'(?:select|where|order by|group by|having)\s+([\w.`]+)', gold_lower))

    if 'limit' in gold_lower and 'limit' not in pred_lower:
        tags.append("missing_limit")
    if 'limit' not in gold_lower and 'limit' in pred_lower:
        tags.append("extra_limit")

    if 'group by' in gold_lower and 'group by' not in pred_lower:
        tags.append("missing_group_by")
    if 'group by' not in gold_lower and 'group by' in pred_lower:
        tags.append("extra_group_by")

    if 'distinct' in gold_lower and 'distinct' not in pred_lower:
        tags.append("missing_distinct")

    if 'order by' in gold_lower and 'order by' not in pred_lower:
        tags.append("missing_order_by")

    if 'cast' in gold_lower and 'cast' not in pred_lower:
        tags.append("missing_cast")

    if ('strftime' in gold_lower or 'date' in gold_lower) and 'strftime' not in pred_lower and 'date' not in pred_lower:
        tags.append("date_handling")

    if not tags:
        tags.append("other")

    return tags


def _format_success_case(r: dict, idx: int, compact: bool = False) -> str:
    q = r.get("question", "")
    db = r.get("db_id", "?")
    evidence = r.get("evidence", "")
    pred = r.get("pred_query", "")
    gold = r.get("gold_query", "")
    rev = r.get("revision_count", 0)
    if compact:
        lines = [
            f"### Success {idx} [{db}]",
            f"**Question**: {q[:200]}",
            f"**Pred SQL**: `{(pred or '')[:220]}`",
            "",
        ]
        return "\n".join(lines)
    lines = [f"### Success {idx} [{db}]", f"**Question**: {q}"]
    if evidence:
        lines.append(f"**Evidence**: {evidence}")
    lines += [
        f"**Predicted SQL** (CORRECT):\n```sql\n{pred}\n```",
        f"**Gold SQL**:\n```sql\n{gold}\n```",
        f"**Revisions attempted**: {rev}",
        "",
    ]
    return "\n".join(lines)


def _format_failure_case(r: dict, idx: int, compact: bool = True) -> str:
    """Compact by default: omit bulky llm_io_records that explode evo prompts."""
    q = r.get("question", "")
    db = r.get("db_id", "?")
    evidence = r.get("evidence", "")
    pred = r.get("pred_query", "")
    gold = r.get("gold_query", "")
    rev = r.get("revision_count", 0)
    basic_tags = _classify_failure(pred, gold)
    if compact:
        lines = [
            f"### Case {idx} [{db}]",
            f"**Question**: {(q or '')[:240]}",
        ]
        if evidence:
            lines.append(f"**Evidence**: {(evidence or '')[:180]}")
        lines += [
            f"**Tags**: {', '.join(basic_tags)}",
            f"**Pred**:\n```sql\n{(pred or '')[:500]}\n```",
            f"**Gold**:\n```sql\n{(gold or '')[:500]}\n```",
            f"**Revisions**: {rev}",
            "",
        ]
        return "\n".join(lines)

    lines = [f"### Case {idx} [{db}]", f"**Question**: {q}"]
    if evidence:
        lines.append(f"**Evidence**: {evidence}")
    lines += [
        f"**Basic error tags**: {', '.join(basic_tags)}",
        f"**Predicted SQL**:\n```sql\n{pred}\n```",
        f"**Gold SQL**:\n```sql\n{gold}\n```",
        f"**Revisions attempted**: {rev}",
    ]
    for rec in r.get("llm_io_records", []):
        if isinstance(rec, dict):
            step = rec.get("step", "")
            output = str(rec.get("output", ""))
            if output:
                lines.append(f"**[{step} output]**:\n```\n{output[:800]}\n```")
    lines.append("")
    return "\n".join(lines)


def _batch_analyze_with_llm(
    batch_text: str,
    batch_idx: int,
    total_batches: int,
    running_summary: str = "",
) -> str:
    """Analyze one small batch, folding into a compressed running summary."""
    system_msg = f"""You are an expert NL2SQL error analyst.

You receive:
1) a COMPRESSED running summary of prior batches (may be empty), and
2) a NEW small batch of failed cases.

Update the running summary. Do NOT dump every case verbatim into the output.
Keep the summary short and actionable.

Output EXACTLY this structure:

## RUNNING SUMMARY (compressed)
- **Top error categories** (name: count so far): ...
- **Primary bottleneck stage**: schema_retrieval | sql_generation | sql_revision
- **Recurring patterns** (max 5 bullets): ...
- **Actionable prompt fixes** (max 5 precise universal rules, no DB-specific names): ...
- **Do-not-break notes** (optional): ...

## BATCH {batch_idx + 1}/{total_batches} DELTA
- New categories / count deltas from this batch only (short)
- Any new fix ideas not already in the running summary (short)

Hard limits: keep the whole reply under ~1200 words. Prefer merging duplicates over appending."""
    prior = running_summary.strip() or "(empty — this is the first batch)"
    combined = (
        f"{system_msg}\n\n"
        f"## Prior Running Summary\n{prior}\n\n"
        f"{batch_text}"
    )
    return invoke_evolution_llm(combined)


def _estimate_tokens(text: str) -> int:
    return len(text) // 3


def _analyze_batch_budget() -> tuple[int, int]:
    """Return (cases_per_batch, token_budget_per_batch) for sliding-window analyze.

    IMPORTANT: do NOT derive from the 1M context window — that collapses into one
    giant request. Use small fixed budgets suitable for GLM-5.3 thinking latency.
    """
    cases = int(os.getenv("EVO_ANALYZE_CASES_PER_BATCH", "5"))
    token_budget = int(os.getenv("EVO_ANALYZE_BATCH_TOKEN_BUDGET", "7000"))
    return max(1, cases), max(1500, token_budget)


def _sample_success_cases(results: list[dict], max_cases: int = 8) -> list[dict]:
    """Sample diverse correct cases so evolution preserves what already works."""
    passed = [
        r for r in results
        if r.get("ex_score", 0) == 1 and (r.get("pred_query") or "").strip()
    ]
    if not passed:
        return []
    if len(passed) <= max_cases:
        return passed
    by_db: dict[str, list[dict]] = {}
    for r in passed:
        by_db.setdefault(r.get("db_id", "unknown"), []).append(r)
    sampled: list[dict] = []
    dbs = list(by_db.keys())
    idx = 0
    while len(sampled) < max_cases and dbs:
        db = dbs[idx % len(dbs)]
        bucket = by_db[db]
        if bucket:
            sampled.append(bucket.pop(0))
        if not bucket:
            dbs = [d for d in dbs if by_db[d]]
            if not dbs:
                break
            idx = 0
            continue
        idx += 1
    return sampled


def analyze_failures(eval_results: dict, max_tokens_per_batch: int | None = None) -> str:
    """Sliding-window failure analysis with compressed running summary.

    Instead of one giant prompt (or dumping every per-batch full analysis into
    evolve), we:
      1) split failures into small batches (case count + token budget)
      2) fold each batch into a compressed running summary
      3) return a compact report suitable for prompt evolution
    """
    cases_per_batch, default_token_budget = _analyze_batch_budget()
    if max_tokens_per_batch is None:
        max_tokens_per_batch = default_token_budget

    results = eval_results["results"]
    failed = [
        r for r in results
        if r.get("ex_score", 0) != 1
        and r.get("status") != "error"
        and (r.get("pred_query") or "").strip()
    ]
    errors = [r for r in results if r.get("status") == "error"]
    n_empty = sum(1 for r in results if not (r.get("pred_query") or "").strip())
    success_sample = _sample_success_cases(results, max_cases=8)

    if not failed and not errors:
        lines = []
        if n_empty:
            lines.append(
                f"No analyzable failures ({n_empty} empty predictions excluded). "
                "All non-empty cases passed."
            )
        else:
            lines.append("All cases passed! No failures to analyze.")
        if success_sample:
            lines.append("\n## Positive Examples (preserve these patterns)")
            for i, r in enumerate(success_sample[:6], 1):
                lines.append(_format_success_case(r, i, compact=True))
        return "\n".join(lines)

    lines = []
    lines.append("## Deep Failure Analysis (sliding-window compressed)")
    lines.append(
        f"Total: {eval_results['n_total']}, Pass: {eval_results['n_pass']}, "
        f"Fail: {len(failed)}, Error: {len(errors)}, Empty(excluded): {n_empty}"
    )
    lines.append(f"EX Accuracy: {eval_results['ex_accuracy']:.1%}\n")

    if success_sample:
        lines.append("## Positive Examples (compact — do NOT break)")
        lines.append(
            f"Sampled {len(success_sample)}/{eval_results['n_pass']} correct cases."
        )
        for i, r in enumerate(success_sample, 1):
            lines.append(_format_success_case(r, i, compact=True))
        lines.append("")

    db_fail_counts: dict[str, int] = {}
    db_total_counts: dict[str, int] = {}
    for r in results:
        db = r.get("db_id", "unknown")
        db_total_counts[db] = db_total_counts.get(db, 0) + 1
        if r.get("ex_score", 0) != 1 and (r.get("pred_query") or "").strip():
            db_fail_counts[db] = db_fail_counts.get(db, 0) + 1

    worst_dbs = sorted(db_fail_counts.items(), key=lambda x: -x[1])[:8]
    lines.append("### Worst Databases (fail count / total)")
    for db, fc in worst_dbs:
        tc = db_total_counts.get(db, 0)
        lines.append(f"- {db}: {fc}/{tc} failed")
    lines.append("")

    tag_counts: dict[str, int] = {}
    for r in failed:
        for tag in _classify_failure(r.get("pred_query", ""), r.get("gold_query", "")):
            tag_counts[tag] = tag_counts.get(tag, 0) + 1

    lines.append("### Basic Error Type Distribution")
    for tag, count in sorted(tag_counts.items(), key=lambda x: -x[1]):
        lines.append(f"- **{tag}**: {count} cases ({count/len(failed):.0%} of failures)")
    lines.append("")

    # Build small batches: hard case-count cap AND token budget.
    batches: list[list[dict]] = []
    current_batch: list[dict] = []
    current_tokens = 0
    for r in failed:
        case_text = _format_failure_case(r, 0, compact=True)
        case_tokens = _estimate_tokens(case_text)
        overflow_cases = len(current_batch) >= cases_per_batch
        overflow_tokens = current_batch and (current_tokens + case_tokens > max_tokens_per_batch)
        if overflow_cases or overflow_tokens:
            batches.append(current_batch)
            current_batch = [r]
            current_tokens = case_tokens
        else:
            current_batch.append(r)
            current_tokens += case_tokens
    if current_batch:
        batches.append(current_batch)

    logger.info(
        "[deep-analyze] Sliding-window: %d failures → %d batch(es) "
        "(≤%d cases / ~%d tokens each)",
        len(failed), len(batches), cases_per_batch, max_tokens_per_batch,
    )

    running_summary = ""
    for i, batch in enumerate(batches):
        batch_text = "\n".join(
            _format_failure_case(r, j + 1, compact=True) for j, r in enumerate(batch)
        )
        header = (
            f"## New Failure Cases Batch {i + 1}/{len(batches)} "
            f"({len(batch)} cases)\n\n"
        )
        logger.info(
            "[deep-analyze] batch %d/%d cases=%d prior_summary_chars=%d",
            i + 1, len(batches), len(batch), len(running_summary),
        )
        updated = _batch_analyze_with_llm(
            header + batch_text, i, len(batches), running_summary=running_summary,
        )
        # Prefer the RUNNING SUMMARY section if present; else keep whole reply.
        marker = "## RUNNING SUMMARY"
        if marker in updated:
            running_summary = updated[updated.index(marker):].strip()
        else:
            running_summary = updated.strip()
        # Soft cap so the next window stays lean.
        if len(running_summary) > 6000:
            running_summary = running_summary[:6000] + "\n...(truncated)"

    lines.append("### Compressed Cross-Batch Analysis (sliding window)")
    lines.append(running_summary or "(no summary produced)")
    lines.append("")

    if errors:
        lines.append("### Runtime Error Cases")
        for r in errors[:8]:
            q = (r.get("question", "") or "")[:80]
            db = r.get("db_id", "?")
            err = (r.get("error", "") or "")[:160]
            lines.append(f"- [{db}] {q}: {err}")

    return "\n".join(lines)



def _build_prompt_history_text(
    prompt_history: list[dict] | None,
    max_entries: int = 12,
) -> str:
    """Compact changelog of past iterations for the evolution LLM."""
    if not prompt_history:
        return "(No prior evolution history — this is an early iteration)"
    entries = prompt_history[-max_entries:]
    lines = [
        "Chronological prompt evolution trail (oldest → newest). "
        "Learn from past wins and avoid repeating failed edits."
    ]
    for e in entries:
        ex = e.get("ex_accuracy")
        ex_s = f"{ex:.1%}" if isinstance(ex, (int, float)) else "n/a"
        n = e.get("n_total")
        samples = f" on {n} samples" if n else ""
        lines.append(
            f"- Iter {e.get('iteration', '?')}: EX={ex_s}{samples}; "
            f"changes: {e.get('changes_summary') or '(none)'}"
        )
        note = e.get("note")
        if note:
            lines.append(f"  note: {note}")
    return "\n".join(lines)


def evolve_prompts(
    current_prompts: dict[str, str],
    failure_report: str,
    prev_accuracy: float | None,
    current_accuracy: float,
    iteration: int,
    prev_prompts: dict[str, str] | None = None,
    prev_changes_summary: str | None = None,
    prompt_history: list[dict] | None = None,
    ex_tolerance: float = 0.015,
) -> tuple[dict[str, str], str]:
    """Use LLM to evolve prompts based on failure + success analysis.

    Returns (new_prompts, changes_summary).
    """
    prompt_sections = []
    for name in EVOLVABLE_PROMPTS:
        content = current_prompts.get(name, "(not set)")
        prompt_sections.append(f"### Prompt: {name}\n```\n{content}\n```")

    current_prompts_text = "\n\n".join(prompt_sections)

    accuracy_info = f"Current EX Accuracy: {current_accuracy:.1%}"
    if prev_accuracy is not None:
        delta = current_accuracy - prev_accuracy
        accuracy_info += f" (change from last iteration: {delta:+.1%})"
        accuracy_info += f"\nNoise tolerance band: ±{ex_tolerance:.1%} (LLM eval noise is expected)"

    diff_sections = []
    if prev_prompts is not None:
        for name in EVOLVABLE_PROMPTS:
            prev_text = prev_prompts.get(name, "(not set)")
            curr_text = current_prompts.get(name, "(not set)")
            if prev_text != curr_text:
                diff_sections.append(f"#### {name} — CHANGED")
                diff_sections.append(f"**Previous version:**\n```\n{prev_text}\n```")
                diff_sections.append(f"**Current version:**\n```\n{curr_text}\n```")
        if not diff_sections:
            diff_sections.append("(No changes were made in the previous iteration)")
        diff_text = "\n\n".join(diff_sections)
    else:
        diff_text = "(This is iteration 1 — no previous version available)"

    prev_summary_text = prev_changes_summary or "(No previous iteration)"
    history_text = _build_prompt_history_text(prompt_history)

    is_regression = (
        prev_accuracy is not None
        and current_accuracy < prev_accuracy - ex_tolerance
    )
    is_within_noise = (
        prev_accuracy is not None
        and abs(current_accuracy - prev_accuracy) <= ex_tolerance
    )

    if is_regression:
        strategy_note = """
⚠️ REGRESSION DETECTED: EX accuracy dropped beyond the noise tolerance band.
STRATEGY: REVERT the previous iteration's edits (see diff), then make at most ONE tiny surgical fix.
Do NOT rewrite prompts from scratch. Prefer no change over a risky rewrite.
Also re-read Positive Examples — never sacrifice patterns that already succeed."""
    elif is_within_noise:
        strategy_note = """
EX moved only within the noise tolerance band (expected LLM fluctuation). Treat as roughly flat.
STRATEGY: At most 1–2 surgical edits targeting the TOP failure mode. No large rewrites.
Preserve Positive Examples. Prefer sharpen one existing rule over adding new ones."""
    else:
        strategy_note = """
EX accuracy improved beyond noise (or first measurable gain). Continue with SMALL targeted edits.
STRATEGY: Keep what worked. Fix only the remaining TOP failure modes. Prefer edit-in-place."""

    system_msg = f"""You are a prompt evolution engine for an NL2SQL (Natural Language to SQL) pipeline.

Your task: Given the current prompts, a COMPRESSED evaluation analysis (failures AND successes), and the history of past prompt changes, improve the prompts to increase Execution Accuracy (EX).

CRITICAL RULES:
1. ONLY modify the prompt text. Do NOT change the {{variable}} placeholders — they are required for the pipeline to work.
2. Keep all {{variable}} placeholders exactly as they are: {{question}}, {{evidence}}, {{schema_text}}, {{rule_hints}}, {{relevant_schema}}, {{schema_ddl}}, {{disambiguation_hints}}, {{sql_query}}, {{execution_error}}, etc.
3. Each improvement must target a specific failure type from the Error Type Distribution / compressed analysis.
4. ⛔ ABSOLUTELY NO task-specific or database-specific content. This means:
   - NO concrete table names, column names, or database names
   - NO concrete value examples from any dataset
   - NO rules that only make sense for one specific schema
   - Rules must be universally applicable. Use ABSTRACT placeholders like "column X", "table Y", "value Z".
5. CONSERVATIVE EDIT BUDGET (anti-jumpiness) — HARD LIMITS for this iteration:
   - Add at most 2 new rules across ALL prompts combined.
   - Delete/rewrite at most 2 existing rules across ALL prompts combined.
   - Prefer EDITING an existing rule in place over adding a new one.
   - Prefer NO CHANGE over speculative changes when evidence is weak.
   - Do NOT reorder large sections, do NOT rewrite the whole prompt, do NOT restyle markdown.
   - If the compressed analysis lists many fixes, pick only the TOP 1–2 by impact.
6. Every rule must be PRECISE and UNAMBIGUOUS / actionable.
7. LEARN FROM HISTORY: If a past change already failed (EX dropped), do not reintroduce it.
8. PRESERVE SUCCESSES: Positive Examples must not be contradicted by new rules.
9. RULE PRUNING is allowed only within the delete budget above, and only for rules that are:
   - Redundant / vague / contradictory / DB-specific
   NEVER delete structural scaffold: markdown headings (## / ###), horizontal rules, fenced code markers, or any {{variable}} placeholder lines.
{strategy_note}

OUTPUT FORMAT — output exactly this JSON structure:
```json
{{
  "schema_retrieval": "the full updated prompt text",
  "sql_generation": "the full updated prompt text",
  "sql_revision": "the full updated prompt text",
  "changes_summary": "list each add/edit/delete (≤4 total), and why; if no change, say so"
}}
```"""

    user_msg = f"""## Iteration {iteration}

{accuracy_info}

## Evolution History (past prompts / edits)
{history_text}

## Previous Iteration Summary
{prev_summary_text}

## Previous Iteration Diff (what changed last time)
{diff_text}

## Evaluation Analysis (compressed sliding-window report)
{failure_report}

## Current Prompts
{current_prompts_text}

---

Make CONSERVATIVE edits only (≤2 adds and ≤2 deletes/rewrites total). Prefer surgical fixes for the top failure modes. Output the complete updated prompts as JSON."""

    combined_prompt = f"{system_msg}\n\n{user_msg}"

    try:
        raw = invoke_evolution_llm(combined_prompt)
    except Exception as e:
        logger.error(f"[evolve] LLM call failed: {e}")
        # Propagate so the main-loop evo-phase can auto-recover / trip the
        # 3-strike human-intervention fuse instead of silently keeping π.
        raise EvolutionLLMError(f"evolve_prompts LLM call failed: {e}") from e

    json_match = re.search(r'```json\s*(\{.*?\})\s*```', raw, re.DOTALL)
    if json_match:
        raw = json_match.group(1)
    else:
        brace_start = raw.find("{")
        brace_end = raw.rfind("}")
        if brace_start != -1 and brace_end != -1:
            raw = raw[brace_start:brace_end + 1]

    try:
        evolved = json.loads(raw)
    except json.JSONDecodeError as e:
        logger.error(f"[evolve] Failed to parse LLM response as JSON: {e}")
        logger.error(f"[evolve] Raw response: {raw[:500]}")
        return current_prompts, f"JSON parse error: {e}"

    new_prompts = {}
    for name in EVOLVABLE_PROMPTS:
        if name in evolved and isinstance(evolved[name], str) and evolved[name].strip():
            new_prompts[name] = evolved[name]
        else:
            new_prompts[name] = current_prompts.get(name, "")

    new_prompts = _strip_db_specific_rules(new_prompts, failure_report)

    changes_summary = evolved.get("changes_summary", "(no summary)")
    logger.info(f"[evolve] Changes: {changes_summary}")

    return new_prompts, changes_summary


def _load_best_prompts_from_window(
    output_dir: Path,
    window_iters: list[int],
) -> tuple[dict[str, str] | None, int | None, float]:
    """Pick prompts that produced the best EX among window_iters.

    Prefers prompts_used (evaluated π); falls back to prompts_before / prompts_after.
    Returns (prompts, best_iteration, best_ex).
    """
    best_ex = -1.0
    best_iter = None
    best_prompts = None
    for i in window_iters:
        sp = output_dir / f"iteration_{i:03d}" / "summary.json"
        if not sp.exists():
            continue
        s = json.loads(sp.read_text(encoding="utf-8"))
        if s.get("eval_invalid"):
            continue
        ex = float(s.get("ex_accuracy") or 0.0)
        if ex < best_ex:
            continue
        for sub in ("prompts_used", "prompts_before", "prompts_after"):
            pdir = output_dir / f"iteration_{i:03d}" / sub
            if pdir.exists():
                loaded = load_prompts(pdir)
                if loaded:
                    best_ex = ex
                    best_iter = i
                    best_prompts = loaded
                    break
    return best_prompts, best_iter, best_ex


def _trailing_iters_at_limit(prompt_history: list[dict], current_limit: int) -> list[int]:
    """Iteration numbers of the trailing run that used current_limit samples."""
    out: list[int] = []
    for e in reversed(prompt_history):
        n = e.get("n_total")
        if n is None:
            continue
        if int(n) != int(current_limit):
            break
        out.append(int(e["iteration"]))
    out.reverse()
    return out


def _scale_window_for_n(n: int) -> int:
    """Dynamic scale window length by current sample size.

    Agreed schedule:
      n ≤ 75     → 5
      n ≤ 150    → 4
      n ≤ 499    → 3   (covers 151–250 and 251–499)
      n ≥ 500    → 2
    """
    if n <= 75:
        return 5
    if n <= 150:
        return 4
    if n <= 499:
        return 3
    return 2


def _maybe_expand_sample_size(
    *,
    output_dir: Path,
    prompts_dir: Path,
    prompt_history: list[dict],
    current_limit: int,
    max_limit: int,
    ex_tolerance: float,
    best_accuracy: float,
    best_prompts: dict[str, str] | None,
) -> tuple[int, float, dict[str, str] | None, dict[str, str] | None, str | None]:
    """Expand ×1.5 when either trigger fires; restore best evaluated π in scope.

    Triggers (OR):
      A) completed W(n) valid evals at current n  → best of that window
      B) last two evals at current n are non-decreasing within τ
         (EX_t ≥ EX_{t-1} − τ) → best of those two

    If already at max_limit and A fires: still restore best-of-window π (no n change).

    Returns (new_limit, best_accuracy, best_prompts, restored_prompts_or_None, msg_or_None)
    """
    trailing = _trailing_iters_at_limit(prompt_history, current_limit)
    if not trailing:
        return current_limit, best_accuracy, best_prompts, None, None

    w = _scale_window_for_n(current_limit)
    trigger_a = len(trailing) >= w
    trigger_b = False
    if len(trailing) >= 2:
        i_prev, i_cur = trailing[-2], trailing[-1]
        ex_prev = ex_cur = None
        for e in prompt_history:
            if int(e.get("iteration") or -1) == i_prev:
                ex_prev = e.get("ex_accuracy")
            if int(e.get("iteration") or -1) == i_cur:
                ex_cur = e.get("ex_accuracy")
        if isinstance(ex_prev, (int, float)) and isinstance(ex_cur, (int, float)):
            trigger_b = float(ex_cur) >= float(ex_prev) - ex_tolerance

    if not trigger_a and not trigger_b:
        return current_limit, best_accuracy, best_prompts, None, None

    # Candidate iters: A-window and/or last-two from B.
    candidates: list[int] = []
    reasons: list[str] = []
    if trigger_a:
        candidates.extend(trailing[-w:])
        reasons.append(f"window W({current_limit})={w} full ({len(trailing)} iters)")
    if trigger_b:
        candidates.extend(trailing[-2:])
        reasons.append(f"2-iter non-decrease within ±{ex_tolerance:.1%}")
    # unique preserve order
    seen: set[int] = set()
    window_iters: list[int] = []
    for i in candidates:
        if i not in seen:
            seen.add(i)
            window_iters.append(i)

    picked, best_iter, best_ex = _load_best_prompts_from_window(output_dir, window_iters)
    if picked is None or best_iter is None:
        return current_limit, best_accuracy, best_prompts, None, None

    old_limit = current_limit
    at_cap = current_limit >= max_limit
    # Progressive ×1.5 until n≥850; then jump straight to full max_limit
    # (skip the intermediate 850→1275 hop before 1534).
    # EVO_SCALE_JUMP_TO_FULL=1 → any expand jumps to max_limit (used mid-run).
    jump_to_full = os.getenv("EVO_SCALE_JUMP_TO_FULL", "").strip().lower() in (
        "1", "true", "yes", "on",
    )
    if at_cap:
        new_limit = current_limit
    elif jump_to_full or current_limit >= 850:
        new_limit = max_limit
    else:
        new_limit = min(max_limit, max(current_limit + 1, int(current_limit * 1.5)))
        # If ×1.5 doesn't move (e.g. tiny n), bump at least +1 until cap.
        if new_limit == old_limit:
            new_limit = min(max_limit, old_limit + 1)

    save_prompts(prompts_dir, picked)
    new_best_acc = max(best_accuracy, best_ex)
    new_best_prompts = picked if best_ex >= best_accuracy else best_prompts

    if at_cap or new_limit == old_limit:
        msg = (
            f"Scale trigger [{'; '.join(reasons)}]: restore best π from iter "
            f"{best_iter} (EX={best_ex:.1%}); n already at cap {old_limit}"
        )
        print(f"[scale] {msg}")
        return old_limit, new_best_acc, new_best_prompts, picked, msg

    hop = ""
    if (jump_to_full or old_limit >= 850) and new_limit == max_limit and old_limit < max_limit:
        hop = " (jump-to-full)"
    msg = (
        f"Scale trigger [{'; '.join(reasons)}]: restore best π from iter "
        f"{best_iter} (EX={best_ex:.1%}), expanding {old_limit} → {new_limit}{hop}"
    )
    print(f"[scale] {msg}")
    return new_limit, new_best_acc, new_best_prompts, picked, msg


def _planned_stop_iter(output_dir: Path) -> int | None:
    """If STOP_AFTER_ONE_MORE_EVAL contains an iteration number, stop after that eval."""
    marker = output_dir / "STOP_AFTER_ONE_MORE_EVAL"
    if not marker.exists():
        return None
    raw = marker.read_text(encoding="utf-8").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _write_prompt_bundle(dest: Path, prompts: dict[str, str]) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    for name, content in prompts.items():
        (dest / f"{name}.txt").write_text(content, encoding="utf-8")


def save_iteration_record(
    output_dir: Path,
    iteration: int,
    eval_results: dict,
    failure_report: str,
    prompts: dict[str, str],
    changes_summary: str,
    timing: dict,
    prev_prompts: dict[str, str] | None = None,
) -> None:
    """Save complete iteration record.

    Layout for later analysis:
      iteration_XXX/prompts_used/   — prompts that produced this EX
      iteration_XXX/prompts_after/  — prompts after evolve (next-iter seed)
      iteration_XXX/prompts_before/ — alias of prompts_used when available
      prompt_snapshots/iter_XXX_{used,after}/ — flat copies across the run
    """
    iter_dir = output_dir / f"iteration_{iteration:03d}"
    iter_dir.mkdir(parents=True, exist_ok=True)

    # `prompts` here is the post-evolve (or reverted/current) bundle.
    _write_prompt_bundle(iter_dir / "prompts_after", prompts)
    # Prefer explicit evaluated prompts; fall back to current if absent.
    used = prev_prompts if prev_prompts is not None else prompts
    _write_prompt_bundle(iter_dir / "prompts_used", used)
    if prev_prompts is not None:
        _write_prompt_bundle(iter_dir / "prompts_before", prev_prompts)

    snap_root = output_dir / "prompt_snapshots"
    _write_prompt_bundle(snap_root / f"iter_{iteration:03d}_used", used)
    _write_prompt_bundle(snap_root / f"iter_{iteration:03d}_after", prompts)

    (iter_dir / "failure_report.md").write_text(failure_report, encoding="utf-8")

    summary = {
        "iteration": iteration,
        "model": _get_current_model(),
        "ex_accuracy": eval_results["ex_accuracy"],
        "n_pass": eval_results["n_pass"],
        "n_total": eval_results["n_total"],
        "n_error": eval_results["n_error"],
        "n_empty": eval_results.get("n_empty", 0),
        "n_silent_empty": eval_results.get("n_silent_empty", 0),
        "trailing_empty_run": eval_results.get("trailing_empty_run", 0),
        "empty_rate": eval_results.get("empty_rate", 0.0),
        "eval_invalid": bool(eval_results.get("eval_invalid", False)),
        "eval_degraded": bool(eval_results.get("eval_degraded", False)),
        "eval_retries": eval_results.get("eval_retries", 0),
        "canary": eval_results.get("canary"),
        "changes_summary": changes_summary,
        "timing": timing,
        "timestamp": datetime.now().isoformat(),
    }
    (iter_dir / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")

    per_item = []
    completed_ids = []
    for r in eval_results["results"]:
        iid = r.get("instance_id")
        status = r.get("status", "")
        per_item.append({
            "instance_id": iid,
            "db_id": r.get("db_id"),
            "question": r.get("question", "")[:100],
            "predict": r.get("predict", "")[:500],
            "ex_score": r.get("ex_score", 0),
            "ex_correct": r.get("ex_correct", False),
            "revision_count": r.get("revision_count", 0),
            "status": status,
            "error": r.get("error", "")[:300] if r.get("error") else None,
            "elapsed_seconds": r.get("elapsed_seconds", 0),
        })
        if status == "success":
            completed_ids.append(iid)
    (iter_dir / "per_item_results.json").write_text(
        json.dumps(per_item, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    (iter_dir / "completed_ids.json").write_text(
        json.dumps(sorted(completed_ids), ensure_ascii=False), encoding="utf-8"
    )


def update_evolution_log(output_dir: Path, iteration: int, eval_results: dict, changes_summary: str) -> None:
    """Append to the cumulative evolution log."""
    log_path = output_dir / "evolution_log.md"
    if not log_path.exists():
        log_path.write_text("# Prompt Evolution Log\n\n", encoding="utf-8")

    entry = (
        f"## Iteration {iteration}\n"
        f"- **EX Accuracy**: {eval_results['ex_accuracy']:.1%} "
        f"({eval_results['n_pass']}/{eval_results['n_total']})\n"
        f"- **Errors**: {eval_results['n_error']}\n"
        f"- **Empty preds**: {eval_results.get('n_empty', 0)} "
        f"(silent={eval_results.get('n_silent_empty', 0)}, "
        f"trailing={eval_results.get('trailing_empty_run', 0)}, "
        f"rate={eval_results.get('empty_rate', 0):.1%})\n"
        f"- **Eval invalid**: {bool(eval_results.get('eval_invalid', False))}\n"
        f"- **Eval degraded**: {bool(eval_results.get('eval_degraded', False))}\n"
        f"- **Changes**: {changes_summary}\n"
        f"- **Time**: {datetime.now().strftime('%Y-%m-%d %H:%M')}\n\n"
    )
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(entry)


def main():
    parser = argparse.ArgumentParser(description="Prompt Evolution Loop for sage_sql")
    parser.add_argument("--prompts-dir", type=str, required=True,
                        help="Directory containing initial prompt .txt files")
    parser.add_argument("--output-dir", type=str, default=None,
                        help="Output directory (default: sage_sql/evolution/runs/<timestamp>)")
    parser.add_argument("--dataset", type=str, default="bird_dev")
    parser.add_argument("--limit", type=int, default=1534,
                        help="Max number of samples (upper bound for progressive scaling; "
                             "default 1534 = full bird_dev)")
    parser.add_argument("--initial-limit", type=int, default=50,
                        help="Initial number of samples for progressive scaling")
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--max-iterations", type=int, default=10)
    parser.add_argument("--num-threads", type=int, default=6)
    parser.add_argument("--target-ex", type=float, default=0.80,
                        help="Stop when EX reaches this target")
    parser.add_argument("--ex-tolerance", type=float, default=0.015,
                        help="Noise band for EX (default 0.015 = 1.5pp). "
                             "Used for regression/revert and non-decrease scale trigger.")
    parser.add_argument("--ablation", type=str, default=None,
                        help="JSON string for ablation_config")
    parser.add_argument("--resume", type=str, default=None,
                        help="Resume from an existing output directory path")
    parser.add_argument("--timeout", type=int, default=180,
                        help="Per-item timeout in seconds (default: 180)")
    args = parser.parse_args()
    ex_tolerance = max(0.0, float(args.ex_tolerance))

    prompts_dir = Path(args.prompts_dir).resolve()
    if not prompts_dir.exists():
        print(f"Error: prompts directory not found: {prompts_dir}")
        sys.exit(1)

    if args.resume:
        output_dir = Path(args.resume).resolve()
        if not output_dir.exists():
            print(f"Error: resume directory not found: {output_dir}")
            sys.exit(1)
        last_iter = 0
        for d in output_dir.iterdir():
            if d.is_dir() and d.name.startswith("iteration_"):
                try:
                    n = int(d.name.split("_")[1])
                    if n > last_iter:
                        last_iter = n
                except ValueError:
                    pass
        start_iteration = last_iter + 1
        if last_iter > 0:
            last_summary_path = output_dir / f"iteration_{last_iter:03d}" / "summary.json"
            if last_summary_path.exists():
                last_summary = json.loads(last_summary_path.read_text(encoding="utf-8"))
                # Walk back over eval_invalid iters so resume state reflects
                # the last *valid* accuracy (invalid must still leave a summary).
                valid_summary = last_summary
                valid_iter = last_iter
                while valid_summary.get("eval_invalid") and valid_iter > 1:
                    valid_iter -= 1
                    vp = output_dir / f"iteration_{valid_iter:03d}" / "summary.json"
                    if not vp.exists():
                        break
                    valid_summary = json.loads(vp.read_text(encoding="utf-8"))
                prev_accuracy = None if valid_summary.get("eval_invalid") else valid_summary.get("ex_accuracy")
                best_accuracy = prev_accuracy or 0.0
                # Prefer best prompts from the highest-EX valid iteration
                best_prompts = None
                best_ex = -1.0
                for i in range(last_iter, 0, -1):
                    sp = output_dir / f"iteration_{i:03d}" / "summary.json"
                    pdir = output_dir / f"iteration_{i:03d}" / "prompts_after"
                    if not sp.exists() or not pdir.exists():
                        continue
                    s = json.loads(sp.read_text(encoding="utf-8"))
                    if s.get("eval_invalid"):
                        continue
                    ex = float(s.get("ex_accuracy") or 0.0)
                    if ex > best_ex:
                        best_ex = ex
                        best_accuracy = ex
                        best_prompts = load_prompts(pdir)
                if best_prompts is None:
                    for i in range(last_iter, 0, -1):
                        pdir = output_dir / f"iteration_{i:03d}" / "prompts_after"
                        if pdir.exists():
                            best_prompts = load_prompts(pdir)
                            break
                prev_prompts = None
                if last_iter >= 2:
                    prev_pdir = output_dir / f"iteration_{last_iter-1:03d}" / "prompts_after"
                    if prev_pdir.exists():
                        prev_prompts = load_prompts(prev_pdir)
                prev_changes_summary = last_summary.get("changes_summary")
                changes_summary = prev_changes_summary or "Resumed from previous run"
                print(
                    f"[resume] Resuming from iteration {last_iter}, "
                    f"last_valid_EX="
                    f"{f'{prev_accuracy:.1%}' if prev_accuracy is not None else 'n/a'}, "
                    f"best_EX={best_accuracy:.1%}, "
                    f"last_invalid={bool(last_summary.get('eval_invalid'))}"
                )
            else:
                start_iteration = 1
                prev_accuracy = None
                best_accuracy = 0.0
                best_prompts = None
                prev_prompts = None
                prev_changes_summary = None
                changes_summary = "Resumed (no previous summary)"
        else:
            start_iteration = 1
            prev_accuracy = None
            best_accuracy = 0.0
            best_prompts = None
            prev_prompts = None
            prev_changes_summary = None
            changes_summary = "Resumed (fresh start)"
    else:
        if args.output_dir:
            output_dir = Path(args.output_dir).resolve()
        else:
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            output_dir = Path(__file__).resolve().parent / "runs" / f"evo_{timestamp}"
        start_iteration = 1
        prev_accuracy = None
        best_accuracy = 0.0
        best_prompts = None
        prev_prompts = None
        prev_changes_summary = None
        changes_summary = "Initial prompts (no changes yet)"

    output_dir.mkdir(parents=True, exist_ok=True)

    # Persist run config for post-hoc analysis (models, scaling, seed prompts).
    run_config = {
        "pipeline_model": _get_current_model(),
        "evo_llm_model": os.getenv("EVO_LLM_MODEL", EVO_LLM_MODEL),
        "dataset": args.dataset,
        "prompts_dir": str(prompts_dir),
        "initial_limit": args.initial_limit,
        "limit": args.limit,
        "max_iterations": args.max_iterations,
        "ex_tolerance": ex_tolerance,
        "num_threads": args.num_threads,
        "timeout": args.timeout,
        "target_ex": args.target_ex,
        "start_iteration": start_iteration,
        "timestamp": datetime.now().isoformat(),
    }
    (output_dir / "evo_config.json").write_text(
        json.dumps(run_config, indent=2, ensure_ascii=False), encoding="utf-8"
    )

    ablation_config = json.loads(args.ablation) if args.ablation else None

    set_runtime_dataset(args.dataset)
    set_evolution_prompts_dir(prompts_dir)

    prompts = load_prompts(prompts_dir)
    print(f"\n{'='*60}")
    print(f"Prompt Evolution Loop")
    print(f"  Prompts dir: {prompts_dir}")
    print(f"  Output dir:  {output_dir}")
    print(f"  Dataset:     {args.dataset}")
    print(f"  Limit:       {args.limit}")
    print(f"  Max iters:   {args.max_iterations}")
    print(f"  Start from:  iteration {start_iteration}")
    print(f"  Threads:     {args.num_threads}")
    print(f"  Timeout:     {args.timeout}s per item")
    print(f"  Target EX:   {args.target_ex:.0%}")
    print(f"  EX tol:      ±{ex_tolerance:.1%} (noise band)")
    print(f"  Init/Max n:  {args.initial_limit}/{args.limit} "
          f"(×1.5 on W(n) full OR 2-iter non-decrease; "
          f"W: ≤75→5, ≤150→4, ≤499→3, ≥500→2; "
          f"n≥850 or EVO_SCALE_JUMP_TO_FULL → jump to full {args.limit})")
    print(f"  Evo LLM:     {os.getenv('EVO_LLM_MODEL', EVO_LLM_MODEL)}")
    print(f"  Evo timeout: {os.getenv('EVO_LLM_REQUEST_TIMEOUT', _EVO_LLM_REQUEST_TIMEOUT)}s "
          f"(phase strikes={_EVO_PHASE_MAX_FAILURES})")
    print(f"  Evolvable:   {EVOLVABLE_PROMPTS}")
    print(f"{'='*60}\n")

    if start_iteration == 1 and not (output_dir / "prompts_v0_initial").exists():
        shutil.copytree(prompts_dir, output_dir / "prompts_v0_initial")

    consecutive_regressions = 0
    consecutive_evo_failures = 0

    initial_limit = max(10, args.initial_limit)
    current_limit = initial_limit
    # Rebuild prompt evolution trail from prior iteration summaries (resume-safe).
    prompt_history: list[dict] = []
    resumed_limit = None
    for i in range(1, start_iteration):
        sp = output_dir / f"iteration_{i:03d}" / "summary.json"
        if not sp.exists():
            continue
        s = json.loads(sp.read_text(encoding="utf-8"))
        if s.get("eval_invalid"):
            continue
        prompt_history.append({
            "iteration": i,
            "ex_accuracy": s.get("ex_accuracy"),
            "n_total": s.get("n_total"),
            "changes_summary": s.get("changes_summary"),
            "note": "eval_degraded" if s.get("eval_degraded") else None,
        })
        if s.get("n_total"):
            resumed_limit = int(s["n_total"])
    if resumed_limit:
        current_limit = min(args.limit, max(initial_limit, resumed_limit))
        print(f"[resume] Restored progressive sample size → {current_limit}")

    # If a scale trigger is already satisfied from history, apply it before looping.
    (
        current_limit, best_accuracy, best_prompts, restored, scale_msg
    ) = _maybe_expand_sample_size(
        output_dir=output_dir,
        prompts_dir=prompts_dir,
        prompt_history=prompt_history,
        current_limit=current_limit,
        max_limit=args.limit,
        ex_tolerance=ex_tolerance,
        best_accuracy=best_accuracy,
        best_prompts=best_prompts,
    )
    if restored is not None:
        prev_prompts = None
        prev_changes_summary = scale_msg
        changes_summary = scale_msg or changes_summary
        prev_accuracy = best_accuracy
        print(f"[resume] {scale_msg}")

    for iteration in range(start_iteration, args.max_iterations + 1):
        iter_start = time.time()
        print(f"\n{'='*60}")
        print(f"  Iteration {iteration}/{args.max_iterations} (samples={current_limit})")
        print(f"{'='*60}\n")

        set_evolution_prompts_dir(prompts_dir)
        prompts = load_prompts(prompts_dir)

        ckpt_path = output_dir / f"checkpoint_iter{iteration:03d}.json"

        t0 = time.time()
        eval_results = None
        eval_retries = 0
        while True:
            eval_results = run_evaluation(
                dataset_key=args.dataset,
                limit=current_limit,
                offset=args.offset,
                num_threads=args.num_threads,
                ablation_config=ablation_config,
                checkpoint_path=ckpt_path,
                timeout_seconds=args.timeout,
            )
            if not _eval_is_invalid(eval_results):
                break
            eval_retries += 1
            logger.warning(
                "[iter %d] EVAL INVALID: empty=%d/%d (rate=%.1f%%, silent=%d, trailing=%d). "
                "retry %d/%d",
                iteration,
                eval_results.get("n_empty", 0),
                eval_results.get("n_total", 0),
                100.0 * float(eval_results.get("empty_rate") or 0.0),
                eval_results.get("n_silent_empty", 0),
                eval_results.get("trailing_empty_run", 0),
                eval_retries,
                _MAX_EVAL_RETRIES,
            )
            if eval_retries > _MAX_EVAL_RETRIES:
                break
            purged = _purge_empty_from_checkpoint(ckpt_path)
            print(
                f"[iter {iteration}] ⚠️ Eval contaminated by empty preds; "
                f"purged {len(purged)} ids, sleeping {_EVAL_RETRY_SLEEP_SECONDS}s then retrying"
            )
            time.sleep(_EVAL_RETRY_SLEEP_SECONDS)

        eval_time = time.time() - t0
        eval_results["eval_retries"] = eval_retries
        eval_invalid = _eval_is_invalid(eval_results)
        eval_results["eval_invalid"] = eval_invalid
        eval_results["eval_degraded"] = False

        accuracy = eval_results["ex_accuracy"]
        print(
            f"\n[iter {iteration}] EX = {accuracy:.1%} "
            f"({eval_results['n_pass']}/{eval_results['n_total']}) "
            f"empty={eval_results.get('n_empty', 0)} "
            f"invalid={eval_invalid} retries={eval_retries}"
        )

        # Fix A2: exhausted retries → 5-item canary (same π, first N instances).
        # Canary also empty → hard stop (broken π or sustained outage).
        # Canary healthy → accept as valid+degraded so revert/select still see the drop.
        if eval_invalid:
            canary_ckpt = output_dir / f"checkpoint_canary_iter{iteration:03d}.json"
            if canary_ckpt.exists():
                canary_ckpt.unlink()
            print(
                f"[iter {iteration}] Eval still invalid after {eval_retries} retries; "
                f"running {_CANARY_N}-item canary..."
            )
            canary = run_evaluation(
                dataset_key=args.dataset,
                limit=_CANARY_N,
                offset=args.offset,
                num_threads=min(args.num_threads, _CANARY_N),
                ablation_config=ablation_config,
                checkpoint_path=canary_ckpt,
                timeout_seconds=args.timeout,
            )
            # Canary uses a majority-empty test — the 5% hygiene gate is for large n
            # and would false-trigger on a single miss in 5 items.
            canary_n = int(canary.get("n_total") or 0)
            canary_empty = int(canary.get("n_empty") or 0)
            canary_bad = (
                canary_n <= 0
                or canary_empty >= max(3, (canary_n + 1) // 2)
                or float(canary.get("empty_rate") or 0.0) > 0.5
            )
            if canary_bad:
                msg = (
                    f"EVAL_ABORT: main empty_rate={eval_results.get('empty_rate', 0):.1%} "
                    f"trailing={eval_results.get('trailing_empty_run', 0)}; "
                    f"canary empty={canary.get('n_empty')}/{canary.get('n_total')} "
                    f"— sustained outage or π broke output format"
                )
                eval_results["eval_invalid"] = True
                eval_results["canary"] = {
                    "n_empty": canary.get("n_empty"),
                    "n_total": canary.get("n_total"),
                    "empty_rate": canary.get("empty_rate"),
                    "ex_accuracy": canary.get("ex_accuracy"),
                }
                timing = {
                    "eval_s": round(eval_time, 1),
                    "analysis_s": 0.0,
                    "evolve_s": 0.0,
                    "total_s": round(time.time() - iter_start, 1),
                }
                save_iteration_record(
                    output_dir, iteration, eval_results, msg,
                    prompts, msg, timing, prev_prompts,
                )
                update_evolution_log(output_dir, iteration, eval_results, msg)
                print(f"[iter {iteration}] {msg}")
                sys.exit(2)

            # Canary healthy: accept contaminated eval as degraded but valid.
            eval_results["eval_invalid"] = False
            eval_results["eval_degraded"] = True
            eval_results["canary"] = {
                "n_empty": canary.get("n_empty"),
                "n_total": canary.get("n_total"),
                "empty_rate": canary.get("empty_rate"),
                "ex_accuracy": canary.get("ex_accuracy"),
            }
            eval_invalid = False
            print(
                f"[iter {iteration}] Canary OK (empty={canary.get('n_empty')}/"
                f"{canary.get('n_total')}); accepting eval as degraded — "
                "selection/revert will see the accuracy"
            )

        # Planned early stop: finish this eval, write the record, skip analyze/evolve.
        stop_at = _planned_stop_iter(output_dir)
        if stop_at is not None and iteration >= stop_at:
            msg = (
                f"Planned stop after iteration {iteration} eval "
                "(upgraded prompts already evaluated once; no further analyze/evolve)."
            )
            timing = {
                "eval_s": round(eval_time, 1),
                "analysis_s": 0.0,
                "evolve_s": 0.0,
                "total_s": round(time.time() - iter_start, 1),
            }
            save_iteration_record(
                output_dir, iteration, eval_results, msg,
                prompts, msg, timing, None,
            )
            update_evolution_log(output_dir, iteration, eval_results, msg)
            print(f"\n[stop] {msg}")
            print(f"Evolution stopped. Results in: {output_dir}")
            sys.exit(0)

        if accuracy > best_accuracy:
            best_accuracy = accuracy
            best_prompts = prompts.copy()
            consecutive_regressions = 0
        elif prev_accuracy is not None and accuracy < prev_accuracy - ex_tolerance:
            consecutive_regressions += 1
        else:
            consecutive_regressions = 0

        if consecutive_regressions >= 2 and best_prompts is not None:
            print(f"\n[iter {iteration}] ⚠️ EX regressed for {consecutive_regressions} consecutive iterations. "
                  f"Reverting to best prompts (EX={best_accuracy:.1%})")
            prompts = best_prompts.copy()
            save_prompts(prompts_dir, prompts)
            prev_accuracy = best_accuracy
            prev_prompts = None
            prev_changes_summary = "REVERTED to best version due to consecutive regressions"
            consecutive_regressions = 0
            changes_summary = "REVERTED to best version"

            timing = {
                "eval_s": round(eval_time, 1),
                "analysis_s": 0.0,
                "evolve_s": 0.0,
                "total_s": round(time.time() - iter_start, 1),
            }
            save_iteration_record(output_dir, iteration, eval_results, "Reverted to best prompts",
                                  prompts, changes_summary, timing, prev_prompts)
            update_evolution_log(output_dir, iteration, eval_results, changes_summary)
            prompt_history.append({
                "iteration": iteration,
                "ex_accuracy": accuracy,
                "n_total": eval_results.get("n_total"),
                "changes_summary": changes_summary,
                "note": "reverted_to_best",
            })
            continue

        if accuracy >= args.target_ex:
            print(f"\nTarget EX reached! {accuracy:.1%} >= {args.target_ex:.0%}")
            save_iteration_record(output_dir, iteration, eval_results, "Target reached!",
                                  prompts, changes_summary, {"eval_s": eval_time}, prev_prompts)
            update_evolution_log(output_dir, iteration, eval_results, "Target reached!")
            break

        # Analyze + evolve with auto-recover. Three consecutive phase failures → stop
        # and ask for human intervention (exit code 3).
        failure_report = ""
        new_prompts = prompts
        evolve_changes = ""
        analysis_time = 0.0
        evolve_time = 0.0
        evo_phase_ok = False
        for evo_attempt in range(1, _EVO_PHASE_MAX_FAILURES + 1):
            try:
                t0 = time.time()
                failure_report = analyze_failures(eval_results)
                analysis_time = time.time() - t0

                t0 = time.time()
                new_prompts, evolve_changes = evolve_prompts(
                    current_prompts=prompts,
                    failure_report=failure_report,
                    prev_accuracy=prev_accuracy,
                    current_accuracy=accuracy,
                    iteration=iteration,
                    prev_prompts=prev_prompts,
                    prev_changes_summary=prev_changes_summary,
                    prompt_history=prompt_history,
                    ex_tolerance=ex_tolerance,
                )
                evolve_time = time.time() - t0
                evo_phase_ok = True
                consecutive_evo_failures = 0
                stuck_path = output_dir / "HUMAN_INTERVENTION_REQUIRED.json"
                if stuck_path.exists():
                    stuck_path.unlink()
                break
            except Exception as e:
                consecutive_evo_failures += 1
                logger.error(
                    "[iter %d] evo-phase attempt %d/%d failed (%d consecutive): %s",
                    iteration, evo_attempt, _EVO_PHASE_MAX_FAILURES,
                    consecutive_evo_failures, e,
                )
                print(
                    f"[iter {iteration}] ⚠️ evo-phase failed "
                    f"({evo_attempt}/{_EVO_PHASE_MAX_FAILURES}, "
                    f"consecutive={consecutive_evo_failures}): {e}"
                )
                if evo_attempt >= _EVO_PHASE_MAX_FAILURES or consecutive_evo_failures >= _EVO_PHASE_MAX_FAILURES:
                    msg = (
                        f"HUMAN INTERVENTION REQUIRED: evolution LLM phase failed "
                        f"{consecutive_evo_failures} consecutive times at iteration {iteration}. "
                        f"Last error: {e}. Resume with --resume after fixing API/network."
                    )
                    payload = {
                        "iteration": iteration,
                        "consecutive_failures": consecutive_evo_failures,
                        "error": str(e),
                        "ex_accuracy": accuracy,
                        "n_total": eval_results.get("n_total"),
                        "timestamp": datetime.now().isoformat(),
                        "hint": "Fix EVO_LLM connectivity/timeout, then: "
                                "python -m sage_sql.evolution.run --resume <output_dir> ...",
                    }
                    (output_dir / "HUMAN_INTERVENTION_REQUIRED.json").write_text(
                        json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8"
                    )
                    save_iteration_record(
                        output_dir, iteration, eval_results, msg,
                        prompts, msg, {"eval_s": round(eval_time, 1)}, prev_prompts,
                    )
                    update_evolution_log(output_dir, iteration, eval_results, msg)
                    print(f"\n🛑 {msg}")
                    sys.exit(3)
                print(
                    f"[iter {iteration}] Auto-recover: sleeping {_EVO_PHASE_RETRY_SLEEP:.0f}s "
                    f"then retrying analyze+evolve..."
                )
                time.sleep(_EVO_PHASE_RETRY_SLEEP)

        if not evo_phase_ok:
            continue

        new_changes = []
        for name in EVOLVABLE_PROMPTS:
            if new_prompts.get(name, "") != prompts.get(name, ""):
                new_changes.append(name)
        changes_summary = f"Modified: {', '.join(new_changes)}" if new_changes else "No changes"
        changes_summary += f" | LLM summary: {evolve_changes}"

        save_prompts(prompts_dir, new_prompts)

        timing = {
            "eval_s": round(eval_time, 1),
            "analysis_s": round(analysis_time, 1),
            "evolve_s": round(evolve_time, 1),
            "total_s": round(time.time() - iter_start, 1),
        }

        save_iteration_record(
            output_dir, iteration, eval_results, failure_report,
            new_prompts, changes_summary, timing, prompts,
        )
        update_evolution_log(output_dir, iteration, eval_results, changes_summary)

        prompt_history.append({
            "iteration": iteration,
            "ex_accuracy": accuracy,
            "n_total": eval_results.get("n_total"),
            "changes_summary": changes_summary,
            "note": "eval_degraded" if eval_results.get("eval_degraded") else None,
        })

        prev_accuracy = accuracy
        prev_prompts = prompts.copy()
        prev_changes_summary = changes_summary

        # Progressive scaling: W(n)-window OR 2-iter non-decrease → restore best π, ×1.5.
        # If the next iteration is the planned final eval, keep the prompts just evolved.
        stop_at = _planned_stop_iter(output_dir)
        if stop_at is not None and iteration + 1 == stop_at:
            print(
                f"[stop] Next eval is planned final iteration {stop_at}; "
                "keeping just-evolved prompts (skip π restore)."
            )
            restored, scale_msg = None, None
        else:
            (
                current_limit, best_accuracy, best_prompts, restored, scale_msg
            ) = _maybe_expand_sample_size(
            output_dir=output_dir,
            prompts_dir=prompts_dir,
            prompt_history=prompt_history,
            current_limit=current_limit,
            max_limit=args.limit,
            ex_tolerance=ex_tolerance,
            best_accuracy=best_accuracy,
            best_prompts=best_prompts,
        )
        if restored is not None:
            # Next iter loads restored best π from prompts_dir.
            prev_prompts = None
            prev_changes_summary = scale_msg
            prev_accuracy = best_accuracy

        print(f"[iter {iteration}] Timing: eval={timing['eval_s']}s, "
              f"analysis={timing['analysis_s']}s, evolve={timing['evolve_s']}s")
        print(f"[iter {iteration}] {changes_summary}")
        if scale_msg:
            print(f"[iter {iteration}] {scale_msg}")

    print(f"\n{'='*60}")
    print(f"Evolution complete. Results in: {output_dir}")
    print(f"{'='*60}")

    log_path = output_dir / "evolution_log.md"
    if log_path.exists():
        print(f"\nEvolution log:\n{log_path.read_text(encoding='utf-8')}")


if __name__ == "__main__":
    main()
