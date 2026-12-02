"""BIRD 数据集专用 reflection prompt。"""

BIRD_REFLECTION_PROMPT = """You are an expert SQL error analyst. A NL2SQL pipeline has produced an incorrect SQL query (EX=0). Your task is to analyze the error by comparing the predicted and gold SQL execution results, reviewing each pipeline step's LLM input/output, and providing a detailed diagnosis.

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
   - Wrong table selection (missing or extra tables)
   - Wrong column selection (missing or extra columns)
   - Wrong JOIN conditions
   - Wrong WHERE conditions (wrong values, wrong operators, missing conditions)
   - Wrong aggregation (GROUP BY, HAVING, COUNT vs SUM, etc.)
   - Wrong handling of NULL values
   - Type mismatch (e.g., string '9' vs integer 9)

3. **Root Cause Analysis**: Trace back through the pipeline steps to identify WHERE the error was introduced:
   - **Schema Linking Error**: Did the schema linking step miss critical tables/columns or include wrong ones? Did it provide incorrect JOIN paths?
   - **SQL Generation Error**: Did the SQL generation step make mistakes even with correct schema information? (wrong logic, wrong value mapping, etc.)
   - **Revision Failure**: If there was a revision, did it fail to fix the original error or introduce new ones?

4. **Proposed Solution**: What specific change would fix the predicted SQL?

## Output Format
Output a JSON object with the following structure:
```json
{{
  "error_category": "schema_linking | sql_generation | sql_revision | value_mapping | join_error | aggregation_error | other",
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
