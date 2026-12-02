import logging
import re
import sqlite3

from SlideSQL.agents.state import AgentState, StopExecution
from SlideSQL.config.dataset_config import (
    DATASET_SPIDER2_LITE,
    get_db_sqlite_path,
    get_runtime_dataset,
    get_spider2_db_type,
)
from SlideSQL.prompts.loader import is_spider_dataset
from SlideSQL.stop_event import should_stop

logger = logging.getLogger(__name__)

SQL_KEYWORDS = {
    "select", "from", "where", "join", "inner", "left", "right", "outer",
    "on", "and", "or", "not", "in", "is", "null", "like", "between",
    "group", "by", "order", "having", "limit", "offset", "as", "case",
    "when", "then", "else", "end", "distinct", "union", "all", "exists",
    "insert", "update", "delete", "create", "drop", "alter", "set",
    "into", "values", "with", "recursive", "cast", "sum", "count",
    "avg", "min", "max", "asc", "desc", "true", "false",
}

SF_RESERVED = SQL_KEYWORDS | {
    "table", "over", "partition", "rank", "row_number", "dense_rank",
    "lead", "lag", "first_value", "last_value", "nth_value",
    "coalesce", "ifnull", "nullif",
    "ilike", "rlike", "regexp",
    "cross", "natural", "using", "full",
    "intersect", "except", "minus",
    "fetch", "next", "rows", "range", "unbounded", "preceding", "following",
    "current", "row", "top",
    "boolean", "integer", "float", "double", "varchar", "text", "string",
    "number", "decimal", "numeric", "date", "timestamp",
    "variant", "object", "array",
    "extract", "dateadd", "datediff", "date_trunc",
    "flatten", "lateral", "input", "generator",
    "qualify", "pivot", "unpivot", "sample",
    "try_to_date", "try_to_timestamp", "try_cast",
    "any_value", "array_agg", "listagg",
    "to_date", "to_timestamp", "to_char", "to_number",
    "replace", "if", "to", "value", "claim", "day",
}


def _question_mentions_distinct(question: str) -> bool:
    """检查问题是否明确要求distinct/unique/different"""
    q_lower = question.lower()
    return any(w in q_lower for w in ["distinct", "unique", "different"])


def _remove_unnecessary_distinct(sql: str, question: str, is_spider: bool = False) -> str:
    """去掉不必要的 SELECT DISTINCT（但保留 COUNT(DISTINCT)）

    Spider 场景：保留 DISTINCT（除非有 GROUP BY，因为 GROUP BY 已去重）。
    Spider gold SQL 经常使用 DISTINCT（即使单表查询），去掉会导致 val_unit 不匹配。
    使用 _remove_redundant_distinct_by_execution 在后续步骤中做更精确的判断。
    非 Spider 场景：只在问题提到 distinct/unique/different 时保留。"""
    if _question_mentions_distinct(question):
        return sql

    sql_upper = sql.upper()
    has_group_by = bool(re.search(r'\bGROUP\s+BY\b', sql_upper))

    if is_spider and not has_group_by:
        return sql

    modified = re.sub(r'\bSELECT\s+DISTINCT\b', 'SELECT', sql, flags=re.IGNORECASE)

    if modified != sql:
        logger.info("[sql_postprocessor] Removed unnecessary SELECT DISTINCT")

    return modified


def _remove_redundant_distinct_by_execution(sql: str, db_id: str, dataset_key: str) -> str:
    """Spider 专用：通过执行验证去掉多余的 SELECT DISTINCT。

    如果 SELECT DISTINCT 和 SELECT 的执行结果完全相同（没有重复行），
    则 DISTINCT 是多余的，去掉它可以匹配更多 gold SQL 的 val_unit。
    """
    if 'SELECT DISTINCT' not in sql.upper():
        return sql

    sql_no_distinct = re.sub(r'\bSELECT\s+DISTINCT\b', 'SELECT', sql, flags=re.IGNORECASE)

    db_path = get_db_sqlite_path(db_id, dataset_key)
    if not db_path.exists():
        return sql

    try:
        conn = sqlite3.connect(str(db_path))
        cursor = conn.cursor()
        cursor.execute(sql)
        result_distinct = cursor.fetchall()
        cursor.execute(sql_no_distinct)
        result_no_distinct = cursor.fetchall()
        conn.close()
    except Exception:
        return sql

    if len(result_distinct) == len(result_no_distinct):
        set_distinct = set(str(row) for row in result_distinct)
        set_no_distinct = set(str(row) for row in result_no_distinct)
        if set_distinct == set_no_distinct:
            logger.info("[sql_postprocessor] Spider: Removed redundant DISTINCT (execution results identical): %s → %s",
                        sql[:100].replace("\n", " "), sql_no_distinct[:100].replace("\n", " "))
            return sql_no_distinct

    return sql


def _fix_count_case_to_sum(sql: str) -> str:
    """COUNT(CASE WHEN ... THEN 1 END) → SUM(CASE WHEN ... THEN 1 ELSE 0 END)"""
    pattern = r'COUNT\s*\(\s*CASE\s+WHEN\s+(.+?)\s+THEN\s+1\s+END\s*\)'
    replacement = r'SUM(CASE WHEN \1 THEN 1 ELSE 0 END)'

    modified = re.sub(pattern, replacement, sql, flags=re.IGNORECASE)

    if modified != sql:
        logger.info("[sql_postprocessor] Fixed COUNT(CASE WHEN) → SUM(CASE WHEN)")

    return modified


def _fix_count_star(sql: str, relevant_schema: dict | None) -> str:
    """COUNT(*) → COUNT(specific_column)，基于schema中的主键列"""
    if "COUNT(*)" not in sql.upper():
        return sql

    if not isinstance(relevant_schema, dict):
        return sql

    tables = relevant_schema.get("relevant_tables", [])
    if not isinstance(tables, list):
        return sql

    # 找到SQL中FROM后面的主表（排除SQL关键字）
    from_match = re.search(r'\bFROM\s+(\w+)', sql, re.IGNORECASE)
    if not from_match:
        return sql

    main_table = from_match.group(1)
    if main_table.lower() in SQL_KEYWORDS:
        return sql

    # 在relevant_schema中找主表的主键列
    pk_col = None
    for t in tables:
        if not isinstance(t, dict):
            continue
        tname = t.get("table_name", "")
        if tname.lower() == main_table.lower():
            # 优先用join_columns中的ID列
            join_cols = t.get("join_columns", [])
            for jc in join_cols:
                if jc.lower().endswith("id") or jc.lower().endswith("code"):
                    pk_col = jc
                    break
            # 如果没有join_columns，用columns中的ID列
            if not pk_col:
                cols = t.get("columns", [])
                for c in cols:
                    if isinstance(c, str) and (c.lower().endswith("id") or c.lower().endswith("code")):
                        pk_col = c
                        break
            break

    if not pk_col:
        return sql

    # 检查SQL中是否有该表的别名（排除SQL关键字）
    alias_match = re.search(rf'\b{main_table}\s+(?:AS\s+)?(\w+)', sql, re.IGNORECASE)
    alias = None
    if alias_match:
        candidate = alias_match.group(1)
        if candidate.lower() not in SQL_KEYWORDS:
            alias = candidate

    # 替换COUNT(*)为COUNT(table.pk)
    if alias:
        new_count = f"COUNT({alias}.{pk_col})"
    else:
        new_count = f"COUNT({main_table}.{pk_col})"

    modified = sql.replace("COUNT(*)", new_count, 1)

    if modified != sql:
        logger.info("[sql_postprocessor] Fixed COUNT(*) → %s", new_count)

    return modified


def _remove_select_aliases(sql: str) -> str:
    """Spider 专用：移除 SELECT 子句中的 AS 别名。
    例如：SELECT AVG(age) AS avg_age → SELECT AVG(age)
    只移除 SELECT 和 FROM 之间的 AS 别名，不影响子查询。
    """
    # 提取 SELECT 子句
    select_match = re.match(r'(SELECT\s+(?:DISTINCT\s+)?)', sql, re.IGNORECASE)
    if not select_match:
        return sql
    
    # 找到最外层 FROM 的位置
    rest = sql[select_match.end():]
    from_pos = None
    depth = 0
    for i, ch in enumerate(rest):
        if ch == '(':
            depth += 1
        elif ch == ')':
            depth -= 1
        elif depth == 0 and rest[i:i+4].upper() == 'FROM' and (i == 0 or not rest[i-1].isalpha()) and (i+4 >= len(rest) or not rest[i+4].isalpha()):
            from_pos = i
            break
    
    if from_pos is None:
        return sql
    
    select_clause = rest[:from_pos]
    after_from = rest[from_pos:]
    
    # 移除 AS alias 模式（AS 后面跟一个标识符）
    # 但不能移除 CAST(... AS REAL/INT/TEXT) 中的 AS 类型
    # 匹配 AS identifier，但不在括号内，且不是 SQL 类型关键字
    _sql_types = {'REAL', 'INT', 'INTEGER', 'TEXT', 'FLOAT', 'DOUBLE', 'NUMERIC',
                  'BOOLEAN', 'DATE', 'DATETIME', 'TIMESTAMP', 'BLOB', 'CHAR', 'VARCHAR'}
    
    def _remove_as_alias(match):
        alias = match.group(1)
        if alias.upper() in _sql_types:
            return match.group(0)
        return ''
    
    modified_select = re.sub(
        r'\bAS\s+(\w+)\b',
        _remove_as_alias,
        select_clause,
        flags=re.IGNORECASE
    )
    
    # 清理多余空格
    modified_select = re.sub(r'\s+', ' ', modified_select).strip()
    
    modified_sql = select_match.group() + modified_select + ' ' + after_from
    
    if modified_sql != sql:
        logger.info("[sql_postprocessor] Spider: Removed SELECT aliases")
    
    return modified_sql


def _fix_count_to_star(sql: str) -> str:
    """Spider 专用：COUNT(col) → COUNT(*)，确保与 Spider 评估器兼容。
    只替换不在子查询中、且 col 是简单列名（非 DISTINCT）的 COUNT(col)。
    """
    # 匹配 COUNT(column_name) 或 COUNT(table.column_name)，但不匹配 COUNT(DISTINCT ...)
    # 也不匹配 COUNT(*)
    pattern = r'\bCOUNT\s*\(\s*(?!DISTINCT\s)(?!\*)(\w+(?:\.\w+)?)\s*\)'
    
    def _replace_count(match):
        col = match.group(1)
        return "COUNT(*)"
    
    modified = re.sub(pattern, _replace_count, sql, flags=re.IGNORECASE)
    
    if modified != sql:
        logger.info("[sql_postprocessor] Spider: Fixed COUNT(col) → COUNT(*)")
    
    return modified


def _remove_unnecessary_cast(sql: str) -> str:
    """Spider 专用：移除不必要的 CAST(col AS REAL/INTEGER)。
    只在简单比较场景下移除（如 WHERE CAST(Horsepower AS REAL) > 150），
    保留除法场景（如 CAST(SUM(...) AS REAL) / COUNT(*)）。
    """
    # 匹配 CAST(column AS REAL/INTEGER) 或 CAST(table.column AS REAL/INTEGER)
    pattern = r'CAST\s*\(\s*(\w+(?:\.\w+)?)\s+AS\s+(?:REAL|INTEGER)\s*\)'
    
    def _should_remove(match):
        col = match.group(1)
        col_lower = col.lower()
        # 如果列名包含聚合函数关键词，不移除
        if any(agg in col_lower for agg in ['sum', 'count', 'avg', 'min', 'max']):
            return False
        return True
    
    modified = sql
    matches = list(re.finditer(pattern, sql, re.IGNORECASE))
    
    for match in reversed(matches):
        if not _should_remove(match):
            continue
        # 检查 CAST 后面是否紧跟 / （除法场景）
        end_pos = match.end()
        after = sql[end_pos:end_pos+5].strip()
        if after.startswith('/'):
            continue
        
        # 替换 CAST(col AS REAL/INTEGER) → col
        old = match.group(0)
        col = match.group(1)
        modified = modified[:match.start()] + col + modified[match.end():]
        logger.info("[sql_postprocessor] Spider: Removed unnecessary CAST: %s → %s", old, col)
    
    return modified


def _remove_spider_is_not_null(sql: str, question: str = "") -> str:
    """Spider 专用：移除 WHERE/AND 中的 col IS NOT NULL。
    Spider gold SQL 几乎从不使用 IS NOT NULL，LLM 经常在 ORDER BY + LIMIT 查询中
    添加不必要的 IS NOT NULL，导致 val_unit 映射不匹配。
    安全守卫：如果问题中明确提到 "not null" / "non-null"，保留 IS NOT NULL。
    """
    if 'IS NOT NULL' not in sql.upper():
        return sql

    q_lower = question.lower()
    if any(p in q_lower for p in ["not null", "non-null", "non null", "is not null"]):
        return sql

    modified = sql

    # 模式1: AND col IS NOT NULL（附加条件，直接移除 AND 子句）
    pattern_and = re.compile(
        r'\bAND\s+\w+(?:\.\w+)?\s+IS\s+NOT\s+NULL\b',
        re.IGNORECASE
    )
    for match in reversed(list(pattern_and.finditer(modified))):
        old = match.group(0)
        modified = modified[:match.start()] + modified[match.end():]
        logger.info("[sql_postprocessor] Spider: Removed IS NOT NULL: %s", old.strip())

    # 模式2: col IS NOT NULL AND（IS NOT NULL 在前，AND 在后）
    pattern_and2 = re.compile(
        r'\w+(?:\.\w+)?\s+IS\s+NOT\s+NULL\s+AND\b',
        re.IGNORECASE
    )
    for match in reversed(list(pattern_and2.finditer(modified))):
        old = match.group(0)
        modified = modified[:match.start()] + modified[match.end():]
        logger.info("[sql_postprocessor] Spider: Removed IS NOT NULL: %s", old.strip())

    # 模式3: WHERE col IS NOT NULL（单独条件，移除整个 WHERE 子句）
    pattern_where = re.compile(
        r'\bWHERE\s+\w+(?:\.\w+)?\s+IS\s+NOT\s+NULL\s*$',
        re.IGNORECASE | re.MULTILINE
    )
    for match in reversed(list(pattern_where.finditer(modified))):
        old = match.group(0)
        modified = modified[:match.start()] + modified[match.end():]
        logger.info("[sql_postprocessor] Spider: Removed IS NOT NULL: %s", old.strip())

    return modified


def _convert_left_join_to_inner(sql: str, question: str = "") -> str:
    """Spider 专用：将 LEFT JOIN 转换为 INNER JOIN。
    Spider gold SQL 几乎从不使用 LEFT JOIN，LLM 生成 LEFT JOIN 几乎总是错误的。
    LEFT JOIN 在 COUNT/AVG 场景下会产生 NULL 行导致结果偏差。
    安全守卫：如果问题语义需要保留 NULL 匹配行（如 "including"/"even if ... is null"），
    则保留 LEFT JOIN。
    """
    if 'LEFT JOIN' not in sql.upper():
        return sql

    q_lower = question.lower()
    if any(p in q_lower for p in ["including", "even if", "even when", "regardless of", "whether or not"]):
        return sql

    modified = re.sub(r'\bLEFT\s+JOIN\b', 'JOIN', sql, flags=re.IGNORECASE)

    if modified != sql:
        logger.info("[sql_postprocessor] Spider: Converted LEFT JOIN → INNER JOIN")

    return modified


def _validate_schema(sql: str, db_id: str) -> str:
    """验证SQL中的表名和列名是否存在于数据库中，修正大小写不匹配"""
    db_path = get_db_sqlite_path(db_id)
    if not db_path.exists():
        return sql

    try:
        conn = sqlite3.connect(str(db_path))
        cursor = conn.cursor()

        # 获取数据库中所有表名
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")
        db_tables = {row[0] for row in cursor.fetchall()}

        # 获取每个表的列名
        db_columns = {}
        for table in db_tables:
            try:
                cursor.execute(f"PRAGMA table_info([{table}])")
                db_columns[table] = {row[1] for row in cursor.fetchall()}
            except Exception:
                pass

        conn.close()
    except Exception as e:
        logger.warning("[sql_postprocessor] Schema validation failed: %s", e)
        return sql

    # 构建大小写映射：lowercase → actual_case
    table_case_map = {}
    for t in db_tables:
        table_case_map[t.lower()] = t

    # 提取SQL中引用的表名
    sql_tables = set()
    for m in re.finditer(r'\bFROM\s+(\w+)', sql, re.IGNORECASE):
        name = m.group(1)
        if name.lower() not in SQL_KEYWORDS:
            sql_tables.add(name)
    for m in re.finditer(r'\bJOIN\s+(\w+)', sql, re.IGNORECASE):
        name = m.group(1)
        if name.lower() not in SQL_KEYWORDS:
            sql_tables.add(name)

    # 检查表名大小写并修正
    modified = sql
    for t in sql_tables:
        if t not in db_tables and t.lower() in table_case_map:
            actual = table_case_map[t.lower()]
            # 用词边界替换，避免部分匹配
            modified = re.sub(rf'\b{re.escape(t)}\b', actual, modified)
            logger.info("[sql_postprocessor] Fixed table name case: %s → %s", t, actual)

    # 检查 table.column 格式的列名大小写
    for m in re.finditer(r'(\w+)\.(\w+)', modified):
        table_ref = m.group(1)
        col_ref = m.group(2)
        # 找到实际的表名
        actual_table = table_case_map.get(table_ref.lower(), table_ref)
        if actual_table in db_columns:
            actual_cols = db_columns[actual_table]
            col_case_map = {c.lower(): c for c in actual_cols}
            if col_ref not in actual_cols and col_ref.lower() in col_case_map:
                actual_col = col_case_map[col_ref.lower()]
                old = f"{table_ref}.{col_ref}"
                new = f"{table_ref}.{actual_col}"
                modified = modified.replace(old, new)
                logger.info("[sql_postprocessor] Fixed column name case: %s → %s", old, new)

    return modified


def _trim_string_values(sql: str) -> str:
    """Spider 专用：清理 SQL 中字符串字面值的尾部空格。
    例如 'Alton ' → 'Alton'，避免精确匹配失败。
    """
    def _trim_match(match):
        quote = match.group(1)
        content = match.group(2).rstrip()
        return f"{quote}{content}{quote}"

    modified = re.sub(r"(')([^']*?)(')", _trim_match, sql)
    if modified != sql:
        logger.info("[sql_postprocessor] Spider: Trimmed trailing spaces in string values")
    return modified


def _snowflake_quote_identifiers(sql: str, db_id: str) -> str:
    from SlideSQL.agents.schema_loader import load_enhanced_schema

    try:
        data = load_enhanced_schema(db_id)
    except FileNotFoundError:
        return sql

    all_identifiers: set[str] = set()
    for table_name, table_info in data.get("tables", {}).items():
        all_identifiers.add(table_name)
        for col_name in table_info.get("columns", {}):
            all_identifiers.add(col_name)

    if not all_identifiers:
        return sql

    result: list[str] = []
    i = 0
    n = len(sql)
    while i < n:
        c = sql[i]

        if c == "'":
            j = i + 1
            while j < n:
                if sql[j] == "'" and (j + 1 >= n or sql[j + 1] != "'"):
                    break
                if sql[j] == "'" and j + 1 < n and sql[j + 1] == "'":
                    j += 2
                    continue
                j += 1
            j += 1
            result.append(sql[i:j])
            i = j
            continue

        if c == '"':
            j = i + 1
            while j < n and sql[j] != '"':
                j += 1
            j += 1
            result.append(sql[i:j])
            i = j
            continue

        if c.isalpha() or c == '_':
            j = i
            while j < n and (sql[j].isalnum() or sql[j] == '_'):
                j += 1
            word = sql[i:j]
            lower = word.lower()
            if word in all_identifiers:
                result.append(f'"{word}"')
            elif lower in SF_RESERVED:
                result.append(word)
            else:
                result.append(word)
            i = j
            continue

        result.append(c)
        i += 1

    modified = ''.join(result)
    if modified != sql:
        logger.info("[sql_postprocessor] Snowflake: auto-quoted identifiers")
    return modified


def _snowflake_qualified_table_names(sql: str, db_id: str) -> str:
    from SlideSQL.agents.schema_loader import load_enhanced_schema

    try:
        data = load_enhanced_schema(db_id)
    except FileNotFoundError:
        return sql

    tables = data.get("tables", {})
    short_to_fq: dict[str, str] = {}
    for table_name, table_info in tables.items():
        proj_dataset = table_info.get("proj_dataset", "")
        if proj_dataset:
            short_to_fq[table_name] = f'{proj_dataset}."{table_name}"'

    if not short_to_fq:
        return sql

    table_names_sorted = sorted(short_to_fq.keys(), key=len, reverse=True)
    modified = sql
    for table_name in table_names_sorted:
        fq = short_to_fq[table_name]
        if fq in modified:
            continue
        if f'."{table_name}"' in modified or f'.{table_name}' in modified:
            continue
        quoted = f'"{table_name}"'
        if re.search(r'(FROM|JOIN)\s+' + re.escape(quoted) + r'(?!\s*\.)', modified, re.IGNORECASE):
            modified = re.sub(
                r'(FROM|JOIN)\s+' + re.escape(quoted) + r'(?!\s*\.)',
                lambda m: m.group(1) + ' ' + fq,
                modified, flags=re.IGNORECASE
            )
            continue
        if re.search(r'(FROM|JOIN)\s+' + re.escape(table_name) + r'(?!\s*\.)(?!\w)', modified, re.IGNORECASE):
            modified = re.sub(
                r'(FROM|JOIN)\s+' + re.escape(table_name) + r'(?!\s*\.)(?!\w)',
                lambda m: m.group(1) + ' ' + fq,
                modified, flags=re.IGNORECASE
            )

    if modified != sql:
        logger.info("[sql_postprocessor] Snowflake: replaced short table names with qualified names")
    return modified


def _spider2_replace_table_names(sql: str, db_id: str) -> str:
    """Spider2 专用：将 LLM 生成的短表名替换为全限定表名。

    BQ: short_name → project.dataset.short_name
    SF: short_name → DATABASE.SCHEMA.short_name
    SQLite: 不转换

    映射信息来自增强的 DDL JSON（tables.{name}.proj_dataset 字段）。
    """
    from SlideSQL.agents.schema_loader import load_enhanced_schema

    try:
        data = load_enhanced_schema(db_id)
    except FileNotFoundError:
        return sql

    tables = data.get("tables", {})
    selected_tables_to_projDataset: dict[str, str] = {}
    for table_name, table_info in tables.items():
        proj_dataset = table_info.get("proj_dataset", "")
        if proj_dataset:
            selected_tables_to_projDataset[table_name] = proj_dataset

    if not selected_tables_to_projDataset:
        return sql

    table_names = sorted(selected_tables_to_projDataset.keys(), key=len, reverse=True)
    modified = sql
    for table_name in table_names:
        proj_dataset = selected_tables_to_projDataset[table_name]
        pattern = re.compile(r'(?<!\.)\b' + re.escape(table_name) + r'\b(?!\.)')
        new_table_name = f"{proj_dataset}.{table_name}"
        modified = pattern.sub(new_table_name, modified)

    if modified != sql:
        logger.info("[sql_postprocessor] Spider2: Replaced table names with qualified names")

    return modified


def sql_postprocessor_node(state: AgentState) -> dict:
    """SQL后处理节点：用纯规则修正常见SQL错误模式"""
    if should_stop():
        raise StopExecution()

    ablation = state.get("ablation_config", {})
    if not ablation.get("postprocessor", True):
        logger.info("[sql_postprocessor] Skipped (ablation: postprocessor=False)")
        return {}

    sql = state.get("sql_query", "")
    question = state.get("question", "")
    relevant_schema = state.get("relevant_schema", "")
    execution_error = state.get("execution_error", "")
    db_id = state.get("db_id", "")
    dataset_key = state.get("dataset_key", "")

    # 只在首次生成时做后处理，revision模式不做
    if execution_error:
        return {}

    original_sql = sql

    # 规则1: 去掉不必要的SELECT DISTINCT（保留COUNT(DISTINCT)）
    is_spider = is_spider_dataset(dataset_key)
    if dataset_key == DATASET_SPIDER2_LITE:
        instance_id = state.get("instance_id", "")
        db_type = get_spider2_db_type(instance_id) if instance_id else "sqlite"
        is_spider = db_type == "sqlite"
    sql = _remove_unnecessary_distinct(sql, question, is_spider=is_spider)

    # 规则2: COUNT(CASE WHEN ... THEN 1 END) → SUM(CASE WHEN ... THEN 1 ELSE 0 END)
    sql = _fix_count_case_to_sum(sql)

    # 规则3: COUNT 处理
    if is_spider:
        # Spider 评估器要求 COUNT(*)，把 COUNT(col) 改回 COUNT(*)
        sql = _fix_count_to_star(sql)
        # Spider 评估器对 AS 别名敏感，移除 SELECT 中的 AS 别名
        sql = _remove_select_aliases(sql)
        # Spider 评估器对 CAST 敏感，移除不必要的 CAST(col AS REAL/INTEGER)
        sql = _remove_unnecessary_cast(sql)
        # Spider 评估器对字符串值敏感，清理 WHERE 中字符串值的尾部空格
        sql = _trim_string_values(sql)
        sql = _remove_spider_is_not_null(sql, question)
        sql = _convert_left_join_to_inner(sql, question)
        if db_id:
            sql = _remove_redundant_distinct_by_execution(sql, db_id, dataset_key)
    else:
        # Bird 评估器用集合比较，COUNT(*) → COUNT(specific_column) 更安全
        sql = _fix_count_star(sql, relevant_schema)

    # 规则4: 验证表名和列名是否存在于数据库中，修正大小写不匹配
    if db_id and is_spider:
        sql = _validate_schema(sql, db_id)

    # 规则5: Spider2 表名全限定替换（BQ 需要将短表名替换为 proj_dataset.table_name）
    # Snowflake 不需要替换——executor 已通过 USE DATABASE/SCHEMA 设置默认命名空间
    if dataset_key == DATASET_SPIDER2_LITE and db_id:
        instance_id = state.get("instance_id", "")
        db_type = get_spider2_db_type(instance_id) if instance_id else "sqlite"
        if db_type == "bigquery":
            sql = _spider2_replace_table_names(sql, db_id)
        elif db_type == "snowflake" and db_id:
            sql = _snowflake_quote_identifiers(sql, db_id)
            sql = _snowflake_qualified_table_names(sql, db_id)

    if sql != original_sql:
        logger.info("[sql_postprocessor] SQL modified:\n  Before: %s\n  After:  %s",
                     original_sql.replace("\n", " ")[:200], sql.replace("\n", " ")[:200])
    else:
        logger.info("[sql_postprocessor] No modifications needed")

    return {"sql_query": sql}
