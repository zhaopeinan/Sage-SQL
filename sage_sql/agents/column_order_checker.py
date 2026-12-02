import logging
import re

from sage_sql.agents.schema_loader import load_enhanced_schema
from sage_sql.agents.state import AgentState, StopExecution
from sage_sql.stop_event import should_stop

logger = logging.getLogger(__name__)

# 标准地址列顺序（美国地址格式）
ADDRESS_COL_ORDER = ["street", "city", "state", "zip"]

ADDRESS_COL_PATTERNS = {
    "street": [r"\bstreet\b", r"\bmailstreet\b", r"\bstaddress\b", r"\baddress\b"],
    "city": [r"\bcity\b", r"\bmailcity\b"],
    "state": [r"\bstate\b", r"\bmailstate\b"],
    "zip": [r"\bzip\b", r"\bzipcode\b", r"\bmailzip\b", r"\bpostal\b"],
}


def _classify_address_col(col_name: str) -> str | None:
    """判断一个列名是否属于地址列，返回其地址类型(street/city/state/zip)"""
    col_lower = col_name.lower().replace("`", "").replace("_", "")
    for addr_type, patterns in ADDRESS_COL_PATTERNS.items():
        for pat in patterns:
            if re.search(pat, col_lower):
                return addr_type
    return None


def _extract_select_clause(sql: str) -> str:
    """提取SELECT和FROM之间的部分"""
    sql_upper = sql.upper().strip()
    if not sql_upper.startswith("SELECT"):
        return ""
    # 去掉SELECT DISTINCT / SELECT ALL
    rest = sql[6:].strip()
    if rest.upper().startswith("DISTINCT"):
        rest = rest[8:].strip()
    elif rest.upper().startswith("ALL"):
        rest = rest[3:].strip()

    # 找到FROM的位置（不在子查询中的）
    depth = 0
    for i, ch in enumerate(rest):
        if ch == '(':
            depth += 1
        elif ch == ')':
            depth -= 1
        elif depth == 0 and rest[i:i+4].upper() == 'FROM' and (i == 0 or not rest[i-1].isalpha()) and (i+4 >= len(rest) or not rest[i+4].isalpha()):
            return rest[:i].strip()
    return rest.strip()


def _split_select_cols(select_clause: str) -> list[str]:
    """分割SELECT列，处理嵌套括号"""
    cols = []
    depth = 0
    current = ''
    for ch in select_clause:
        if ch == '(':
            depth += 1
            current += ch
        elif ch == ')':
            depth -= 1
            current += ch
        elif ch == ',' and depth == 0:
            cols.append(current.strip())
            current = ''
        else:
            current += ch
    if current.strip():
        cols.append(current.strip())
    return cols


def _get_col_base_name(col_expr: str) -> str:
    """从列表达式中提取基础列名（去掉表前缀和别名）"""
    col = col_expr.strip()
    # 去掉AS别名
    as_match = re.search(r'\bAS\s+(\w+)\s*$', col, re.IGNORECASE)
    if as_match:
        col = col[:as_match.start()].strip()
    # 去掉表前缀
    if '.' in col:
        col = col.split('.')[-1]
    # 去掉反引号
    col = col.replace('`', '').strip()
    return col


def _extract_key_phrases(text: str) -> list[str]:
    """从描述文本中提取可作为搜索词的关键短语"""
    if not text:
        return []
    text_lower = text.lower().strip()
    phrases = set()

    phrases.add(text_lower)

    patterns = [
        r'(?:the\s+)?(\w+(?:\s+\w+)?)\s+(?:of\s+(?:the\s+)?)(\w+(?:\s+\w+)?)',
        r'(\w+(?:\s+\w+)?)\s+(?:name|code|id|number|date|address)',
        r'(?:name|code|id|number|date|address)\s+(?:of\s+(?:the\s+)?)(\w+(?:\s+\w+)?)',
    ]
    for pat in patterns:
        for m in re.finditer(pat, text_lower):
            for g in m.groups():
                if g and len(g.strip()) > 2:
                    phrases.add(g.strip())

    words = [w for w in re.split(r'[\s,;.]+', text_lower) if len(w) > 2]
    for w in words:
        phrases.add(w)

    return list(phrases)


_NAME_SUFFIX_RE = re.compile(r'^(\w+?)[\s_]*(?:name|names)$', re.IGNORECASE)


def _split_camel_case(name: str) -> str:
    """将驼峰命名拆分为空格分隔的小写词：OpenDate → open date"""
    return re.sub(r'([a-z])([A-Z])', r'\1 \2', name).lower()


def _build_col_search_terms(col_name: str, schema_data: dict | None, table_name: str | None = None) -> list[str]:
    """根据列名和 schema 元数据动态生成搜索词，替代硬编码同义词字典。

    搜索词来源：
    1. 列名本身（下划线/驼峰替换为空格）
    2. 列名模式推导：X_name → "name of X", "names of X"
    3. schema 元数据中 bird_column_description 的关键短语
    4. schema 元数据中 llm_format_description 的关键短语
    """
    base_lower = col_name.lower().replace("_", " ").replace("`", "").strip()
    terms = [base_lower]

    camel_split = _split_camel_case(col_name).replace("_", " ").strip()
    if camel_split != base_lower:
        terms.append(camel_split)

    name_suffix_m = _NAME_SUFFIX_RE.match(col_name)
    if name_suffix_m:
        prefix = name_suffix_m.group(1).lower()
        terms.append(f"name of {prefix}")
        terms.append(f"names of {prefix}")
        terms.append(prefix)

    if not schema_data:
        return terms

    col_info = None
    if table_name:
        col_info = schema_data.get("tables", {}).get(table_name, {}).get("columns", {}).get(col_name)
    if not col_info:
        for tname, tinfo in schema_data.get("tables", {}).items():
            if col_name in tinfo.get("columns", {}):
                col_info = tinfo["columns"][col_name]
                break

    if not col_info:
        return terms

    for key in ("bird_column_description", "llm_format_description"):
        desc = col_info.get(key, "")
        if desc:
            phrases = _extract_key_phrases(desc)
            terms.extend(phrases)

    seen = set()
    unique = []
    for t in terms:
        t_stripped = t.strip()
        if t_stripped and t_stripped not in seen:
            seen.add(t_stripped)
            unique.append(t_stripped)
    return unique


def _reorder_address_cols(cols: list[str]) -> list[str] | None:
    """如果SELECT中包含地址列，检查并修正为标准地址顺序。返回None表示无需修改"""
    # 找出哪些列是地址列
    addr_indices = {}
    for i, col_expr in enumerate(cols):
        base_name = _get_col_base_name(col_expr)
        addr_type = _classify_address_col(base_name)
        if addr_type:
            addr_indices[addr_type] = i

    # 需要至少有2个地址列才检查顺序
    if len(addr_indices) < 2:
        return None

    # 检查当前顺序是否符合标准地址顺序
    current_order = sorted(addr_indices.items(), key=lambda x: x[1])
    current_types = [t for t, _ in current_order]

    # 标准顺序中存在的地址类型
    standard_order = [t for t in ADDRESS_COL_ORDER if t in addr_indices]

    if current_types == standard_order:
        return None

    # 需要重排：把地址列按标准顺序排列，非地址列保持原位
    new_cols = list(cols)
    # 收集地址列的原始表达式
    addr_exprs = {}
    for addr_type, idx in addr_indices.items():
        addr_exprs[addr_type] = cols[idx]

    # 按标准顺序填入地址列
    sorted_positions = sorted(addr_indices.values())
    for pos_idx, addr_type in enumerate(standard_order):
        if pos_idx < len(sorted_positions):
            new_cols[sorted_positions[pos_idx]] = addr_exprs[addr_type]

    return new_cols


def _check_question_column_order(question: str, cols: list[str], schema_data: dict | None = None) -> list[str] | None:
    """检查问题中是否明确指定了列的顺序，如果与SELECT不一致则调整。
    仅在问题中明确提到多个字段名时生效。"""
    question_lower = question.lower()

    mentioned_cols = []
    for col_expr in cols:
        base_name = _get_col_base_name(col_expr)
        base_lower = base_name.lower().replace("_", " ")

        found = False
        search_terms = _build_col_search_terms(base_name, schema_data)

        for term in search_terms:
            if term in question_lower:
                mentioned_cols.append((col_expr, question_lower.index(term)))
                found = True
                break

        if not found:
            return None

    # 如果所有列都能在问题中找到，检查顺序是否一致
    if len(mentioned_cols) != len(cols):
        return None

    # 按问题中出现的顺序排序
    mentioned_cols.sort(key=lambda x: x[1])
    question_order = [col_expr for col_expr, _ in mentioned_cols]
    current_order = list(cols)

    if question_order == current_order:
        return None

    # 检查是否是地址列（地址列用标准顺序，不跟问题顺序）
    addr_types = set()
    for col_expr in cols:
        base_name = _get_col_base_name(col_expr)
        addr_type = _classify_address_col(base_name)
        if addr_type:
            addr_types.add(addr_type)

    # 如果包含地址列（至少2个），优先用标准地址顺序
    if len(addr_types) >= 2:
        return None

    return question_order


def column_order_checker_node(state: AgentState) -> dict:
    """纯规则驱动的列顺序检查节点，不调用LLM。
    检查SELECT中的列顺序是否符合：
    1. 地址列使用标准顺序（Street, City, State, Zip）
    2. 问题中明确指定的列顺序
    """
    if should_stop():
        raise StopExecution()

    ablation = state.get("ablation_config", {})
    if not ablation.get("column_order_checker", True):
        logger.info("[column_order_checker] Skipped (ablation: column_order_checker=False)")
        return {}

    sql = state.get("sql_query", "")
    question = state.get("question", "")
    db_id = state.get("db_id", "")

    schema_data = None
    if db_id:
        try:
            schema_data = load_enhanced_schema(db_id)
        except Exception:
            pass

    if not sql or not sql.strip().upper().startswith("SELECT"):
        return {}

    select_clause = _extract_select_clause(sql)
    if not select_clause:
        return {}

    cols = _split_select_cols(select_clause)
    if len(cols) <= 1:
        return {}

    # 规则1: 地址列顺序检查
    reordered = _reorder_address_cols(cols)

    if reordered and reordered != cols:
        # 重建SQL
        new_sql = _rebuild_sql(sql, reordered)
        if new_sql != sql:
            logger.info("[column_order_checker] 地址列顺序修正: %s → %s", cols, reordered)
            return {"sql_query": new_sql}

    # 规则2: 问题中明确指定的列顺序检查（仅非地址列）
    question_reordered = _check_question_column_order(question, cols, schema_data)
    if question_reordered and question_reordered != cols:
        new_sql = _rebuild_sql(sql, question_reordered)
        if new_sql != sql:
            logger.info("[column_order_checker] 按问题顺序修正: %s → %s", cols, question_reordered)
            return {"sql_query": new_sql}

    return {}


def _rebuild_sql(original_sql: str, new_cols: list[str]) -> str:
    """用新的列顺序重建SQL"""
    sql = original_sql.strip()
    select_clause = _extract_select_clause(sql)

    # 找到SELECT在原始SQL中的位置
    select_end = 6  # "SELECT".length
    rest = sql[select_end:].strip()

    has_distinct = False
    if rest.upper().startswith("DISTINCT"):
        has_distinct = True
        rest = rest[8:].strip()
    elif rest.upper().startswith("ALL"):
        rest = rest[3:].strip()

    # 找到FROM的位置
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
        return original_sql

    after_from = rest[from_pos:]
    prefix = "SELECT DISTINCT " if has_distinct else "SELECT "
    new_col_str = ", ".join(new_cols)

    return f"{prefix}{new_col_str} {after_from}"
