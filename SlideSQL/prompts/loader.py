"""Dataset-isolated prompt loader for Sage-SQL.

Directory layout:
  SlideSQL/prompts/
    bird/    → BIRD prompts (default fallback)
    spider/  → Spider prompts
    dbqa/    → KaggleDBQA prompts

Routing:
- bird_dev → BIRD
- spider_dev / spider_test → Spider
- dbqa → DBQA
- other → BIRD fallback

Evolution mode: set_evolution_prompts_dir() makes get_prompt() prefer
external .txt files for schema_retrieval / sql_generation / sql_revision.
"""

from __future__ import annotations

from pathlib import Path

from SlideSQL.config.dataset_config import (
    DATASET_DBQA,
    DATASET_SPIDER_DEV,
    DATASET_SPIDER_TEST,
)
from SlideSQL.prompts.bird import (
    BIRD_COLUMN_DISAMBIGUATION_PROMPT,
    BIRD_QUERY_PLANNING_PROMPT,
    BIRD_REFLECTION_PROMPT,
    BIRD_SCHEMA_RETRIEVAL_PROMPT,
    BIRD_SQL_ANALYSIS_PROMPT,
    BIRD_SQL_GENERATION_PROMPT,
    BIRD_SQL_REVISION_PROMPT,
    BIRD_SQL_VALIDATOR_PROMPT,
    BIRD_SQL_WRITING_PROMPT,
)
from SlideSQL.prompts.dbqa import (
    DBQA_COLUMN_DISAMBIGUATION_PROMPT,
    DBQA_QUERY_PLANNING_PROMPT,
    DBQA_REFLECTION_PROMPT,
    DBQA_SCHEMA_RETRIEVAL_PROMPT,
    DBQA_SQL_ANALYSIS_PROMPT,
    DBQA_SQL_GENERATION_PROMPT,
    DBQA_SQL_REVISION_PROMPT,
    DBQA_SQL_VALIDATOR_PROMPT,
    DBQA_SQL_WRITING_PROMPT,
)
from SlideSQL.prompts.spider import (
    SPIDER_COLUMN_DISAMBIGUATION_PROMPT,
    SPIDER_QUERY_PLANNING_PROMPT,
    SPIDER_REFLECTION_PROMPT,
    SPIDER_SCHEMA_RETRIEVAL_PROMPT,
    SPIDER_SQL_ANALYSIS_PROMPT,
    SPIDER_SQL_GENERATION_PROMPT,
    SPIDER_SQL_REVISION_PROMPT,
    SPIDER_SQL_VALIDATOR_PROMPT,
    SPIDER_SQL_WRITING_PROMPT,
)

_EVOLUTION_PROMPTS_DIR: Path | None = None

_BIRD_PROMPTS = {
    "sql_generation": BIRD_SQL_GENERATION_PROMPT,
    "sql_revision": BIRD_SQL_REVISION_PROMPT,
    "schema_retrieval": BIRD_SCHEMA_RETRIEVAL_PROMPT,
    "sql_validation": BIRD_SQL_VALIDATOR_PROMPT,
    "sql_analysis": BIRD_SQL_ANALYSIS_PROMPT,
    "reflection": BIRD_REFLECTION_PROMPT,
    "query_planning": BIRD_QUERY_PLANNING_PROMPT,
    "sql_writing": BIRD_SQL_WRITING_PROMPT,
    "column_disambiguation": BIRD_COLUMN_DISAMBIGUATION_PROMPT,
}

_SPIDER_PROMPTS = {
    "sql_generation": SPIDER_SQL_GENERATION_PROMPT,
    "sql_revision": SPIDER_SQL_REVISION_PROMPT,
    "schema_retrieval": SPIDER_SCHEMA_RETRIEVAL_PROMPT,
    "sql_validation": SPIDER_SQL_VALIDATOR_PROMPT,
    "sql_analysis": SPIDER_SQL_ANALYSIS_PROMPT,
    "reflection": SPIDER_REFLECTION_PROMPT,
    "query_planning": SPIDER_QUERY_PLANNING_PROMPT,
    "sql_writing": SPIDER_SQL_WRITING_PROMPT,
    "column_disambiguation": SPIDER_COLUMN_DISAMBIGUATION_PROMPT,
}

_DBQA_PROMPTS = {
    "sql_generation": DBQA_SQL_GENERATION_PROMPT,
    "sql_revision": DBQA_SQL_REVISION_PROMPT,
    "schema_retrieval": DBQA_SCHEMA_RETRIEVAL_PROMPT,
    "sql_validation": DBQA_SQL_VALIDATOR_PROMPT,
    "sql_analysis": DBQA_SQL_ANALYSIS_PROMPT,
    "reflection": DBQA_REFLECTION_PROMPT,
    "query_planning": DBQA_QUERY_PLANNING_PROMPT,
    "sql_writing": DBQA_SQL_WRITING_PROMPT,
    "column_disambiguation": DBQA_COLUMN_DISAMBIGUATION_PROMPT,
}

_DEFAULT_PROMPTS = _BIRD_PROMPTS
_EVOLUTION_PROMPT_NAMES = {"sql_generation", "sql_revision", "schema_retrieval"}

_DATASET_PROMPTS_MAP = {
    "dbqa": _DBQA_PROMPTS,
    "spider_dev": _SPIDER_PROMPTS,
    "spider_test": _SPIDER_PROMPTS,
}


def set_evolution_prompts_dir(prompts_dir: str | Path | None) -> None:
    global _EVOLUTION_PROMPTS_DIR
    if prompts_dir is None:
        _EVOLUTION_PROMPTS_DIR = None
    else:
        _EVOLUTION_PROMPTS_DIR = Path(prompts_dir)


def get_evolution_prompts_dir() -> Path | None:
    return _EVOLUTION_PROMPTS_DIR


def is_spider_dataset(dataset_key: str | None) -> bool:
    return dataset_key in (DATASET_SPIDER_DEV, DATASET_SPIDER_TEST)


def is_dbqa_dataset(dataset_key: str | None) -> bool:
    return dataset_key == DATASET_DBQA


def get_prompt(prompt_name: str, dataset_key: str | None = None) -> str:
    """Resolve a prompt template by dataset (and optional evolution override)."""
    if _EVOLUTION_PROMPTS_DIR is not None and prompt_name in _EVOLUTION_PROMPT_NAMES:
        txt_path = _EVOLUTION_PROMPTS_DIR / f"{prompt_name}.txt"
        if txt_path.exists():
            return txt_path.read_text(encoding="utf-8")

    if dataset_key and dataset_key in _DATASET_PROMPTS_MAP:
        prompt = _DATASET_PROMPTS_MAP[dataset_key].get(prompt_name)
        if prompt is not None:
            return prompt

    return _DEFAULT_PROMPTS[prompt_name]


def get_dataset_rules_snippet(dataset_key: str | None = None) -> str:
    """Dataset-specific rule snippets injected into dynamically built prompts."""
    if is_dbqa_dataset(dataset_key):
        return """## DBQA-Specific SQL Rules
- Before adding a JOIN, check if a single table already has all needed columns.
- "Most number of X" means highest COUNT, NOT MAX value.
- Match aggregation level to question's entity. "How many X" about a specific entity → read value directly, NOT SUM.
- DISTINCT when listing entities from one-to-many JOIN. Do NOT add DISTINCT when no JOIN duplicates possible.
- "Rank" → RANK() OVER (ORDER BY ...), NOT just ORDER BY.
- Columns marked ⛔ are BANNED — use the suggested alternative.
- Do NOT add redundant filters already implied by column names.
- Compound superlative → nested subqueries or HAVING, NOT multi-column ORDER BY.
"""
    if is_spider_dataset(dataset_key):
        return """## Spider-Specific SQL Rules
- Always use COUNT(*) for row counting, never COUNT(column_name).
- Do NOT use AS aliases in SELECT clause.
- Prefer NOT IN subquery over LEFT JOIN + IS NULL.
- Prefer INTERSECT/EXCEPT over self-JOIN for set operations.
- Do NOT add unnecessary WHERE col IS NOT NULL.
"""
    return ""
