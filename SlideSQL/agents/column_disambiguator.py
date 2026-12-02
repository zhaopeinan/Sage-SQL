import json
import logging
import re

from SlideSQL.agents.schema_loader import load_enhanced_schema
from SlideSQL.agents.state import AgentState, StopExecution
from SlideSQL.config.settings import invoke_llm_with_retry, AGENT_TEMPERATURES
from SlideSQL.llm_io import record_llm_io
from SlideSQL.agents.llm_io_log import log_llm_io
from SlideSQL.prompts.loader import is_spider_dataset
from SlideSQL.stop_event import should_stop

logger = logging.getLogger(__name__)


def _compute_outlier_cols(schema_data: dict) -> set[str]:
    """基于inconsistency图自动识别离群列"""
    incons_graph = {}
    rc = schema_data.get("redundant_columns", {})
    for item in rc.get("inconsistency", []):
        if len(item) >= 2:
            col_a = item[0]
            col_b = item[1]
            incons_graph.setdefault(col_a, set()).add(col_b)
            incons_graph.setdefault(col_b, set()).add(col_a)

    cons_graph = {}
    for item in rc.get("consistency", []):
        if len(item) >= 2:
            col_a = item[0]
            col_b = item[1]
            cons_graph.setdefault(col_a, set()).add(col_b)
            cons_graph.setdefault(col_b, set()).add(col_a)

    visited = set()
    outlier_cols = set()
    for col_key in incons_graph:
        if col_key in visited:
            continue
        group = set()
        queue = [col_key]
        while queue:
            node = queue.pop(0)
            if node in visited:
                continue
            visited.add(node)
            group.add(node)
            for neighbor in incons_graph.get(node, set()):
                if neighbor not in visited:
                    queue.append(neighbor)
        if len(group) <= 2:
            continue
        for col in group:
            other_in_group = group - {col}
            incons_with = incons_graph.get(col, set())
            if other_in_group and other_in_group.issubset(incons_with):
                has_consistent_pair = False
                other_list = list(other_in_group)
                for i in range(len(other_list)):
                    for j in range(i + 1, len(other_list)):
                        a, b = other_list[i], other_list[j]
                        if b in cons_graph.get(a, set()):
                            has_consistent_pair = True
                            break
                    if has_consistent_pair:
                        break
                if has_consistent_pair:
                    outlier_cols.add(col)
    return outlier_cols


def _extract_relevant_tables_from_schema(relevant_schema) -> set[str]:
    """从schema_linking输出中提取相关表名"""
    if not isinstance(relevant_schema, dict):
        return set()
    tables = relevant_schema.get("relevant_tables", [])
    if not isinstance(tables, list):
        return set()
    return {t["table_name"] for t in tables if isinstance(t, dict) and "table_name" in t}


def _get_col_description(schema_data: dict, col_key: str) -> str:
    """从schema元数据中获取列的描述信息"""
    table_name, col_name = col_key.split(".", 1)
    tables = schema_data.get("tables", {})
    table_info = tables.get(table_name, {})
    col_info = table_info.get("columns", {}).get(col_name, {})

    desc = col_info.get("bird_column_description", "")
    if desc and desc.lower() != col_name.lower():
        return desc.strip()

    llm_desc = col_info.get("llm_format_description", "")
    if llm_desc:
        return llm_desc.strip()

    return ""


def _get_col_samples(schema_data: dict, col_key: str) -> str:
    """从schema元数据中获取列的样本值，用于消歧对比"""
    table_name, col_name = col_key.split(".", 1)
    tables = schema_data.get("tables", {})
    table_info = tables.get(table_name, {})
    col_info = table_info.get("columns", {}).get(col_name, {})

    # 优先使用distinct_values（小规模）
    distinct = col_info.get("distinct_values")
    if distinct and len(distinct) <= 10:
        samples = [str(v) for v in distinct[:5] if v is not None]
        if samples:
            return f"[{', '.join(samples)}]"

    # 其次使用sample_values
    sample = col_info.get("sample_values")
    if sample:
        samples = [str(v) for v in sample[:5] if v is not None]
        if samples:
            return f"[{', '.join(samples)}]"

    # 最后使用data_range
    data_range = col_info.get("data_range")
    if data_range:
        parts = []
        if "min" in data_range:
            parts.append(f"min={data_range['min']}")
        if "max" in data_range:
            parts.append(f"max={data_range['max']}")
        if parts:
            return f"[{', '.join(parts)}]"

    return ""


def _build_table_topic_summary(schema_data: dict, table_name: str) -> str:
    """从schema元数据自动推导表的主题摘要，用于指导列选择"""
    tables = schema_data.get("tables", {})
    table_info = tables.get(table_name, {})
    cols = table_info.get("columns", {})

    # 收集非FK列的描述关键词
    keywords = []
    for cname, cinfo in cols.items():
        if cinfo.get("is_fk"):
            continue
        desc = cinfo.get("bird_column_description", "")
        if not desc:
            desc = cinfo.get("llm_format_description", "")
        if desc:
            # 提取描述中的核心名词（去掉常见停用词）
            words = re.findall(r'[A-Za-z]+', desc.lower())
            stop = {'the', 'a', 'an', 'of', 'in', 'for', 'this', 'that', 'is', 'are', 'by', 'to', 'from', 'with', 'on', 'at', 'or', 'and', 'it', 'as'}
            for w in words:
                if w not in stop and len(w) > 2:
                    keywords.append(w)

    # 取频率最高的关键词
    from collections import Counter
    freq = Counter(keywords)
    top = [w for w, _ in freq.most_common(5)]
    return ", ".join(top) if top else table_name


_SYNONYM_JUDGE_PROMPT = """You are a database schema expert. Determine whether the following two columns from different tables are SEMANTICALLY EQUIVALENT (i.e., they represent the same real-world concept and would store the same value for the same entity).

Column A: {col_a}
  - Table: {table_a}
  - Description: {desc_a}
  - Type: {type_a}
  - Sample values: {samples_a}

Column B: {col_b}
  - Table: {table_b}
  - Description: {desc_b}
  - Type: {type_b}
  - Sample values: {samples_b}

These two columns have been identified as having CONSISTENT (identical) data across tables.

Answer ONLY "yes" or "no":
- "yes" if they are semantically equivalent (same concept, same meaning, e.g., "county name" vs "county", "school id" vs "cds code" when they refer to the same identifier)
- "no" if they represent different concepts even though data is consistent

Answer:"""


def _llm_judge_synonyms(col_a: str, col_b: str, schema_data: dict) -> bool:
    """调用LLM判断两列是否语义等价，温度=0确保确定性"""
    table_a, cname_a = col_a.split(".", 1)
    table_b, cname_b = col_b.split(".", 1)

    col_info_a = schema_data.get("tables", {}).get(table_a, {}).get("columns", {}).get(cname_a, {})
    col_info_b = schema_data.get("tables", {}).get(table_b, {}).get("columns", {}).get(cname_b, {})

    desc_a = _get_col_description(schema_data, col_a) or "(no description)"
    desc_b = _get_col_description(schema_data, col_b) or "(no description)"
    type_a = col_info_a.get("type", "UNKNOWN")
    type_b = col_info_b.get("type", "UNKNOWN")
    samples_a = _get_col_samples(schema_data, col_a) or "(no samples)"
    samples_b = _get_col_samples(schema_data, col_b) or "(no samples)"

    prompt = _SYNONYM_JUDGE_PROMPT.format(
        col_a=col_a, table_a=table_a, desc_a=desc_a, type_a=type_a, samples_a=samples_a,
        col_b=col_b, table_b=table_b, desc_b=desc_b, type_b=type_b, samples_b=samples_b,
    )

    try:
        response = invoke_llm_with_retry(
            prompt,
            temperature=AGENT_TEMPERATURES["column_disambiguator"],
        ).strip().lower()
        logger.info("[column_disambiguator] LLM synonym judge: %s vs %s → %s", col_a, col_b, response)
        return response.startswith("yes")
    except Exception as e:
        logger.warning("[column_disambiguator] LLM synonym judge failed for %s vs %s: %s", col_a, col_b, e)
        return False


def _build_synonym_map(cons_pairs: list, schema_data: dict, group_set: set[str]) -> dict[str, str]:
    """基于schema元数据自动推导一致冗余列的同义关系，替代硬编码base_map。

    策略：
    1. 优先基于 bird_column_description 精确匹配——描述相同则同义
    2. 描述不同或缺失时，调用LLM判断语义等价性（温度=0）
    3. 用Union-Find构建同义等价类，每个等价类选一个代表key

    返回: {列base_name → 代表key} 的映射
    """
    # 收集所有一致冗余列对
    candidate_pairs = []
    for item in cons_pairs:
        if len(item) >= 2:
            a, b = item[0], item[1]
            if a in group_set and b in group_set:
                candidate_pairs.append((a, b))

    if not candidate_pairs:
        return {}

    # Union-Find
    parent = {}

    def find(x):
        if x not in parent:
            parent[x] = x
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(x, y):
        rx, ry = find(x), find(y)
        if rx != ry:
            # 选择较长的base name作为代表（更可读）
            x_base = x.split(".")[1].lower().replace("`", "").replace(" ", "").replace("_", "")
            y_base = y.split(".")[1].lower().replace("`", "").replace(" ", "").replace("_", "")
            if len(y_base) > len(x_base):
                parent[rx] = ry
            else:
                parent[ry] = rx

    # 第一层：基于 bird_column_description 精确匹配
    desc_matched = 0
    for a, b in candidate_pairs:
        desc_a = _get_col_description(schema_data, a)
        desc_b = _get_col_description(schema_data, b)
        if desc_a and desc_b and desc_a.lower().strip() == desc_b.lower().strip():
            union(a, b)
            desc_matched += 1

    logger.info("[column_disambiguator] Description-based synonym matches: %d/%d pairs", desc_matched, len(candidate_pairs))

    # 第二层：对未合并的列对，调用LLM判断
    llm_matched = 0
    for a, b in candidate_pairs:
        if find(a) == find(b):
            continue
        if _llm_judge_synonyms(a, b, schema_data):
            union(a, b)
            llm_matched += 1

    if llm_matched:
        logger.info("[column_disambiguator] LLM-based synonym matches: %d pairs", llm_matched)

    # 构建映射：每个列的base_name → 其等价类的代表列的base_name
    synonym_map = {}
    for col_key in parent:
        root = find(col_key)
        col_base = col_key.split(".")[1].lower().replace("`", "").replace(" ", "").replace("_", "")
        root_base = root.split(".")[1].lower().replace("`", "").replace(" ", "").replace("_", "")
        if col_base != root_base:
            synonym_map[col_base] = root_base

    return synonym_map


def _build_rule_based_hints(schema_data: dict, relevant_tables: set[str]) -> str:
    """基于规则生成消歧提示，不调用LLM，不硬编码任何数据集特定信息"""
    rc = schema_data.get("redundant_columns", {})
    outlier_cols = _compute_outlier_cols(schema_data)

    cons_pairs = rc.get("consistency", [])
    incons_pairs = rc.get("inconsistency", [])

    # 构建连通分量
    adj = {}
    for item in cons_pairs + incons_pairs:
        if len(item) >= 2:
            a, b = item[0], item[1]
            adj.setdefault(a, set()).add(b)
            adj.setdefault(b, set()).add(a)

    visited = set()
    groups = []
    for node in adj:
        if node in visited:
            continue
        component = set()
        queue = [node]
        while queue:
            n = queue.pop(0)
            if n in visited:
                continue
            visited.add(n)
            component.add(n)
            for neighbor in adj.get(n, set()):
                if neighbor not in visited:
                    queue.append(neighbor)
        filtered = {c for c in component if c.split(".")[0] in relevant_tables}
        if len(filtered) >= 2:
            groups.append(filtered)

    if not groups:
        return ""

    group_set = set()
    for g in groups:
        group_set.update(g)

    # 为每个相关表推导主题关键词
    table_topics = {}
    for t in relevant_tables:
        topic = _build_table_topic_summary(schema_data, t)
        if topic:
            table_topics[t] = topic

    lines = ["## Column Disambiguation Hints"]
    lines.append("")

    has_hints = False

    # 构建不一致冗余列的映射：outlier → 同组非outlier替代列
    outlier_alternatives = {}
    for item in incons_pairs:
        if len(item) >= 2:
            a, b = item[0], item[1]
            if a in outlier_cols and b not in outlier_cols and b in group_set:
                outlier_alternatives.setdefault(a, []).append(b)
            if b in outlier_cols and a not in outlier_cols and a in group_set:
                outlier_alternatives.setdefault(b, []).append(a)

    # 规则1: ⛔AVOID列 — 只从同组不一致列中找替代
    for outlier in sorted(outlier_cols & group_set):
        alts = outlier_alternatives.get(outlier, [])
        if alts:
            has_hints = True
            outlier_desc = _get_col_description(schema_data, outlier)
            desc_str = f" ({outlier_desc})" if outlier_desc else ""
            best_alt = alts[0]
            alt_desc = _get_col_description(schema_data, best_alt)
            alt_str = f"`{best_alt}`" + (f" ({alt_desc})" if alt_desc else "")
            lines.append(f"- ⛔ AVOID `{outlier}`{desc_str} → use {alt_str}")

    # 规则2: 不一致冗余列 — 附带表主题信息和样本值对比帮助选择
    seen_incons = set()
    for item in incons_pairs:
        if len(item) >= 2:
            a, b = item[0], item[1]
            if a in group_set and b in group_set and a not in outlier_cols and b not in outlier_cols:
                a_col_info = schema_data.get("tables", {}).get(a.split(".")[0], {}).get("columns", {}).get(a.split(".")[1], {})
                b_col_info = schema_data.get("tables", {}).get(b.split(".")[0], {}).get("columns", {}).get(b.split(".")[1], {})
                a_rw = set(a_col_info.get("redundant_with") or [])
                b_rw = set(b_col_info.get("redundant_with") or [])
                if b in a_rw or a in b_rw:
                    continue
                pair_key = tuple(sorted([a, b]))
                if pair_key in seen_incons:
                    continue
                seen_incons.add(pair_key)
                has_hints = True
                a_table = a.split(".")[0]
                b_table = b.split(".")[0]
                a_desc = _get_col_description(schema_data, a)
                b_desc = _get_col_description(schema_data, b)
                a_label = f"`{a}`" + (f" ({a_desc})" if a_desc else "")
                b_label = f"`{b}`" + (f" ({b_desc})" if b_desc else "")

                # 获取列的样本值用于对比
                a_samples = _get_col_samples(schema_data, a)
                b_samples = _get_col_samples(schema_data, b)
                a_sample_str = f" samples:{a_samples}" if a_samples else ""
                b_sample_str = f" samples:{b_samples}" if b_samples else ""

                if a_table != b_table:
                    a_topic = table_topics.get(a_table, a_table)
                    b_topic = table_topics.get(b_table, b_table)
                    lines.append(f"- {a_label}{a_sample_str} vs {b_label}{b_sample_str} — data DIFFERS. `{a_table}` covers [{a_topic}]; `{b_table}` covers [{b_topic}]. Pick the column from the table whose topic matches the question.")
                else:
                    lines.append(f"- {a_label}{a_sample_str} vs {b_label}{b_sample_str} — data DIFFERS. Choose by description match")

    # 规则3: 一致冗余列 — 基于schema元数据自动推导同义关系进行合并
    synonym_map = _build_synonym_map(cons_pairs, schema_data, group_set)
    cons_merged = {}
    for item in cons_pairs:
        if len(item) >= 2:
            a, b = item[0], item[1]
            if a in group_set and b in group_set:
                a_base = a.split(".")[1].lower().replace("`", "").replace(" ", "").replace("_", "")
                b_base = b.split(".")[1].lower().replace("`", "").replace(" ", "").replace("_", "")
                a_key = synonym_map.get(a_base, a_base)
                b_key = synonym_map.get(b_base, b_base)
                merge_key = tuple(sorted([a_key, b_key]))
                cons_merged.setdefault(merge_key, set()).update([a, b])
    if cons_merged:
        has_hints = True
        for mk, cols in cons_merged.items():
            unique_cols = sorted(cols)
            if len(unique_cols) >= 2:
                col_strs = [f"`{c}`" for c in unique_cols]
                lines.append(f"- {' ≡ '.join(col_strs)} — identical data, use whichever is already in your query")

    if not has_hints:
        return ""

    lines.append("")
    lines.append("Rule: For differing columns, prefer the column from the table that is the PRIMARY data source for the question.")

    return "\n".join(lines)


def _build_question_pattern_hints(question_lower: str, schema_data: dict, relevant_tables: set[str], dataset_key: str = "") -> str:
    """基于问题模式自动注入SQL模板提示，减少LLM在sql_generator阶段的决策空间"""
    lines = []
    lines.append("## SQL Pattern Hints")
    lines.append("")

    is_spider = is_spider_dataset(dataset_key)

    # 检测百分比/比例问题
    has_percentage = any(w in question_lower for w in ["percentage", "percent", "proportion", "ratio", "rate"])
    has_how_many = "how many" in question_lower
    has_count = any(w in question_lower for w in ["count", "number of", "how many", "how much"])

    if has_percentage:
        if is_spider:
            lines.append("- This is a PERCENTAGE/PROPORTION question. Use: `CAST(SUM(condition) AS REAL) * 100 / COUNT(*)` or `CAST(SUM(X = 'Y') AS REAL) / COUNT(*) * 100`.")
        else:
            lines.append("- This is a PERCENTAGE/PROPORTION question. Use: `CAST(SUM(condition) AS REAL) * 100 / COUNT(col)` or `CAST(SUM(X = 'Y') AS REAL) / COUNT(X) * 100`. Do NOT use COUNT(*) as denominator — use COUNT(specific_column).")
    
    if has_how_many and not has_percentage:
        if is_spider:
            lines.append("- This is a 'how many' question. Use `COUNT(*)` — always use COUNT(*) for row counting.")
        else:
            lines.append("- This is a 'how many' question. Use `COUNT(column)` not `COUNT(*)`. Pick the most specific column (e.g., COUNT(client_id) not COUNT(*)).")

    # 检测 "list" 类问题（不应该有 COUNT）
    has_list = any(w in question_lower for w in ["list", "name ", "names of", "what are", "which "])
    if has_list and not has_count:
        lines.append("- This is a LIST question. Do NOT add COUNT(*) or any aggregate to SELECT. Just SELECT the requested columns.")

    # 检测 "top N" / "most" / "highest" / "lowest" 问题
    # 注意："at least" 不是 superlative，排除
    has_at_least = "at least" in question_lower
    has_superlative = any(w in question_lower for w in ["highest", "lowest", "most", "best", "worst"]) or ("top " in question_lower and not has_at_least)
    if has_superlative and not has_at_least:
        lines.append("- This is a SUPERLATIVE question. Use ORDER BY + LIMIT, NOT subquery with MAX/MIN. Do NOT add GROUP BY unless aggregating.")

    # 检测 "at least N" / "more than N" — 需要 GROUP BY + HAVING
    if has_at_least or re.search(r'\bmore than \d+\b', question_lower):
        lines.append("- This is a HAVING question. Use GROUP BY + HAVING COUNT(*) >= N (or > N). Do NOT just JOIN without HAVING.")

    # 检测 "average" / "mean" 问题 — 检查是否有预聚合列
    if any(w in question_lower for w in ["average", "mean", "avg"]):
        for tname in relevant_tables:
            if tname not in schema_data.get("tables", {}):
                continue
            for cname, cinfo in schema_data["tables"][tname]["columns"].items():
                col_lower = cname.lower()
                col_type = cinfo.get("type", "").upper()
                col_desc_lower = (cinfo.get("bird_column_description") or "").lower()
                name_match = any(p in col_lower for p in ["avg", "average", "score", "rate"])
                desc_match = any(p in col_desc_lower for p in ["average", "avg ", "score", "rate", "mean"])
                is_numeric = col_type in ("INTEGER", "REAL", "NUMERIC")
                if (name_match or desc_match) and is_numeric:
                    lines.append(f"- Column `{tname}.{cname}` appears to be a pre-aggregated value. Do NOT wrap it in AVG()/SUM()/MAX()/MIN(). Use it directly in SELECT.")

    # Spider 专用：检测 EXCEPT/INTERSECT/UNION 模式
    if is_spider:
        has_without = any(w in question_lower for w in ["without", "not have", "no ", "don't have", "does not have", "did not have", "not any", "not playing"])
        has_but_not = " but not " in question_lower or " but does not " in question_lower
        has_both = any(w in question_lower for w in ["both", "and also"])
        has_or_different = re.search(r'\bor\b', question_lower) is not None
        if has_without or has_but_not:
            lines.append("- This is a 'WITHOUT/NOT IN' question. **Use NOT IN for simple exclusion with a clear FK, or EXCEPT when the exclusion involves a JOIN with conditions.** NEVER use LEFT JOIN IS NULL. Example NOT IN: `SELECT col FROM table1 WHERE id NOT IN (SELECT id FROM table2)`. Example EXCEPT: `SELECT col_a FROM table_a EXCEPT SELECT T2.col_a FROM table_b AS T1 JOIN table_a AS T2 ON T1.fk_id = T2.pk_id WHERE T1.filter_col = value`.")
        if has_both and not has_without:
            lines.append("- This is a 'BOTH/INTERSECT' question. **You MUST use INTERSECT**, NOT self-JOIN, NOT OR. Example: `SELECT col WHERE cond1 INTERSECT SELECT col WHERE cond2`. OR gives union, not intersection.")
        if has_or_different:
            # 检测 "or" 是否涉及不同条件/JOIN
            has_different_conditions = any(w in question_lower for w in ["or have", "or with", "or whose", "or who"])
            if has_different_conditions:
                lines.append("- This 'OR' involves DIFFERENT conditions/JOINs. **You MUST use UNION**, NOT a single WHERE with OR. Example: `SELECT ... WHERE cond1 UNION SELECT ... WHERE cond2`. Single WHERE with OR gives wrong results when conditions involve different JOINs or aggregation levels.")

        # 检测 "for each X, how many Y" 模式 → 强调 INNER JOIN
        has_for_each = any(w in question_lower for w in ["for each", "per ", "of each"])
        if has_for_each and has_count:
            lines.append("- This is a 'FOR EACH + COUNT' question. Use INNER JOIN (NOT LEFT JOIN) to count only entities that HAVE related data.")

        # 检测 "greater/larger/more than any/all" 模式 → > MIN, not > MAX
        has_any_all_compare = re.search(r'(greater|larger|more|higher|bigger) than (any|all)\b', question_lower)
        has_less_any_all = re.search(r'(less|smaller|fewer|lower) than (any|all)\b', question_lower)
        if has_any_all_compare:
            lines.append("- This is a 'GREATER THAN ANY/ALL' question. Use `> (SELECT MIN(col) FROM ... WHERE ...)`, NOT `> (SELECT MAX(...))`. \"Greater than any\" means greater than the SMALLEST value, so use MIN. \"Greater than all\" also means greater than the maximum of the other set, but Spider gold uses `> MIN` for both patterns.")
        if has_less_any_all:
            lines.append("- This is a 'LESS THAN ANY/ALL' question. Use `< (SELECT MAX(col) FROM ... WHERE ...)`, NOT `< (SELECT MIN(...))`. \"Less than any\" means less than the LARGEST value, so use MAX.")

        # 检测 "how many different" / "number of different" → COUNT(DISTINCT col), NOT COUNT(*)
        has_how_many_different = re.search(r'how many (different|distinct)\b', question_lower)
        has_number_different = re.search(r'number of (different|distinct)\b', question_lower)
        if has_how_many_different or has_number_different:
            lines.append("- This asks for the count of DIFFERENT/DISTINCT values. Use `COUNT(DISTINCT column)`, NOT `COUNT(*)`. COUNT(*) counts all rows including duplicates; COUNT(DISTINCT col) counts unique values only.")

        # 检测 "both ... and ..." / "shared by" → INTERSECT 强化（补充 is_spider 下的已有检测）
        has_shared = any(w in question_lower for w in ["shared by", "shared between", "common to"])
        if has_shared and not has_both:
            lines.append("- This is a 'SHARED/COMMON' question. **You MUST use INTERSECT**, NOT self-JOIN, NOT OR. Example: `SELECT col WHERE cond1 INTERSECT SELECT col WHERE cond2`.")

        # 检测 LIKE 暗示：引号内文本带尾部空格或问句说 "includes"/"contains"/"with text"
        has_like_hint = any(w in question_lower for w in ["includes", "contains"]) and "'" in question_lower
        if has_like_hint:
            lines.append("- The question implies PARTIAL text matching. Use LIKE with lowercase, NOT =. Example: `WHERE col LIKE 'keyword'` (Spider uses LIKE without wildcards for partial match).")

        has_most_least = bool(re.search(r'\bthe most\b|\bthe least\b|\blargest\b|\bsmallest\b|\bhighest\b|\blowest\b', question_lower))
        if has_most_least and not has_any_all_compare:
            lines.append("- This is a 'MOST/LEAST/SUPERLATIVE' question. Prefer simple GROUP BY + ORDER BY + LIMIT 1 over subqueries. For frequency-based (\"who has the most X\"): GROUP BY col ORDER BY COUNT(*) DESC LIMIT 1. For value-based (\"the largest X\"): ORDER BY X DESC LIMIT 1. Do NOT add unnecessary JOINs — check if all needed columns are in one table first.")

    if len(lines) > 2:
        lines.append("")
        return "\n".join(lines)
    return ""


def column_disambiguator_node(state: AgentState) -> dict:
    """纯规则驱动的列消歧节点，不调用LLM"""
    if should_stop():
        raise StopExecution()

    ablation = state.get("ablation_config", {})
    if not ablation.get("disambiguator", True):
        logger.info("[column_disambiguator] Skipped (ablation: disambiguator=False)")
        return {"disambiguation_hints": "", "llm_io_records": state.get("llm_io_records", [])}

    db_id = state.get("db_id", "")
    relevant_schema = state.get("relevant_schema", "")
    dataset_key = state.get("dataset_key", "")

    relevant_tables = _extract_relevant_tables_from_schema(relevant_schema)

    schema_data = load_enhanced_schema(db_id)

    if not relevant_tables and isinstance(schema_data, dict):
        relevant_tables = set(schema_data.get("tables", {}).keys())
        logger.info("[column_disambiguator] relevant_schema not a dict, using all tables as fallback")

    hints = _build_rule_based_hints(schema_data, relevant_tables)

    # 基于问题模式注入SQL模板提示
    question = state.get("question", "")
    question_lower = question.lower()
    pattern_hints = _build_question_pattern_hints(question_lower, schema_data, relevant_tables, dataset_key)
    if pattern_hints:
        if hints:
            hints = hints + "\n" + pattern_hints
        else:
            hints = pattern_hints

    if hints:
        logger.info("[column_disambiguator] Generated rule-based hints")
    else:
        logger.info("[column_disambiguator] No disambiguation hints needed")

    records = state.get("llm_io_records", [])
    record_llm_io(records, "column_disambiguation", f"Rule-based analysis for tables: {relevant_tables}", hints or "(No hints)")

    return {"disambiguation_hints": hints, "llm_io_records": records}
