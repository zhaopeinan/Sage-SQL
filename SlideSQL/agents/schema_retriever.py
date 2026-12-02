import json
import logging
import re
import sqlite3
import string

from SlideSQL.agents.schema_loader import (
    format_schema_for_linking,
    load_enhanced_schema,
    _format_redundant_with,
)
from SlideSQL.agents.state import AgentState, StopExecution
from SlideSQL.config.dataset_config import get_db_sqlite_path
from SlideSQL.config.settings import invoke_llm_with_retry, AGENT_TEMPERATURES, count_tokens, get_prompt_rot_config
from SlideSQL.llm_io import record_llm_io
from SlideSQL.agents.llm_io_log import log_llm_io
from SlideSQL.prompts.loader import get_prompt
from SlideSQL.stop_event import should_stop

logger = logging.getLogger(__name__)

STOPWORDS = {
    "the", "a", "an", "is", "are", "was", "were", "be", "been", "being",
    "have", "has", "had", "do", "does", "did", "will", "would", "could",
    "should", "may", "might", "shall", "can", "need", "dare", "ought",
    "used", "to", "of", "in", "for", "on", "with", "at", "by", "from",
    "as", "into", "through", "during", "before", "after", "above", "below",
    "between", "out", "off", "over", "under", "again", "further", "then",
    "once", "and", "but", "or", "nor", "not", "so", "yet", "both", "either",
    "neither", "each", "every", "all", "any", "few", "more", "most", "other",
    "some", "such", "no", "only", "own", "same", "than", "too", "very",
    "just", "because", "if", "when", "where", "how", "what", "which", "who",
    "whom", "this", "that", "these", "those", "i", "me", "my", "myself",
    "we", "our", "ours", "ourselves", "you", "your", "yours", "yourself",
    "he", "him", "his", "himself", "she", "her", "hers", "herself",
    "it", "its", "itself", "they", "them", "their", "theirs", "themselves",
    "many", "much", "also", "about", "up", "there", "here",
}

PUNKS = set(string.punctuation)


def _tokenize(text: str) -> list[str]:
    text = text.lower()
    tokens = re.findall(r"[a-z0-9_]+", text)
    return [t for t in tokens if t not in STOPWORDS and t not in PUNKS and len(t) > 1]


def _split_identifier(name: str) -> list[str]:
    name = name.lower().strip()
    if "_" in name:
        parts = name.split("_")
    elif re.search(r"[a-z][A-Z]", name):
        parts = re.sub(r"([a-z])([A-Z])", r"\1 \2", name).split()
    else:
        parts = re.findall(r"[a-z0-9]+", name)
    return [p for p in parts if p and p not in STOPWORDS]


def _ngram_match(question_tokens: list[str], identifiers: list[str]) -> list[tuple[str, str]]:
    matches = []
    n = min(5, len(question_tokens))

    while n > 0:
        for i in range(len(question_tokens) - n + 1):
            ngram = " ".join(question_tokens[i : i + n])
            if not ngram.strip():
                continue
            for ident in identifiers:
                ident_str = " ".join(ident) if isinstance(ident, list) else ident
                ident_str_lower = ident_str.lower()
                ngram_lower = ngram.lower()

                if ngram_lower == ident_str_lower:
                    matches.append((ngram, "exact"))
                elif ngram_lower in ident_str_lower or ident_str_lower in ngram_lower:
                    matches.append((ngram, "partial"))
        n -= 1

    return matches


def compute_schema_linking(question: str, schema_data: dict) -> dict:
    q_tokens = _tokenize(question)

    table_matches = {}
    column_matches = {}

    for table_name, table_info in schema_data["tables"].items():
        table_parts = _split_identifier(table_name)
        table_desc = table_info.get("bird_column_description", "") or table_info.get("description", "")
        all_table_idents = [table_parts]
        if table_desc:
            all_table_idents.append(table_desc.lower())

        for ident in all_table_idents:
            matches = _ngram_match(q_tokens, [ident] if isinstance(ident, str) else [ident])
            for ngram, match_type in matches:
                if table_name not in table_matches or match_type == "exact":
                    table_matches[table_name] = match_type

        for col_name, col_info in table_info["columns"].items():
            col_parts = _split_identifier(col_name)
            col_idents = [col_parts]

            bird_name = col_info.get("bird_column_name")
            if bird_name:
                col_idents.append(bird_name.lower().split())

            bird_desc = col_info.get("bird_column_description")
            if bird_desc and bird_desc.lower() != col_name.lower():
                col_idents.append(bird_desc.lower().split())

            llm_fmt = col_info.get("llm_format_description")
            if llm_fmt:
                fmt_tokens = re.findall(r"[a-z0-9]+", llm_fmt.lower())
                fmt_tokens = [t for t in fmt_tokens if t not in STOPWORDS and len(t) > 2]
                if fmt_tokens:
                    col_idents.append(fmt_tokens)

            for ident in col_idents:
                matches = _ngram_match(q_tokens, [ident] if isinstance(ident, str) else [ident])
                for ngram, match_type in matches:
                    key = f"{table_name}.{col_name}"
                    if key not in column_matches or match_type == "exact":
                        column_matches[key] = match_type

    return {"table_matches": table_matches, "column_matches": column_matches}


def _parse_value_description(bvd: str) -> list[tuple[str, str]]:
    """解析bird_value_description中的值映射，返回[(db_value, display_value), ...]"""
    mappings = []
    patterns = [
        # "• 00 - County Office of Education" 或 "• 02 – State Board of Education"
        r"[•\-\*]\s*(\d{1,3})\s*[-–—]\s*([^\n·,;]+?)(?:\s*[·,;]|\s*\n|\s*$)",
        # "00 = County Office of Education"
        r"(\d+)\s*=\s*([^\n·,;]+?)(?:\s*[·,;]|\s*$)",
        # "A = description"
        r"([A-Z])\s*=\s*([^\n·,;]+?)(?:\s*[·,;]|\s*$)",
    ]
    for pat in patterns:
        for m in re.finditer(pat, bvd):
            db_val = m.group(1).strip()
            display_val = m.group(2).strip().rstrip("*")
            if display_val and len(display_val) > 2 and display_val.lower() not in (
                "y", "n", "not useful", "unuseful", "same as 1"
            ):
                if not any(existing[0] == db_val for existing in mappings):
                    mappings.append((db_val, display_val))
    return mappings


def compute_evidence_linking(evidence: str, schema_data: dict) -> dict:
    """从evidence文本中提取列名引用和值映射，匹配到schema中的具体列。
    返回 {"column_refs": {col_key: {"evidence_text": ..., "db_value": ...}}, ...}
    """
    result = {"column_refs": {}}

    if not evidence or not evidence.strip():
        return result

    # 提取反引号包裹的列名引用，如 `Free Meal Count (K-12)` 或 `Enrollment (K-12)`
    backtick_cols = re.findall(r"`([^`]+)`", evidence)
    # 提取等号映射，如 DOC = 31, Virtual = 'F', `Charter School (Y/N)` = 1
    eq_mappings = re.findall(r"(?:`([^`]+)`|(\w+))\s*=\s*(?:'([^']*)'|(\d+)|(\w+))", evidence)

    # 构建所有列的查找表：列名(小写) -> [(table_name, col_name), ...]
    col_lookup = {}
    for table_name, table_info in schema_data["tables"].items():
        for col_name in table_info["columns"]:
            key = col_name.lower().strip()
            if key not in col_lookup:
                col_lookup[key] = []
            col_lookup[key].append((table_name, col_name))

    # 匹配反引号列名
    for ref in backtick_cols:
        ref_lower = ref.lower().strip()
        if ref_lower in col_lookup:
            for table_name, col_name in col_lookup[ref_lower]:
                col_key = f"{table_name}.{col_name}"
                result["column_refs"][col_key] = {
                    "evidence_text": ref,
                    "db_value": None,
                }

    # 匹配等号映射
    for match in eq_mappings:
        col_ref = match[0] or match[1]  # 反引号列名 或 裸列名
        db_value = match[2] or match[3] or match[4]  # 字符串值 或 数字值 或 裸值
        if not col_ref or not db_value:
            continue

        col_ref_lower = col_ref.lower().strip()
        if col_ref_lower in col_lookup:
            for table_name, col_name in col_lookup[col_ref_lower]:
                col_key = f"{table_name}.{col_name}"
                if col_key not in result["column_refs"]:
                    result["column_refs"][col_key] = {
                        "evidence_text": col_ref,
                        "db_value": db_value,
                    }
                else:
                    result["column_refs"][col_key]["db_value"] = db_value

    # 从evidence中提取概念-列映射
    concept_patterns = [
        # "State Special Schools refers to DOC = 31"
        (r"(\w[\w\s-]*?)\s+refers?\s+to\s+(?:`([^`]+)`|(\w+))\s*=\s*'?(\w+)'?",
         "refers_to_value"),
        # "K-12 refers to students in grades 1 through 12"
        (r"(\w[\w\s-]*?)\s+refers?\s+to\s+(.+?)(?:[.;]|$)",
         "refers_to_concept"),
        # "Grades 1 through 12 means K-12"
        (r"(\w[\w\s-]*?)\s+means?\s+(.+?)(?:[.;]|$)",
         "means"),
    ]

    for pat, ptype in concept_patterns:
        for m in re.finditer(pat, evidence, re.IGNORECASE):
            concept = m.group(1).strip().lower()
            if ptype == "refers_to_value":
                col_ref = m.group(2) or m.group(3)
                db_val = m.group(4)
                if col_ref:
                    col_ref_lower = col_ref.lower().strip()
                    if col_ref_lower in col_lookup:
                        for table_name, col_name in col_lookup[col_ref_lower]:
                            col_key = f"{table_name}.{col_name}"
                            if col_key not in result["column_refs"]:
                                result["column_refs"][col_key] = {
                                    "evidence_text": f"{concept} → {col_ref}",
                                    "db_value": db_val,
                                }
                            elif db_val and not result["column_refs"][col_key].get("db_value"):
                                result["column_refs"][col_key]["db_value"] = db_val
            elif ptype in ("refers_to_concept", "means"):
                # "K-12 refers to students in grades 1 through 12" 或
                # "Grades 1 through 12 means K-12"
                # 尝试将concept或meaning中的关键词匹配到列名
                meaning = m.group(2).strip().lower() if ptype == "means" else m.group(2).strip().lower()
                # 先尝试concept本身出现在列名中
                for col_key_lower, entries in col_lookup.items():
                    if concept in col_key_lower:
                        for table_name, col_name in entries:
                            full_key = f"{table_name}.{col_name}"
                            if full_key not in result["column_refs"]:
                                result["column_refs"][full_key] = {
                                    "evidence_text": f"{concept} refers to {meaning}",
                                    "db_value": None,
                                }
                    # meaning中的关键词出现在列名中
                    meaning_words = [w for w in re.findall(r"[a-z0-9]+(?:-[a-z0-9]+)*", meaning) if len(w) > 2 and w not in STOPWORDS]
                    for mw in meaning_words:
                        if mw in col_key_lower:
                            for table_name, col_name in entries:
                                full_key = f"{table_name}.{col_name}"
                                if full_key not in result["column_refs"]:
                                    result["column_refs"][full_key] = {
                                        "evidence_text": f"{concept} refers to {meaning}",
                                        "db_value": None,
                                    }

    # 提取evidence中的裸列名（CamelCase或含数字的标识符，如AvgScrMath, NumGE1500）
    bare_col_candidates = re.findall(r'\b([A-Z][a-z]+(?:[A-Z][a-z]+)+\d*|[A-Z][A-Z]+[a-z]+\d*)\b', evidence)
    for cand in bare_col_candidates:
        cand_lower = cand.lower().strip()
        if cand_lower in col_lookup:
            for table_name, col_name in col_lookup[cand_lower]:
                col_key = f"{table_name}.{col_name}"
                if col_key not in result["column_refs"]:
                    result["column_refs"][col_key] = {
                        "evidence_text": cand,
                        "db_value": None,
                    }

    # 提取地理/实体概念映射，如 "X is a name of district/county/city"
    geo_pattern = r"(\w[\w\s]*?)\s+is\s+(?:a\s+)?(?:the\s+)?name\s+of\s+(?:a\s+)?(\w+)"
    # 构建FK列集合：从schema元数据中动态判断，替代硬编码列名排除
    fk_col_set = set()
    for tname, tinfo in schema_data.get("tables", {}).items():
        for cname, cinfo in tinfo.get("columns", {}).items():
            if cinfo.get("is_fk"):
                fk_col_set.add(f"{tname}.{cname}".lower())

    # 构建inconsistent列对集合：只标记直接参与inconsistency的列对
    incons_pair_set = set()
    rc_data = schema_data.get("redundant_columns", {})
    for item in rc_data.get("inconsistency", []):
        # inconsistency列表格式：[col_a, col_b, fk_a, fk_b]
        # 排除FK列——FK列用于JOIN，不应参与不一致性判定
        data_cols = [c for c in item if "." in c and c.lower() not in fk_col_set]
        if len(data_cols) >= 2:
            incons_pair_set.add((data_cols[0].lower(), data_cols[1].lower()))
            incons_pair_set.add((data_cols[1].lower(), data_cols[0].lower()))

    # 基于schema元数据动态构建地理概念→列名映射，替代硬编码
    geo_col_map = {}
    for _tname, _tinfo in schema_data.get("tables", {}).items():
        for _cname, _cinfo in _tinfo.get("columns", {}).items():
            _cname_lower = _cname.lower().strip()
            _discovered_types = set()

            # 列名本身作为geo_type（如列名"city"→geo_type"city"）
            _discovered_types.add(_cname_lower)

            # 列名形如 "{X}_name" 或 "{X} name" → geo_type X
            _name_suffix_m = re.match(r"(\w+)[\s_]+name$", _cname_lower)
            if _name_suffix_m:
                _discovered_types.add(_name_suffix_m.group(1))

            # 从bird_column_description中提取geo_type
            _bird_desc = (_cinfo.get("bird_column_description") or "").lower().strip()
            if _bird_desc:
                _m = re.search(r"name\s+of\s+(?:the\s+)?(\w+)", _bird_desc)
                if _m:
                    _discovered_types.add(_m.group(1).strip())
                else:
                    _m = re.search(r"(\w+)\s+name", _bird_desc)
                    if _m:
                        _discovered_types.add(_m.group(1).strip())

            # 从bird_column_name中提取geo_type
            _bird_cname = (_cinfo.get("bird_column_name") or "").lower().strip()
            if _bird_cname:
                _discovered_types.add(_bird_cname)
                _name_suffix_m = re.match(r"(\w+)[\s_]+name$", _bird_cname)
                if _name_suffix_m:
                    _discovered_types.add(_name_suffix_m.group(1))

            for _gt in _discovered_types:
                if _gt not in geo_col_map:
                    geo_col_map[_gt] = []
                if _cname_lower not in geo_col_map[_gt]:
                    geo_col_map[_gt].append(_cname_lower)

    for m in re.finditer(geo_pattern, evidence, re.IGNORECASE):
        entity = m.group(1).strip()
        geo_type = m.group(2).strip().lower()
        target_cols = geo_col_map.get(geo_type, [])
        matched_geo_cols = []
        for tc in target_cols:
            tc_lower = tc.lower().strip()
            if tc_lower in col_lookup:
                for table_name, col_name in col_lookup[tc_lower]:
                    col_key = f"{table_name}.{col_name}"
                    if col_key not in result["column_refs"]:
                        matched_geo_cols.append(col_key)

        # 检查匹配到的列是否为离群列（与所有其他匹配列都不一致）
        for col_key in matched_geo_cols:
            col_key_lower = col_key.lower()
            other_cols = [other for other in matched_geo_cols if other != col_key]
            is_outlier = bool(other_cols) and all(
                (col_key_lower, other.lower()) in incons_pair_set
                for other in other_cols
            )
            if is_outlier:
                # 离群列放入avoid_columns，不放入column_refs
                result.setdefault("avoid_columns", []).append({
                    "column": col_key,
                    "reason": f"'{entity}' is a {geo_type}, but {col_key} has INCONSISTENT data with other tables — use a consistent column instead",
                })
            elif col_key not in result["column_refs"]:
                result["column_refs"][col_key] = {
                    "evidence_text": f"'{entity}' is a {geo_type}",
                    "db_value": entity,
                }

    return result


def compute_cell_value_linking(question: str, schema_data: dict, db_path: str) -> dict:
    q_tokens = _tokenize(question)
    cell_matches = {}

    try:
        conn = sqlite3.connect(db_path)
    except Exception as e:
        logger.warning("Cannot connect to DB for cell value linking: %s", e)
        return cell_matches

    try:
        for table_name, table_info in schema_data["tables"].items():
            for col_name, col_info in table_info["columns"].items():
                col_type = col_info.get("type", "TEXT").upper()
                bird_vm = col_info.get("bird_value_mapping")

                if bird_vm:
                    for display_val in bird_vm.values():
                        display_lower = display_val.lower()
                        for q_token in q_tokens:
                            if q_token in display_lower or display_lower in q_token:
                                key = f"{table_name}.{col_name}"
                                if key not in cell_matches:
                                    cell_matches[key] = {
                                        "match_type": "value_mapping",
                                        "matched_value": display_val,
                                        "db_value": None,
                                    }
                                for k, v in bird_vm.items():
                                    if v == display_val:
                                        cell_matches[key]["db_value"] = k
                                        break
                                break

                bird_vd = col_info.get("bird_value_description")
                if bird_vd and isinstance(bird_vd, str):
                    vd_mappings = _parse_value_description(bird_vd)
                    for db_val, display_val in vd_mappings:
                        display_lower = display_val.lower()
                        for q_token in q_tokens:
                            if q_token in display_lower or display_lower in q_token:
                                key = f"{table_name}.{col_name}"
                                if key not in cell_matches:
                                    cell_matches[key] = {
                                        "match_type": "value_mapping",
                                        "matched_value": display_val,
                                        "db_value": db_val,
                                    }
                                break

                distinct = col_info.get("distinct_values")
                if distinct and len(distinct) <= 50:
                    for dv in distinct:
                        dv_str = str(dv).lower().strip()
                        if not dv_str or dv_str in STOPWORDS:
                            continue
                        for q_token in q_tokens:
                            if q_token == dv_str:
                                key = f"{table_name}.{col_name}"
                                if key not in cell_matches:
                                    cell_matches[key] = {
                                        "match_type": "exact",
                                        "matched_value": str(dv),
                                        "db_value": str(dv),
                                    }
                                break

                    # 语义缩写映射：从列描述和 distinct_values 动态构建
                    col_desc_lower = (col_info.get("bird_column_description") or "").lower()
                    _abbreviation_map = {}
                    if any(kw in col_desc_lower or kw in col_name.lower() for kw in ["gender", "sex"]):
                        _abbreviation_map = {
                            "female": ["F", "f", "FEMALE", "female"],
                            "male": ["M", "m", "MALE", "male"],
                        }
                    for full_word, abbreviations in _abbreviation_map.items():
                        if full_word in q_tokens:
                            for abbr in abbreviations:
                                if any(str(dv).strip() == abbr for dv in distinct):
                                    key = f"{table_name}.{col_name}"
                                    if key not in cell_matches:
                                        cell_matches[key] = {
                                            "match_type": "value_mapping",
                                            "matched_value": full_word,
                                            "db_value": abbr,
                                        }
                                    break
                    continue

                if col_type in ("INTEGER", "REAL", "NUMERIC"):
                    for q_token in q_tokens:
                        try:
                            float(q_token)
                            key = f"{table_name}.{col_name}"
                            if key not in cell_matches:
                                cell_matches[key] = {
                                    "match_type": "numeric",
                                    "matched_value": q_token,
                                    "db_value": q_token,
                                }
                        except ValueError:
                            pass

    finally:
        conn.close()

    # 增强匹配：对问题中可能是专有名词的token，查数据库确认所属列
    # 识别问题中的专有名词：大写开头的词（排除句首词和常见词）
    _common_caps = {"how", "what", "which", "who", "when", "where", "why", "name",
                    "list", "give", "state", "tell", "find", "show", "count", "rank",
                    "please", "consider", "indicate", "provide"}
    proper_nouns = set()
    # 提取所有大写开头的词
    raw_words = question.split()
    cap_words = []
    for w in raw_words:
        clean = re.sub(r'[?,.!;:\'"()]', '', w)
        if clean and clean[0].isupper() and clean.lower() not in STOPWORDS and len(clean) > 2:
            cap_words.append(clean)
    # 将连续的大写开头词组合（如"Contra Costa", "Fresno Unified"）
    i = 0
    while i < len(cap_words):
        j = i + 1
        while j < len(cap_words):
            # 检查cap_words[i]和cap_words[j]在原句中是否相邻
            prev_pos = question.find(cap_words[j-1], question.find(cap_words[i]) if i == j-1 else 0)
            curr_pos = question.find(cap_words[j], prev_pos + len(cap_words[j-1]) if prev_pos >= 0 else 0)
            if curr_pos >= 0 and curr_pos - (prev_pos + len(cap_words[j-1])) <= 2:
                j += 1
            else:
                break
        # 添加组合词和单个词
        combo = " ".join(cap_words[i:j])
        if len(combo) > 2 and combo.lower() not in _common_caps:
            proper_nouns.add(combo)
        for k in range(i, j):
            if len(cap_words[k]) > 2 and cap_words[k].lower() not in _common_caps:
                proper_nouns.add(cap_words[k])
        i = j
    # 也提取引号中的值
    quoted = re.findall(r"'([^']+)'", question)
    proper_nouns.update(quoted)

    if proper_nouns:
        try:
            conn = sqlite3.connect(db_path)
            # 收集所有TEXT列（排除已有distinct_values匹配的列）
            already_matched_cols = set(cell_matches.keys())
            text_cols = []
            for table_name, table_info in schema_data["tables"].items():
                for col_name, col_info in table_info["columns"].items():
                    col_key = f"{table_name}.{col_name}"
                    col_type = col_info.get("type", "TEXT").upper()
                    if col_type == "TEXT" and col_key not in already_matched_cols:
                        text_cols.append((table_name, col_name, col_key))

            for noun in proper_nouns:
                noun_lower = noun.lower()
                # 跳过太短的词和常见词
                if noun_lower in STOPWORDS or len(noun_lower) < 3:
                    continue
                # 跳过纯数字
                try:
                    float(noun_lower)
                    continue
                except ValueError:
                    pass

                matches_for_noun = []
                for table_name, col_name, col_key in text_cols:
                    try:
                        row = conn.execute(
                            f'SELECT COUNT(*) FROM "{table_name}" WHERE "{col_name}" = ?',
                            (noun,),
                        ).fetchone()
                        if row[0] > 0:
                            matches_for_noun.append((col_key, row[0], noun))
                    except Exception:
                        pass

                # 精确匹配失败时，尝试模糊匹配（如 "Orange County" → "Orange"）
                if not matches_for_noun:
                    for table_name, col_name, col_key in text_cols:
                        try:
                            # 尝试 LIKE 匹配：数据库值包含问题中的词
                            row = conn.execute(
                                f'SELECT DISTINCT "{col_name}" FROM "{table_name}" WHERE "{col_name}" LIKE ? LIMIT 20',
                                (f"%{noun}%",),
                            ).fetchall()
                            if row:
                                # 只保留数据库值是问题词的子串或完全匹配的（排除数据库值比问题词长太多的情况）
                                valid_matches = []
                                for r in row:
                                    db_v = str(r[0])
                                    # 数据库值长度不超过问题词长度+5，避免匹配到过长的值
                                    if len(db_v) <= len(noun) + 5:
                                        valid_matches.append(r)
                                if valid_matches:
                                    # 找到最短匹配（最精确的值）
                                    best_match = min(valid_matches, key=lambda r: len(str(r[0])))
                                    db_val = best_match[0]
                                    count_row = conn.execute(
                                        f'SELECT COUNT(*) FROM "{table_name}" WHERE "{col_name}" = ?',
                                        (db_val,),
                                    ).fetchone()
                                    matches_for_noun.append((col_key, count_row[0], db_val))
                        except Exception:
                            pass

                if len(matches_for_noun) >= 1:
                    # 如果只匹配到一个列，直接标注
                    if len(matches_for_noun) == 1:
                        col_key, count, db_val = matches_for_noun[0]
                        cell_matches[col_key] = {
                            "match_type": "db_lookup",
                            "matched_value": noun,
                            "db_value": db_val,
                            "match_count": count,
                        }
                    else:
                        # 多个列匹配，标注所有匹配及其行数，帮助LLM判断
                        for col_key, count, db_val in matches_for_noun:
                            cell_matches[col_key] = {
                                "match_type": "db_lookup_ambiguous",
                                "matched_value": noun,
                                "db_value": db_val,
                                "match_count": count,
                            }
            conn.close()
        except Exception as e:
            logger.warning("DB lookup for proper nouns failed: %s", e)

    return cell_matches


def _expand_with_fk(
    matched_tables: set[str],
    matched_columns: set[str],
    schema_data: dict,
) -> tuple[set[str], set[str]]:
    expanded_tables = set(matched_tables)
    expanded_columns = set(matched_columns)

    changed = True
    while changed:
        changed = False
        for table_name in list(expanded_tables):
            if table_name not in schema_data["tables"]:
                continue
            table_info = schema_data["tables"][table_name]
            for col_name, col_info in table_info["columns"].items():
                fk_ref = col_info.get("fk_reference")
                if fk_ref:
                    ref_table = fk_ref.split(".")[0]
                    ref_col = fk_ref.split(".")[1] if "." in fk_ref else None
                    if ref_table not in expanded_tables:
                        expanded_tables.add(ref_table)
                        changed = True
                    fk_key = f"{table_name}.{col_name}"
                    if fk_key not in expanded_columns:
                        expanded_columns.add(fk_key)
                        changed = True
                    if ref_col and ref_table in schema_data["tables"]:
                        ref_key = f"{ref_table}.{ref_col}"
                        if ref_key not in expanded_columns:
                            expanded_columns.add(ref_key)
                            changed = True

                redundant = col_info.get("redundant_with")
                if redundant:
                    for r in redundant:
                        r_table = r.split(".")[0]
                        if r_table not in expanded_tables:
                            expanded_tables.add(r_table)
                            changed = True

    return expanded_tables, expanded_columns


def _find_bridge_tables(matched_tables: set[str], schema_data: dict) -> set[str]:
    """自动检测桥梁表：当两个匹配表之间没有直接FK路径时，找到连接它们的中间表。
    例如 financial 中 client 和 loan 之间需要 disp + account 作为桥梁"""
    all_tables = set(schema_data["tables"].keys())
    bridge_tables = set()

    table_lower_map = {t.lower(): t for t in all_tables}

    adj = {t: set() for t in all_tables}
    for tname, tinfo in schema_data["tables"].items():
        for cname, cinfo in tinfo["columns"].items():
            fk_ref = cinfo.get("fk_reference")
            if fk_ref:
                ref_table_raw = fk_ref.split(".")[0]
                ref_table = table_lower_map.get(ref_table_raw.lower(), ref_table_raw)
                adj[tname].add(ref_table)
                adj[ref_table].add(tname)

    # 对每对匹配表，检查是否有直接FK路径
    matched_list = list(matched_tables)
    for i in range(len(matched_list)):
        for j in range(i + 1, len(matched_list)):
            t1, t2 = matched_list[i], matched_list[j]
            # BFS找最短路径
            visited = {t1}
            queue = [(t1, [t1])]
            found_path = None
            while queue:
                current, path = queue.pop(0)
                if current == t2:
                    found_path = path
                    break
                for neighbor in adj.get(current, set()):
                    if neighbor not in visited:
                        visited.add(neighbor)
                        queue.append((neighbor, path + [neighbor]))

            if found_path and len(found_path) > 2:
                # 路径中的中间表就是桥梁表
                for bt in found_path[1:-1]:
                    if bt not in matched_tables:
                        bridge_tables.add(bt)

    return bridge_tables


def _get_col_sample_str(schema_data: dict, col_key: str) -> str:
    """获取列的样本值字符串，用于在rule_hints中帮助LLM确认DB值格式"""
    table_name, col_name = col_key.split(".", 1)
    tables = schema_data.get("tables", {})
    col_info = tables.get(table_name, {}).get("columns", {}).get(col_name, {})

    distinct = col_info.get("distinct_values")
    if distinct and len(distinct) <= 20:
        samples = [str(v) for v in distinct[:5] if v is not None]
        if samples:
            return ", ".join(samples)

    sample = col_info.get("sample_values")
    if sample:
        samples = [str(v) for v in sample[:5] if v is not None]
        if samples:
            return ", ".join(samples)

    return ""


def _compute_outlier_cols(schema_data: dict) -> set[str]:
    """基于inconsistency图自动识别离群列：与同一语义组中所有其他列都不一致，且组内其他列之间存在一致关系的列"""
    incons_graph = {}
    rc = schema_data.get("redundant_columns", {})
    for item in rc.get("inconsistency", []):
        if len(item) >= 2:
            col_a = item[0]
            col_b = item[1]
            incons_graph.setdefault(col_a, set()).add(col_b)
            incons_graph.setdefault(col_b, set()).add(col_a)

    # 构建一致性图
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
            # 离群列条件：与组内所有其他列都不一致，且其他列之间存在至少一对一致关系
            if other_in_group and other_in_group.issubset(incons_with):
                # 检查其他列之间是否存在一致关系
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


def _format_rule_hints(
    schema_linking: dict,
    cell_value_linking: dict,
    schema_data: dict,
    evidence_linking: dict | None = None,
) -> str:
    lines = []

    table_matches = schema_linking.get("table_matches", {})
    col_matches = schema_linking.get("column_matches", {})
    cell_matches = cell_value_linking

    if table_matches:
        lines.append("Table keyword matches:")
        for t, mtype in sorted(table_matches.items()):
            if mtype == "exact":
                lines.append(f"  {t} ⭐EXACT MATCH")
            else:
                lines.append(f"  {t} ({mtype})")

    if col_matches:
        lines.append("Column keyword matches:")
        for c, mtype in sorted(col_matches.items()):
            if mtype == "exact":
                lines.append(f"  {c} ⭐EXACT MATCH")
            else:
                lines.append(f"  {c} ({mtype})")

    # 精确匹配汇总：按表统计exact匹配数，帮助LLM识别最相关的表
    exact_by_table = {}
    for c, mtype in col_matches.items():
        if mtype == "exact":
            tname = c.split(".")[0]
            exact_by_table[tname] = exact_by_table.get(tname, 0) + 1
    if exact_by_table:
        lines.append("Exact column match summary (prefer tables with more ⭐ matches):")
        for t, cnt in sorted(exact_by_table.items(), key=lambda x: -x[1]):
            lines.append(f"  {t}: {cnt} exact match(es)")

    if cell_matches:
        lines.append("Cell value matches:")
        for c, info in sorted(cell_matches.items()):
            mtype = info["match_type"]
            matched = info["matched_value"]
            db_val = info.get("db_value", "")
            # 获取列的样本值，帮助LLM确认正确的DB值格式
            col_samples = _get_col_sample_str(schema_data, c)
            sample_hint = f" (column values look like: {col_samples})" if col_samples else ""
            if mtype == "value_mapping" and db_val:
                lines.append(f"  {c}: question mentions '{matched}' → DB value is '{db_val}'{sample_hint}")
            elif mtype == "db_lookup":
                count = info.get("match_count", 0)
                if matched != db_val:
                    lines.append(f"  {c}: question mentions '{matched}' → DB value is '{db_val}' ({count} rows){sample_hint}")
                else:
                    lines.append(f"  {c}: question mentions '{matched}' → use '{db_val}' in WHERE ({count} rows){sample_hint}")
            elif mtype == "db_lookup_ambiguous":
                count = info.get("match_count", 0)
                if matched != db_val:
                    lines.append(f"  {c}: question mentions '{matched}' → DB value is '{db_val}' ({count} rows) ⚠️ also found in other columns{sample_hint}")
                else:
                    lines.append(f"  {c}: question mentions '{matched}' → use '{db_val}' in WHERE ({count} rows) ⚠️ also found in other columns{sample_hint}")
            else:
                lines.append(f"  {c}: '{matched}' ({mtype}){sample_hint}")

    # 注入evidence中提取的列引用和值映射
    ev_refs = (evidence_linking or {}).get("column_refs", {})
    if ev_refs:
        lines.append("Evidence column references (MUST use these columns):")
        for col_key, info in sorted(ev_refs.items()):
            ev_text = info.get("evidence_text", "")
            db_val = info.get("db_value")
            if db_val:
                lines.append(f"  {col_key}: evidence says '{ev_text}' = '{db_val}'")
            else:
                lines.append(f"  {col_key}: evidence references this column ('{ev_text}')")

    # 注入需要避免的列（inconsistent离群列）
    avoid_cols = (evidence_linking or {}).get("avoid_columns", [])
    # 自动识别离群列（不依赖evidence）
    auto_outliers = _compute_outlier_cols(schema_data)
    # 合并：evidence linking识别的 + 算法自动识别的
    all_avoid = list(avoid_cols)
    for col_key in auto_outliers:
        if not any(ac["column"] == col_key for ac in all_avoid):
            all_avoid.append({
                "column": col_key,
                "reason": "inconsistent with ALL other redundant columns — use an alternative column instead",
            })
    if all_avoid:
        lines.append("⚠️ AVOID these columns (inconsistent data, use alternatives above):")
        for ac in all_avoid:
            lines.append(f"  {ac['column']}: {ac['reason']}")

    return "\n".join(lines) if lines else "(No rule-based matches found)"


def _build_filtered_schema(
    schema_data: dict,
    relevant_tables: set[str],
    relevant_columns: set[str],
    evidence_linking: dict | None = None,
    ablation_config: dict | None = None,
) -> str:
    abl = ablation_config or {}
    show_column_content = abl.get("column_content", True)
    show_struct_relation = abl.get("struct_relation", True)

    # 构建inconsistent redundant列映射：col_key -> 对应的inconsistent列
    incons_pairs = {}
    if show_struct_relation:
        rc = schema_data.get("redundant_columns", {})
        for item in rc.get("inconsistency", []):
            if len(item) >= 2:
                col_a = item[0]
                col_b = item[1]
                incons_pairs[col_a] = col_b
                incons_pairs[col_b] = col_a

    # 使用共享函数识别离群列
    outlier_cols = _compute_outlier_cols(schema_data)

    lines: list[str] = []
    lines.append(f"Database: {schema_data['db_id']}")
    lines.append("")

    cr = schema_data.get("cardinality_relationships", {})
    rc = schema_data.get("redundant_columns", {})

    for table_name, table_info in schema_data["tables"].items():
        if table_name not in relevant_tables:
            continue

        lines.append(f"Table: {table_name}")

        if show_struct_relation:
            pk_cols = table_info.get("primary_key", [])
            if pk_cols:
                lines.append(f"  Primary Key: {', '.join(pk_cols)}")

            ref_by = table_info.get("referenced_by", [])
            if ref_by:
                ref_filtered = [t for t in ref_by if t in relevant_tables]
                if ref_filtered:
                    lines.append(f"  Referenced By: {', '.join(ref_filtered)}")

            desc = table_info.get("description", "")
            if desc:
                lines.append(f"  Description: {desc}")

        lines.append("  Columns:")
        for col_name, col_info in table_info["columns"].items():
            col_key = f"{table_name}.{col_name}"
            is_relevant = col_key in relevant_columns
            is_pk = col_info.get("is_pk", False)
            is_fk = col_info.get("is_fk", False)

            if not is_relevant and not is_pk and not is_fk:
                continue

            parts = [f"    {col_name} ({col_info.get('type', 'TEXT')})"]
            annotations = []

            if is_pk:
                annotations.append("PK")
            if is_fk and col_info.get("fk_reference"):
                annotations.append(f"FK→{col_info['fk_reference']}")

            # ColumnContent 消融
            if show_column_content:
                category = col_info.get("llm_column_category")
                if category:
                    annotations.append(category)

                llm_fmt = col_info.get("llm_format_description")
                if llm_fmt:
                    cleaned = llm_fmt.replace("\r\n", " ").replace("\n", " ").strip()
                    annotations.append(cleaned)
            else:
                llm_fmt = None

            bird_desc = col_info.get("bird_column_description")
            if bird_desc and bird_desc.lower() != col_name.lower():
                cleaned = bird_desc.replace("\r\n", " ").replace("\n", " ").strip()
                if not llm_fmt or cleaned.lower() not in llm_fmt.lower():
                    annotations.append(f"desc:{cleaned}")

            bird_vd = col_info.get("bird_value_description")
            vd_mappings = _parse_value_description(str(bird_vd)) if bird_vd else []
            if vd_mappings:
                vm_dict = {db_val: display_val for db_val, display_val in vd_mappings}
                vm_str = json.dumps(vm_dict, ensure_ascii=False)
                if len(vm_str) > 300:
                    vm_str = vm_str[:297] + "..."
                annotations.append(f"values:{vm_str}")
                if bird_vd:
                    desc_lines = []
                    for line in str(bird_vd).split("\n"):
                        stripped = line.strip()
                        if not stripped:
                            continue
                        if re.match(r'^[•\-\*]\s*\d', stripped) or re.match(r'^\d+\s*[-–—=]', stripped):
                            continue
                        desc_lines.append(stripped)
                    if desc_lines:
                        cleaned_vd = " ".join(desc_lines).replace("\r\n", " ").strip()
                        if len(cleaned_vd) > 300:
                            cleaned_vd = cleaned_vd[:297] + "..."
                        if cleaned_vd and (not llm_fmt or cleaned_vd.lower() not in llm_fmt.lower()):
                            annotations.append(f"note:{cleaned_vd}")
            elif bird_vd:
                cleaned_vd = str(bird_vd).replace("\r\n", " ").replace("\n", " ").strip()
                if len(cleaned_vd) > 300:
                    cleaned_vd = cleaned_vd[:297] + "..."
                if not llm_fmt or cleaned_vd.lower() not in llm_fmt.lower():
                    annotations.append(f"note:{cleaned_vd}")

            bird_vm = col_info.get("bird_value_mapping")
            if bird_vm:
                vm_str = json.dumps(bird_vm, ensure_ascii=False)
                if len(vm_str) > 300:
                    vm_str = vm_str[:297] + "..."
                annotations.append(f"values:{vm_str}")
            elif not vd_mappings and show_column_content:
                distinct = col_info.get("distinct_values")
                if distinct and len(distinct) <= 30:
                    annotations.append(f"distinct:{json.dumps(distinct, ensure_ascii=False)}")

            if show_column_content:
                sample = col_info.get("sample_values")
                if sample and not bird_vm:
                    unique_count = col_info.get("distribution", {}).get("unique_count", 999)
                    n_samples = 8 if unique_count <= 60 else 3
                    s = json.dumps(sample[:n_samples], ensure_ascii=False)
                    annotations.append(f"sample:{s}")

                data_range = col_info.get("data_range")
                if data_range:
                    range_parts = []
                    for k in ["min", "max"]:
                        if k in data_range:
                            range_parts.append(f"{k}={data_range[k]}")
                    if range_parts:
                        annotations.append(f"range[{', '.join(range_parts)}]")

            # StructRelation 消融
            if show_struct_relation:
                redundant = col_info.get("redundant_with")
                if redundant:
                    annotations.append(_format_redundant_with(redundant))

            # 标记inconsistent redundant列
            col_key = f"{table_name}.{col_name}"
            redundant = col_info.get("redundant_with") or []
            if col_key in incons_pairs and len(redundant) < 2:
                pair_col = incons_pairs[col_key]
                annotations.append(f"⚠️INCONSISTENT with {pair_col}")

            # 标记evidence引用的列和离群列
            ev_refs = (evidence_linking or {}).get("column_refs", {})
            avoid_set = {ac["column"] for ac in (evidence_linking or {}).get("avoid_columns", [])}
            # 合并：evidence linking识别的离群列 + 算法自动识别的离群列
            is_outlier = col_key in outlier_cols or col_key in avoid_set
            if is_outlier:
                # 离群列标记为AVOID
                avoid_info = next((ac for ac in (evidence_linking or {}).get("avoid_columns", []) if ac["column"] == col_key), None)
                if avoid_info:
                    annotations.append(f"⛔AVOID: {avoid_info['reason']}")
                else:
                    # 算法自动识别的离群列
                    annotations.append(f"⛔AVOID: inconsistent with ALL other redundant columns — use an alternative column instead")
            elif col_key in ev_refs:
                ev_info = ev_refs[col_key]
                ev_text = ev_info.get("evidence_text", "")
                db_val = ev_info.get("db_value")
                if db_val:
                    annotations.append(f"📌EVIDENCE-REF: '{ev_text}' = '{db_val}'")
                else:
                    annotations.append(f"📌EVIDENCE-REF: '{ev_text}'")

            if not is_relevant and (is_pk or is_fk):
                annotations.append("[join-only]")

            if annotations:
                parts.append("  -- " + " | ".join(annotations))

            lines.append("".join(parts))

        lines.append("")

    if show_struct_relation:
        if cr.get("cardinality", {}).get("1:1"):
            lines.append("1:1 Relationships:")
            for pair in cr["cardinality"]["1:1"]:
                t1 = pair[0].split(".")[0]
                t2 = pair[1].split(".")[0]
                if t1 in relevant_tables and t2 in relevant_tables:
                    lines.append(f"  {pair[0]} ↔ {pair[1]}")
            lines.append("")

        if cr.get("cardinality", {}).get("N:1"):
            lines.append("N:1 Relationships:")
            for pair in cr["cardinality"]["N:1"]:
                t1 = pair[0].split(".")[0]
                t2 = pair[1].split(".")[0]
                if t1 in relevant_tables and t2 in relevant_tables:
                    lines.append(f"  {pair[0]} → {pair[1]}")
            lines.append("")

        cons = rc.get("consistency", [])
        if cons:
            lines.append("Consistent Redundant Columns (data is identical, use either freely):")
            for item in cons:
                t1 = item[0].split(".")[0]
                t2 = item[1].split(".")[0]
                if t1 in relevant_tables and t2 in relevant_tables:
                    lines.append(f"  {item[0]} ≡ {item[1]}")
            lines.append("")

        incons = rc.get("inconsistency", [])
        if incons:
            lines.append("Inconsistent Redundant Columns (data DIFFERS between tables — prefer the authoritative source):")
            for item in incons:
                t1 = item[0].split(".")[0]
                t2 = item[1].split(".")[0]
                if t1 in relevant_tables and t2 in relevant_tables:
                    lines.append(f"  {item[0]} ≈ {item[1]}")
            lines.append("")

    return "\n".join(lines)


def _build_single_table_schema(schema_data: dict, table_name: str, relevant_columns: set[str] | None = None, evidence_linking: dict | None = None, ablation_config: dict | None = None) -> str:
    """构建单个表的schema文本，用于滑动窗口"""
    abl = ablation_config or {}
    show_column_content = abl.get("column_content", True)
    show_struct_relation = abl.get("struct_relation", True)

    if table_name not in schema_data["tables"]:
        return ""
    table_info = schema_data["tables"][table_name]
    lines = [f"Table: {table_name}"]

    if show_struct_relation:
        pk_cols = table_info.get("primary_key", [])
        if pk_cols:
            lines.append(f"  Primary Key: {', '.join(pk_cols)}")

        ref_by = table_info.get("referenced_by", [])
        if ref_by:
            lines.append(f"  Referenced By: {', '.join(ref_by)}")

        desc = table_info.get("description", "")
        if desc:
            lines.append(f"  Description: {desc}")

    lines.append("  Columns:")
    for col_name, col_info in table_info["columns"].items():
        col_key = f"{table_name}.{col_name}"
        is_relevant = relevant_columns is None or col_key in relevant_columns
        is_pk = col_info.get("is_pk", False)
        is_fk = col_info.get("is_fk", False)

        if not is_relevant and not is_pk and not is_fk:
            continue

        parts = [f"    {col_name} ({col_info.get('type', 'TEXT')})"]
        annotations = []

        if is_pk:
            annotations.append("PK")
        if is_fk and col_info.get("fk_reference"):
            annotations.append(f"FK→{col_info['fk_reference']}")

        if show_column_content:
            category = col_info.get("llm_column_category")
            if category:
                annotations.append(category)

            llm_fmt = col_info.get("llm_format_description")
            if llm_fmt:
                annotations.append(llm_fmt.replace("\r\n", " ").replace("\n", " ").strip())
        else:
            llm_fmt = None

        bird_desc = col_info.get("bird_column_description")
        if bird_desc and bird_desc.lower() != col_name.lower():
            cleaned = bird_desc.replace("\r\n", " ").replace("\n", " ").strip()
            if not llm_fmt or cleaned.lower() not in llm_fmt.lower():
                annotations.append(f"desc:{cleaned}")

        bird_vd = col_info.get("bird_value_description")
        vd_mappings = _parse_value_description(str(bird_vd)) if bird_vd else []
        if vd_mappings:
            vm_dict = {db_val: display_val for db_val, display_val in vd_mappings}
            vm_str = json.dumps(vm_dict, ensure_ascii=False)
            if len(vm_str) > 300:
                vm_str = vm_str[:297] + "..."
            annotations.append(f"values:{vm_str}")
        elif bird_vd:
            cleaned_vd = str(bird_vd).replace("\r\n", " ").replace("\n", " ").strip()
            if len(cleaned_vd) > 300:
                cleaned_vd = cleaned_vd[:297] + "..."
            if not llm_fmt or cleaned_vd.lower() not in llm_fmt.lower():
                annotations.append(f"note:{cleaned_vd}")

        bird_vm = col_info.get("bird_value_mapping")
        if bird_vm:
            vm_str = json.dumps(bird_vm, ensure_ascii=False)
            if len(vm_str) > 300:
                vm_str = vm_str[:297] + "..."
            annotations.append(f"values:{vm_str}")
        elif not vd_mappings and show_column_content:
            distinct = col_info.get("distinct_values")
            if distinct and len(distinct) <= 30:
                annotations.append(f"distinct:{json.dumps(distinct, ensure_ascii=False)}")

        if show_column_content:
            sample = col_info.get("sample_values")
            if sample and not bird_vm:
                unique_count = col_info.get("distribution", {}).get("unique_count", 999)
                n_samples = 8 if unique_count <= 60 else 3
                s = json.dumps(sample[:n_samples], ensure_ascii=False)
                annotations.append(f"sample:{s}")

            data_range = col_info.get("data_range")
            if data_range:
                range_parts = []
                for k in ["min", "max"]:
                    if k in data_range:
                        range_parts.append(f"{k}={data_range[k]}")
                if range_parts:
                    annotations.append(f"range[{', '.join(range_parts)}]")

        if show_struct_relation:
            redundant = col_info.get("redundant_with")
            if redundant:
                annotations.append(_format_redundant_with(redundant))

        ev_refs = (evidence_linking or {}).get("column_refs", {})
        avoid_set = {ac["column"] for ac in (evidence_linking or {}).get("avoid_columns", [])}
        outlier_cols = _compute_outlier_cols(schema_data)
        is_outlier = col_key in outlier_cols or col_key in avoid_set
        if is_outlier:
            avoid_info = next((ac for ac in (evidence_linking or {}).get("avoid_columns", []) if ac["column"] == col_key), None)
            if avoid_info:
                annotations.append(f"⛔AVOID: {avoid_info['reason']}")
            else:
                annotations.append("⛔AVOID: inconsistent with ALL other redundant columns")
        elif col_key in ev_refs:
            ev_info = ev_refs[col_key]
            ev_text = ev_info.get("evidence_text", "")
            db_val = ev_info.get("db_value")
            if db_val:
                annotations.append(f"📌EVIDENCE-REF: '{ev_text}' = '{db_val}'")
            else:
                annotations.append(f"📌EVIDENCE-REF: '{ev_text}'")

        if not is_relevant and (is_pk or is_fk):
            annotations.append("[join-only]")

        if annotations:
            parts.append("  -- " + " | ".join(annotations))
        lines.append("".join(parts))

    lines.append("")
    return "\n".join(lines)


def _split_schema_into_windows(
    schema_data: dict,
    matched_tables: set[str],
    matched_columns: set[str],
    evidence_linking: dict | None,
    window_tokens: int,
    ablation_config: dict | None = None,
) -> list[str]:
    """将schema按token预算分成多个窗口，每个窗口包含一部分表的schema文本。
    优先包含prefilter匹配到的表，然后按FK关系添加相邻表。
    """
    all_tables = list(schema_data["tables"].keys())

    # 按优先级排序表：先放匹配到的表，再放与匹配表有FK关系的表，最后放其他表
    priority_tables = []
    fk_related = set()
    for t in matched_tables:
        if t in schema_data["tables"]:
            priority_tables.append(t)
            for cn, ci in schema_data["tables"][t].get("columns", {}).items():
                fk_ref = ci.get("fk_reference", "") or ci.get("fk_references", "")
                if fk_ref:
                    ref_table = fk_ref.split(".")[0] if "." in fk_ref else ""
                    if ref_table in schema_data["tables"] and ref_table not in matched_tables:
                        fk_related.add(ref_table)
                if ci.get("is_pk"):
                    for t2 in all_tables:
                        if t2 in schema_data["tables"] and t2 != t:
                            for cn2, ci2 in schema_data["tables"][t2].get("columns", {}).items():
                                fk2 = ci2.get("fk_reference", "") or ci2.get("fk_references", "")
                                if fk2 and fk2.split(".")[0].lower() == t.lower():
                                    fk_related.add(t2)

    remaining = [t for t in all_tables if t not in priority_tables and t not in fk_related]
    ordered_tables = priority_tables + sorted(fk_related) + remaining

    windows = []
    current_window_parts = []
    current_tokens = 0

    for table_name in ordered_tables:
        table_schema = _build_single_table_schema(schema_data, table_name, matched_columns, evidence_linking, ablation_config=ablation_config)
        table_tokens = count_tokens(table_schema)

        if current_tokens + table_tokens > window_tokens and current_window_parts:
            windows.append("\n".join(current_window_parts))
            current_window_parts = []
            current_tokens = 0

        current_window_parts.append(table_schema)
        current_tokens += table_tokens

    if current_window_parts:
        windows.append("\n".join(current_window_parts))

    return windows


def _call_llm_for_schema_linking(prompt: str, step_name: str = "schema_linking") -> dict | str:
    """调用LLM进行schema linking，解析JSON输出"""
    log_llm_io(step_name, "input", prompt)
    content = invoke_llm_with_retry(prompt, temperature=AGENT_TEMPERATURES["schema_retriever"])

    if content.startswith("```"):
        first_newline = content.index("\n") + 1
        last_backtick = content.rfind("```")
        content = content[first_newline:last_backtick].strip()

    try:
        parsed = json.loads(content)
    except json.JSONDecodeError:
        json_match = re.search(r'\{[\s\S]*\}', content)
        if json_match:
            try:
                parsed = json.loads(json_match.group())
                logger.info("Extracted JSON from LLM output via regex")
            except json.JSONDecodeError:
                logger.warning("LLM output contains JSON-like block but still not valid JSON")
                parsed = content
        else:
            logger.warning("LLM output is not valid JSON, storing as raw string")
            parsed = content

    if isinstance(parsed, dict):
        tables = parsed.get("relevant_tables", [])
        t_names = [t.get("table_name", "?") for t in tables if isinstance(t, dict)]
        summary = f"{len(t_names)} tables: {', '.join(t_names)}"
        log_llm_io(step_name, "output", json.dumps(parsed, ensure_ascii=False, indent=2), summary)
    else:
        log_llm_io(step_name, "output", str(parsed))

    return parsed


def _build_parsed_from_prefilter(expanded_tables: set[str], expanded_columns: set[str], schema_data: dict) -> dict:
    relevant_tables = []
    for t_name in sorted(expanded_tables):
        if t_name in schema_data["tables"]:
            t_info = schema_data["tables"][t_name]
            all_cols = list(t_info.get("columns", {}).keys())
            join_cols = [c for c, ci in t_info.get("columns", {}).items() if ci.get("is_pk") or ci.get("is_fk")]
            relevant_tables.append({
                "table_name": t_name,
                "columns": all_cols[:10],
                "join_columns": join_cols,
                "reason": "Pre-filter (no LLM linking)",
            })
    return {"relevant_tables": relevant_tables, "join_paths": []}


def schema_retriever_node(state: AgentState) -> dict:
    if should_stop():
        raise StopExecution()

    question = state.get("question", "")
    evidence = state.get("evidence", "")
    db_id = state.get("db_id", "")
    dataset_key = state.get("dataset_key", "")
    ablation = state.get("ablation_config", {})

    schema_data = load_enhanced_schema(db_id)

    schema_linking = compute_schema_linking(question, schema_data)

    db_path = get_db_sqlite_path(db_id)
    cell_value_linking = {}
    if ablation.get("cell_value_linking", True) and db_path.exists():
        cell_value_linking = compute_cell_value_linking(question, schema_data, str(db_path))
    elif not ablation.get("cell_value_linking", True):
        logger.info("[schema_retriever] Skipped cell_value_linking (ablation)")

    matched_tables = set(schema_linking["table_matches"].keys())
    matched_columns = set(schema_linking["column_matches"].keys())

    for col_key in cell_value_linking:
        matched_columns.add(col_key)
        table = col_key.split(".")[0]
        matched_tables.add(table)

    ev_col_refs = None
    if evidence:
        ev_linking = compute_schema_linking(evidence, schema_data)
        matched_tables.update(ev_linking["table_matches"].keys())
        matched_columns.update(ev_linking["column_matches"].keys())

        if ablation.get("evidence_linking", True):
            ev_col_refs = compute_evidence_linking(evidence, schema_data)
            for col_key in ev_col_refs.get("column_refs", {}):
                matched_columns.add(col_key)
                table = col_key.split(".")[0]
                matched_tables.add(table)
            for ac in ev_col_refs.get("avoid_columns", []):
                col_key = ac["column"]
                matched_columns.add(col_key)
                table = col_key.split(".")[0]
                matched_tables.add(table)
        else:
            logger.info("[schema_retriever] Skipped evidence_linking (ablation)")

    auto_outliers = _compute_outlier_cols(schema_data)
    for col_key in auto_outliers:
        matched_columns.add(col_key)
        table = col_key.split(".")[0]
        matched_tables.add(table)

    if ablation.get("fk_expansion", True):
        expanded_tables, expanded_columns = _expand_with_fk(
            matched_tables, matched_columns, schema_data
        )

        bridge_tables = _find_bridge_tables(expanded_tables, schema_data)
        if bridge_tables:
            logger.info("[schema_retriever] Auto-detected bridge tables: %s", bridge_tables)
            expanded_tables.update(bridge_tables)
            for bt in bridge_tables:
                if bt in schema_data["tables"]:
                    for col_name, col_info in schema_data["tables"][bt]["columns"].items():
                        if col_info.get("is_pk") or col_info.get("is_fk"):
                            expanded_columns.add(f"{bt}.{col_name}")
    else:
        logger.info("[schema_retriever] Skipped FK expansion + bridge table (ablation)")
        expanded_tables = matched_tables
        expanded_columns = matched_columns

    for t in expanded_tables:
        if t in schema_data["tables"]:
            for col_name, col_info in schema_data["tables"][t]["columns"].items():
                if col_info.get("is_pk") or col_info.get("is_fk"):
                    expanded_columns.add(f"{t}.{col_name}")

    rule_hints = _format_rule_hints(schema_linking, cell_value_linking, schema_data, ev_col_refs)

    if expanded_tables:
        schema_text = _build_filtered_schema(schema_data, expanded_tables, expanded_columns, ev_col_refs, ablation_config=ablation)
    else:
        schema_text = format_schema_for_linking(schema_data, ablation_config=ablation)

    if not ablation.get("schema_linking", True):
        logger.info("[schema_retriever] Skipped LLM schema_linking (ablation), using pre-filter results")
        parsed = _build_parsed_from_prefilter(expanded_tables, expanded_columns, schema_data)
        records = state.get("llm_io_records", [])
        t_names = [t.get("table_name", "?") for t in parsed.get("relevant_tables", []) if isinstance(t, dict)]
        summary = f"{len(t_names)} tables (pre-filter only): {', '.join(t_names)}"
        log_llm_io("schema_linking", "output", json.dumps(parsed, ensure_ascii=False, indent=2), summary)
        record_llm_io(records, "schema_linking", "(skipped - ablation)", json.dumps(parsed, ensure_ascii=False))
        return {"relevant_schema": parsed, "raw_schema": schema_data, "llm_io_records": records}

    prompt = get_prompt("schema_retrieval", dataset_key).format(
        question=question,
        evidence=evidence if evidence else "(No external evidence provided)",
        schema_text=schema_text,
        rule_hints=rule_hints,
    )

    prompt_tokens = count_tokens(prompt)
    rot_config = get_prompt_rot_config()
    max_tokens = rot_config["schema_linking_max_tokens"]
    window_tokens = rot_config["schema_linking_window_tokens"]

    if prompt_tokens <= max_tokens:
        # prompt未超过rot阈值，使用单次调用
        logger.info("[schema_retriever] Single call: db=%s, prompt_tokens=%d (threshold=%d)",
                     db_id, prompt_tokens, max_tokens)
        parsed = _call_llm_for_schema_linking(prompt, "schema_linking")
        records = state.get("llm_io_records", [])
        # record_llm_io 移到安全网之后，确保记录安全网修改后的最终结果
    else:
        # prompt超过rot阈值，使用滑动窗口
        logger.info("[schema_retriever] Sliding window: db=%s, prompt_tokens=%d > threshold=%d, window=%d",
                     db_id, prompt_tokens, max_tokens, window_tokens)

        windows = _split_schema_into_windows(
            schema_data, matched_tables, matched_columns, ev_col_refs, window_tokens, ablation_config=ablation
        )
        logger.info("[schema_retriever] Split into %d windows", len(windows))

        # 第一轮：每个窗口独立选择
        all_selected_tables = []
        all_selected_columns = []
        all_join_paths = []
        records = state.get("llm_io_records", [])

        for win_idx, win_schema in enumerate(windows):
            # 后续窗口携带之前窗口的选择结果
            prev_selection = ""
            if all_selected_tables:
                prev_tables_str = json.dumps(all_selected_tables, ensure_ascii=False)
                prev_selection = f"\n## Previously Selected Tables (from earlier windows)\n{prev_tables_str}\n"

            win_prompt = get_prompt("schema_retrieval", dataset_key).format(
                question=question,
                evidence=evidence if evidence else "(No external evidence provided)",
                schema_text=win_schema,
                rule_hints=rule_hints,
            )
            # 在prompt中插入之前窗口的选择结果
            if prev_selection:
                win_prompt = win_prompt.replace(
                    "## Schema\n",
                    prev_selection + "\n## Schema\n",
                    1
                )

            step_name = f"schema_linking_w{win_idx+1}"
            win_parsed = _call_llm_for_schema_linking(win_prompt, step_name)

            if isinstance(win_parsed, str):
                record_llm_io(records, step_name, win_prompt, win_parsed)
                continue

            record_llm_io(records, step_name, win_prompt, json.dumps(win_parsed, ensure_ascii=False))

            # 收集这个窗口选择的表
            for t in win_parsed.get("relevant_tables", []):
                if isinstance(t, dict):
                    tname = t.get("table_name", "")
                    if tname and not any(et.get("table_name") == tname for et in all_selected_tables):
                        all_selected_tables.append(t)
                        cols = t.get("columns", [])
                        for c in cols:
                            all_selected_columns.append(f"{tname}.{c}")
                        join_cols = t.get("join_columns", [])
                        for jc in join_cols:
                            all_selected_columns.append(f"{tname}.{jc}")

            for jp in win_parsed.get("join_paths", []):
                jp_key = json.dumps(jp, sort_keys=True)
                if not any(json.dumps(existing, sort_keys=True) == jp_key for existing in all_join_paths):
                    all_join_paths.append(jp)

        # 合并所有窗口的结果
        parsed = {
            "relevant_tables": all_selected_tables,
            "join_paths": all_join_paths,
        }
        logger.info("[schema_retriever] Sliding window result: %d tables selected across %d windows",
                     len(all_selected_tables), len(windows))

    # 表安全网：补回LLM漏选的、对连接路径必要的表
    if isinstance(parsed, dict) and ablation.get("safety_net", True):
        selected_tables = set()
        for t in parsed.get("relevant_tables", []):
            if isinstance(t, dict):
                tname = t.get("table_name", "")
                selected_tables.add(tname)
                selected_tables.add(tname.lower())
            elif isinstance(t, str):
                selected_tables.add(t)
                selected_tables.add(t.lower())

        logger.info("[schema_retriever] Safety net: db=%s, selected=%s, matched=%s, expanded_count=%d",
                     db_id, selected_tables, matched_tables, len(expanded_tables))

        # 安全网：补回所有expanded_tables中被LLM漏选的表
        # expanded_tables = 预过滤匹配 + FK扩展 + 桥梁表检测，都有合理理由出现
        missing_expanded = set()
        selected_lower = {s.lower() for s in selected_tables}
        for et in expanded_tables:
            if et not in selected_tables and et.lower() not in selected_lower:
                missing_expanded.add(et)

        all_missing = missing_expanded
        if all_missing:
            logger.info("[schema_retriever] Safety net: auto-including missed tables (%s): %s",
                        db_id, all_missing)
            for mt in sorted(all_missing):
                if mt in schema_data["tables"]:
                    t_info = schema_data["tables"][mt]
                    cols = list(t_info.get("columns", {}).keys())
                    join_cols = []
                    for cn, ci in t_info.get("columns", {}).items():
                        if ci.get("is_pk") or ci.get("is_fk"):
                            join_cols.append(cn)
                    reason = "Auto-included (expanded_tables safety net)"
                    parsed.setdefault("relevant_tables", []).append({
                        "table_name": mt,
                        "columns": cols[:10],
                        "join_columns": join_cols,
                        "reason": reason
                    })
    elif isinstance(parsed, dict) and not ablation.get("safety_net", True):
        logger.info("[schema_retriever] Skipped safety_net (ablation)")

    # 在安全网之后记录最终结果到JSONL
    if isinstance(parsed, dict):
        tables = parsed.get("relevant_tables", [])
        t_names = [t.get("table_name", "?") for t in tables if isinstance(t, dict)]
        summary = f"{len(t_names)} tables: {', '.join(t_names)}"
        log_llm_io("schema_linking", "output", json.dumps(parsed, ensure_ascii=False, indent=2), summary)
        record_llm_io(records, "schema_linking", prompt, json.dumps(parsed, ensure_ascii=False))
    else:
        log_llm_io("schema_linking", "output", str(parsed))
        record_llm_io(records, "schema_linking", prompt, str(parsed))

    return {"relevant_schema": parsed, "raw_schema": schema_data, "llm_io_records": records}
