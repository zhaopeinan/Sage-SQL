"""Spider 数据集专用 reflection prompt。

与 Bird 的核心差异：
1. Spider 评估器使用 AST 级别比较，需要特别关注 val_unit 映射差异
2. Spider 没有 evidence 字段
3. Spider gold 常用 NOT IN/EXCEPT/INTERSECT/UNION
4. 预聚合列不能再聚合
5. 避免不必要 JOIN → 但聚合跨表时必须 JOIN
6. GROUP BY 应与 SELECT 非聚合列一致
7. JOIN + SELECT 非聚合列时需 DISTINCT
8. 几乎不用 LEFT JOIN
"""

SPIDER_REFLECTION_PROMPT = """You are an expert SQL error analyst. A NL2SQL pipeline has produced an incorrect SQL query (EX=0). Your task is to analyze the error by comparing the predicted and gold SQL execution results, reviewing each pipeline step's LLM input/output, and providing a detailed diagnosis.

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

1. **Result Comparison**: Compare the predicted and gold execution results.

2. **SQL Comparison**: Compare the predicted SQL with the gold SQL. Identify specific differences:
   - Wrong table selection (missing or extra tables)
   - Wrong column selection or wrong column semantics ("song name" → song_name not Name)
   - **Unnecessary JOINs**: JOINing when a subquery would suffice, or when columns are already in the current table, or when a `redundant_with:` column already provides the data. BUT also check for **Missing JOINs**: when the query needs to COUNT/GROUP BY across tables but avoids the JOIN.
   - **Missing DISTINCT**: When JOINing and SELECTing non-aggregate columns without DISTINCT, or when question says "different"/"distinct", or when single-table query with potential duplicates
   - Wrong JOIN type (LEFT JOIN instead of INNER JOIN or subquery)
   - Wrong GROUP BY column (GROUP BY should match the non-aggregate columns in SELECT)
   - Pre-aggregated columns re-aggregated (e.g., AVG(Average) instead of just Average)
   - COUNT(column) instead of COUNT(*)
   - AS aliases in SELECT
   - NOT IN vs EXCEPT mismatch: gold uses EXCEPT for conditional exclusion (exclusion with a condition on the related table), NOT IN for simple existence-based exclusion
   - OR vs INTERSECT (OR = union, INTERSECT = intersection)
   - OR vs UNION for different conditions/JOINs
   - LEFT JOIN IS NULL (gold never uses this)
   - Unnecessary CAST, LIKE instead of =
   - Wrong handling of NULL values

3. **Root Cause Analysis**: Trace back through the pipeline steps to identify WHERE the error was introduced.

4. **Proposed Solution**: What specific change would fix the predicted SQL?

## Output Format
Output a JSON object with the following structure:
```json
{{
  "error_category": "schema_linking | sql_generation | sql_revision | value_mapping | join_error | aggregation_error | pre_aggregated_column | join_type_error | missing_distinct | unnecessary_join | set_operation_error | group_by_error | spider_eval_strictness | other",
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
