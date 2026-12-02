"""DBQA 数据集专用 reflection prompt。

与 BIRD 默认的核心差异：
1. 关注 DBQA 特有的错误模式：聚合级别不匹配、DISTINCT 误用、不必要 JOIN
2. 关注 ⛔ 列禁用
3. 关注冗余过滤器
4. 关注 RANK() vs ORDER BY
5. 关注复合最高级逻辑
"""

DBQA_REFLECTION_PROMPT = """You are an expert SQL error analyst. A NL2SQL pipeline has produced an incorrect SQL query (EX=0). Your task is to analyze the error by comparing the predicted and gold SQL execution results, reviewing each pipeline step's LLM input/output, and providing a detailed diagnosis.

## User Question
{question}

## External Evidence
{evidence}

## Database
{db_id}

## Predicted SQL
{pred_sql}

## Gold SQL
{gold_sql}

## Predicted SQL Execution Result
{pred_result}

## Gold SQL Execution Result
{gold_result}

## Pipeline Step-by-Step LLM I/O
{llm_io_text}

## Analysis Instructions
Analyze the error systematically:

1. **Result Comparison**: Compare the predicted and gold execution results. What are the differences? (row count, values, column names, etc.)

2. **SQL Comparison**: Compare the predicted SQL with the gold SQL. Identify specific differences:
   - Wrong table selection (missing or extra tables, unnecessary JOINs when a single table suffices)
   - Wrong column selection (missing or extra columns, using ⛔-banned columns instead of alternatives)
   - Wrong JOIN conditions or JOIN type (INNER JOIN vs LEFT JOIN)
   - Wrong WHERE conditions (wrong values, wrong operators, missing conditions, redundant filters)
   - Wrong aggregation level (SUM/COUNT when should read value directly, MAX when should use COUNT)
   - Wrong DISTINCT usage (missing DISTINCT after one-to-many JOIN, or unnecessary DISTINCT)
   - Missing GROUP BY when aggregation is needed
   - Wrong handling of NULL values
   - Type mismatch (e.g., string '9' vs integer 9)
   - "Rank" treated as ORDER BY instead of RANK() window function
   - Compound superlative using multi-column ORDER BY instead of nested subqueries

3. **Root Cause Analysis**: Trace back through the pipeline steps to identify WHERE the error was introduced:
   - **Schema Linking Error**: Did the schema linking step miss critical tables/columns or include wrong ones? Did it add unnecessary JOINs when a single table already had all needed columns? Did it provide incorrect JOIN paths?
   - **SQL Generation Error**: Did the SQL generation step make mistakes even with correct schema information? (wrong logic, wrong value mapping, wrong aggregation level, etc.)
   - **Revision Failure**: If there was a revision, did it fail to fix the original error or introduce new ones?

4. **Proposed Solution**: What specific change would fix the predicted SQL?

## Output Format
Output a JSON object with the following structure:
```json
{{
  "error_category": "schema_linking | sql_generation | sql_revision | value_mapping | join_error | aggregation_error | distinct_error | filter_error | rank_error | compound_logic_error | other",
  "error_severity": "critical | major | minor",
  "result_diff_summary": "Brief description of how the results differ",
  "sql_diff_details": "Specific differences between predicted and gold SQL",
  "root_cause_step": "schema_linking | sql_generation | sql_revision",
  "root_cause_detail": "Detailed explanation of what went wrong in that step",
  "proposed_fix": "Description of the fix needed",
  "fixed_sql": "The corrected SQL query (if applicable)"
}}
```
"""
