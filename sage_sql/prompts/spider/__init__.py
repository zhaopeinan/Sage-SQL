"""Spider 数据集专用 prompt 模块。"""

from sage_sql.prompts.spider.sql_generation import (
    SPIDER_SQL_GENERATION_PROMPT,
    SPIDER_SQL_REVISION_PROMPT,
)
from sage_sql.prompts.spider.schema_retrieval import SPIDER_SCHEMA_RETRIEVAL_PROMPT
from sage_sql.prompts.spider.sql_validation import SPIDER_SQL_VALIDATOR_PROMPT
from sage_sql.prompts.spider.sql_analysis import SPIDER_SQL_ANALYSIS_PROMPT
from sage_sql.prompts.spider.reflection import SPIDER_REFLECTION_PROMPT
from sage_sql.prompts.spider.query_planning import SPIDER_QUERY_PLANNING_PROMPT
from sage_sql.prompts.spider.sql_writing import SPIDER_SQL_WRITING_PROMPT
from sage_sql.prompts.spider.column_disambiguation import SPIDER_COLUMN_DISAMBIGUATION_PROMPT

__all__ = [
    "SPIDER_SQL_GENERATION_PROMPT",
    "SPIDER_SQL_REVISION_PROMPT",
    "SPIDER_SCHEMA_RETRIEVAL_PROMPT",
    "SPIDER_SQL_VALIDATOR_PROMPT",
    "SPIDER_SQL_ANALYSIS_PROMPT",
    "SPIDER_REFLECTION_PROMPT",
    "SPIDER_QUERY_PLANNING_PROMPT",
    "SPIDER_SQL_WRITING_PROMPT",
    "SPIDER_COLUMN_DISAMBIGUATION_PROMPT",
]
