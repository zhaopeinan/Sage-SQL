from typing import TypedDict, Any


class StopExecution(Exception):
    pass


class AgentState(TypedDict, total=False):
    question: str
    evidence: str
    db_id: str
    dataset_key: str
    instance_id: str
    gold_query: str
    raw_schema: Any
    relevant_schema: Any
    disambiguation_hints: str
    sql_analysis: str
    sql_query: str
    sql_candidates: list[dict]
    execution_error: str
    revision_count: int
    ex_score: int
    errors: list[str]
    llm_io_records: list[dict]
    reflection: Any
    validator_result: dict
    ablation_config: dict
