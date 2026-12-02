from langgraph.graph import StateGraph, START, END

from SlideSQL.agents.schema_retriever import schema_retriever_node
from SlideSQL.agents.column_disambiguator import column_disambiguator_node
from SlideSQL.agents.sql_generator import sql_generator_node
from SlideSQL.agents.sql_postprocessor import sql_postprocessor_node
from SlideSQL.agents.column_order_checker import column_order_checker_node
from SlideSQL.agents.sql_executor import sql_executor_node
from SlideSQL.agents.ex_evaluator import ex_evaluator_node
from SlideSQL.agents.reflection import reflection_node
from SlideSQL.agents.state import AgentState
from SlideSQL.config.dataset_config import DATASET_SPIDER2_LITE, get_spider2_db_type


def _should_revise(state: AgentState) -> str:
    if state.get("execution_error"):
        return "sql_generator"
    return "ex_evaluator"


def _should_reflect(state: AgentState) -> str:
    dataset_key = state.get("dataset_key", "")
    instance_id = state.get("instance_id", "")
    if dataset_key == DATASET_SPIDER2_LITE and instance_id:
        db_type = get_spider2_db_type(instance_id)
        if db_type in ("bigquery", "snowflake"):
            return END
    if state.get("ex_score", 0) == 0:
        return "reflection"
    return END


def build_graph() -> StateGraph:
    graph = StateGraph(AgentState)

    graph.add_node("schema_retriever", schema_retriever_node)
    graph.add_node("column_disambiguator", column_disambiguator_node)
    graph.add_node("sql_generator", sql_generator_node)
    graph.add_node("sql_postprocessor", sql_postprocessor_node)
    graph.add_node("column_order_checker", column_order_checker_node)
    graph.add_node("sql_executor", sql_executor_node)
    graph.add_node("ex_evaluator", ex_evaluator_node)
    graph.add_node("reflection", reflection_node)

    graph.add_edge(START, "schema_retriever")
    graph.add_edge("schema_retriever", "column_disambiguator")
    graph.add_edge("column_disambiguator", "sql_generator")
    graph.add_edge("sql_generator", "sql_postprocessor")
    graph.add_edge("sql_postprocessor", "column_order_checker")
    graph.add_edge("column_order_checker", "sql_executor")
    graph.add_edge("sql_executor", "ex_evaluator")
    graph.add_conditional_edges("sql_executor", _should_revise)
    graph.add_conditional_edges("ex_evaluator", _should_reflect)
    graph.add_edge("reflection", END)

    return graph.compile()
