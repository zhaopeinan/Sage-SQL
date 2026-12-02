"""DBQA 数据集专用 prompt 模块。

与 BIRD 默认 prompt 的核心差异：
1. DBQA 数据库 schema 来自 CSV 导入，表名/列名可能包含空格或特殊字符
2. 进化分析发现的主要错误模式：
   - wrong_result (44%): 聚合级别不匹配、列语义误选、不必要的 JOIN
   - missing_distinct (16%) / extra_distinct (15%): DISTINCT 使用时机错误
   - missing_join (11%) / extra_join (6%): JOIN 策略错误（不必要 JOIN、遗漏 JOIN）
   - 聚合函数选择错误 (8%): SUM/COUNT 误用、"most number of" 不等于 MAX
   - missing_group_by (6%): 缺少 GROUP BY
3. 强化单表优先策略：JOIN 前检查单表是否已有全部所需列
4. 强化 DISTINCT 双向规则：何时该加、何时不该加
5. 强化聚合级别匹配：直接读值 vs SUM/COUNT 的区分
6. RANK() 窗口函数规则：rank 不等于 ORDER BY
7. ⛔ 列禁用严格执行
8. 冗余过滤器避免
9. 复合最高级 → 嵌套子查询
"""

from SlideSQL.prompts.dbqa.sql_generation import (
    DBQA_SQL_GENERATION_PROMPT,
    DBQA_SQL_REVISION_PROMPT,
)
from SlideSQL.prompts.dbqa.schema_retrieval import DBQA_SCHEMA_RETRIEVAL_PROMPT
from SlideSQL.prompts.dbqa.sql_validation import DBQA_SQL_VALIDATOR_PROMPT
from SlideSQL.prompts.dbqa.sql_analysis import DBQA_SQL_ANALYSIS_PROMPT
from SlideSQL.prompts.dbqa.reflection import DBQA_REFLECTION_PROMPT
from SlideSQL.prompts.dbqa.query_planning import DBQA_QUERY_PLANNING_PROMPT
from SlideSQL.prompts.dbqa.sql_writing import DBQA_SQL_WRITING_PROMPT
from SlideSQL.prompts.dbqa.column_disambiguation import DBQA_COLUMN_DISAMBIGUATION_PROMPT

__all__ = [
    "DBQA_SQL_GENERATION_PROMPT",
    "DBQA_SQL_REVISION_PROMPT",
    "DBQA_SCHEMA_RETRIEVAL_PROMPT",
    "DBQA_SQL_VALIDATOR_PROMPT",
    "DBQA_SQL_ANALYSIS_PROMPT",
    "DBQA_REFLECTION_PROMPT",
    "DBQA_QUERY_PLANNING_PROMPT",
    "DBQA_SQL_WRITING_PROMPT",
    "DBQA_COLUMN_DISAMBIGUATION_PROMPT",
]
