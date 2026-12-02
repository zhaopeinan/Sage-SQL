import json
import logging
import sqlite3
from pathlib import Path

from SlideSQL.agents.state import AgentState, StopExecution
from SlideSQL.config.dataset_config import (
    DATASET_SPIDER2_LITE,
    get_db_sqlite_path,
    get_runtime_dataset,
    get_spider2_db_type,
)
from SlideSQL.stop_event import should_stop

logger = logging.getLogger(__name__)

MAX_REVISIONS = 6

# Optional Snowflake credentials for experimental dialects (not used by the paper benchmarks).
import os as _os

SF_CRED_PATH = Path(
    _os.getenv(
        "SLIDESQL_SNOWFLAKE_CREDENTIAL",
        str(Path(__file__).resolve().parents[2] / "benchmark" / "spider2_data" / "snowflake_credential.json"),
    )
)


def _get_sf_schema_for_db(db_id: str) -> str | None:
    from SlideSQL.config.dataset_config import get_ddl_json_path, DATASET_SPIDER2_LITE
    ddl_path = get_ddl_json_path(db_id, DATASET_SPIDER2_LITE)
    if not ddl_path.exists():
        alt_path = ddl_path.parent / f"sf_{db_id}.json"
        if alt_path.exists():
            ddl_path = alt_path
        else:
            return None
    try:
        with open(ddl_path) as f:
            ddl_data = json.load(f)
        for tinfo in ddl_data.get("tables", {}).values():
            if isinstance(tinfo, dict) and tinfo.get("proj_dataset"):
                return tinfo["proj_dataset"]
    except Exception:
        pass
    return None


def _execute_snowflake_sql(sql: str, db_id: str) -> tuple[list[tuple], list[str]] | str:
    from SlideSQL.agents.sql_postprocessor import _snowflake_quote_identifiers, _snowflake_qualified_table_names
    sql = _snowflake_quote_identifiers(sql, db_id)
    sql = _snowflake_qualified_table_names(sql, db_id)

    try:
        import snowflake.connector
    except ImportError:
        return "Snowflake connector not installed"

    if not SF_CRED_PATH.exists():
        return f"Snowflake credential not found: {SF_CRED_PATH}"

    with SF_CRED_PATH.open() as f:
        cred = json.load(f)

    try:
        conn = snowflake.connector.connect(
            user=cred["user"],
            password=cred["password"],
            account=cred["account"],
            role=cred["role"],
            warehouse=cred["warehouse"],
        )
        cur = conn.cursor()
        schema_info = _get_sf_schema_for_db(db_id)
        if schema_info and "." in schema_info:
            db_name, schema_name = schema_info.split(".", 1)
            cur.execute(f'USE DATABASE "{db_name}"')
            cur.execute(f'USE SCHEMA "{schema_name}"')
        else:
            cur.execute(f'USE DATABASE "{db_id}"')
        cur.execute(sql)
        rows = cur.fetchall()
        columns = [desc[0] for desc in cur.description] if cur.description else []
        conn.close()
        return rows, columns
    except Exception as e:
        try:
            conn.close()
        except Exception:
            pass
        return str(e)


def _enhance_error_with_schema_hints(error_msg: str, db_path) -> str:
    if "no such column" not in error_msg.lower() and "no such table" not in error_msg.lower():
        return error_msg

    try:
        conn = sqlite3.connect(str(db_path))
        cursor = conn.cursor()
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
        tables = [row[0] for row in cursor.fetchall()]

        if "no such column" in error_msg.lower():
            bad_col = error_msg.split("no such column")[-1].strip().split(":")[-1].strip()
            dot_parts = bad_col.split(".")
            col_part = dot_parts[-1] if len(dot_parts) >= 2 else bad_col

            suggestions = []
            for t in tables:
                try:
                    cursor.execute(f"PRAGMA table_info([{t}])")
                    cols = [row[1] for row in cursor.fetchall()]
                    exact = [c for c in cols if c.lower() == col_part.lower()]
                    fuzzy = [c for c in cols if c.lower() != col_part.lower() and (
                        col_part.lower() in c.lower() or c.lower() in col_part.lower())]
                    if exact:
                        for c in exact:
                            suggestions.append(f"{t}.{c}")
                    elif fuzzy:
                        for c in fuzzy[:3]:
                            suggestions.append(f"{t}.{c}")
                except Exception:
                    pass

            conn.close()

            if suggestions:
                hint = f" [HINT: Column '{bad_col}' does not exist. Similar columns in schema: {', '.join(suggestions[:8])}. If none match, the column must be COMPUTED from existing columns using CASE WHEN, aggregation, strftime, or arithmetic.]"
                return error_msg + hint

        elif "no such table" in error_msg.lower():
            bad_table = error_msg.split("no such table")[-1].strip().split(":")[-1].strip()
            fuzzy = [t for t in tables if bad_table.lower() in t.lower() or t.lower() in bad_table.lower()]

            conn.close()

            if fuzzy:
                hint = f" [HINT: Table '{bad_table}' does not exist. Similar tables in schema: {', '.join(fuzzy[:5])}]"
                return error_msg + hint

    except Exception:
        pass

    return error_msg


def sql_executor_node(state: AgentState) -> dict:
    if should_stop():
        raise StopExecution()

    sql = state.get("sql_query", "")
    db_id = state.get("db_id", "")
    revision_count = state.get("revision_count", 0)
    instance_id = state.get("instance_id", "")

    dataset_key = get_runtime_dataset()
    if dataset_key == DATASET_SPIDER2_LITE and instance_id:
        db_type = get_spider2_db_type(instance_id)
        if db_type == "snowflake":
            logger.info("Executing SQL on Snowflake (%s) ...", db_id)
            logger.info("  SQL: %s", sql)
            result = _execute_snowflake_sql(sql, db_id)
            if isinstance(result, str):
                error_msg = result
                logger.warning("  -> SNOWFLAKE ERROR: %s", error_msg)
                if revision_count >= MAX_REVISIONS:
                    logger.warning("  -> Max revisions (%d) reached, stopping", MAX_REVISIONS)
                    return {"sql_query": sql, "execution_error": ""}
                return {"sql_query": sql, "execution_error": f"[Snowflake] {error_msg}", "revision_count": revision_count + 1}
            rows, columns = result
            preview_rows = rows[:5]
            result_str = f"Columns: {columns}\nRows ({len(rows)} total): {preview_rows}"
            logger.info("  -> SNOWFLAKE SUCCESS: %d rows returned", len(rows))
            logger.info("  -> %s", result_str[:200])
            return {"sql_query": sql, "execution_error": ""}
        if db_type == "bigquery":
            logger.info("Skipping SQL execution on %s (%s database is remote)", db_id, db_type)
            return {"sql_query": sql, "execution_error": ""}

    db_path = get_db_sqlite_path(db_id)
    if not db_path.exists():
        error_msg = f"Database file not found: {db_path}"
        logger.error(error_msg)
        if dataset_key == DATASET_SPIDER2_LITE:
            logger.info("Treating as remote DB (no local SQLite), skipping execution")
            return {"sql_query": sql, "execution_error": ""}
        return {"execution_error": error_msg}

    logger.info("Executing SQL on %s ...", db_id)
    logger.info("  SQL: %s", sql)

    try:
        conn = sqlite3.connect(str(db_path))
        cursor = conn.cursor()
        cursor.execute(sql)
        rows = cursor.fetchall()
        columns = [desc[0] for desc in cursor.description] if cursor.description else []
        conn.close()

        preview_rows = rows[:5]
        result_str = f"Columns: {columns}\nRows ({len(rows)} total): {preview_rows}"
        logger.info("  -> SUCCESS: %d rows returned", len(rows))
        logger.info("  -> %s", result_str[:200])

        return {"sql_query": sql, "execution_error": ""}

    except Exception as e:
        error_msg = str(e)
        logger.warning("  -> EXECUTION ERROR: %s", error_msg)

        error_msg = _enhance_error_with_schema_hints(error_msg, db_path)

        if revision_count >= MAX_REVISIONS:
            logger.warning("  -> Max revisions (%d) reached, stopping", MAX_REVISIONS)
            return {"sql_query": sql, "execution_error": ""}

        return {"sql_query": sql, "execution_error": error_msg, "revision_count": revision_count + 1}
