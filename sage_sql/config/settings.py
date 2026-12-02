import itertools
import logging
import os
import time
from pathlib import Path

from dotenv import load_dotenv
from langchain_core.messages import HumanMessage
from langchain_openai import ChatOpenAI
import tiktoken

_dotenv_path = Path(__file__).resolve().parents[2] / ".env"
load_dotenv(_dotenv_path)

logger = logging.getLogger(__name__)

MAX_RETRIES = 5
BASE_DELAY = 10


def _env(name: str, default: str = "") -> str:
    """Read SAGE_SQL_* with legacy SLIDESQL_* fallback."""
    val = os.getenv(name)
    if val is not None and val != "":
        return val
    if name.startswith("SAGE_SQL_"):
        legacy = "SLIDESQL_" + name[len("SAGE_SQL_"):]
        legacy_val = os.getenv(legacy)
        if legacy_val is not None and legacy_val != "":
            return legacy_val
    return default

AGENT_TEMPERATURES = {
    "schema_retriever": 0,
    "column_disambiguator": 0,
    "sql_generation": 0,
    "sql_revision": 0,
    "sql_validator": 0,
    "reflection": 0,
}

LLM_MODEL_CONFIG = {
    "deepseek-ai/DeepSeek-V3.1-Terminus": {
        "max_context_tokens": 65536,
        "tokenizer_name": "cl100k_base",
    },
    "deepseek-ai/DeepSeek-V3": {
        "max_context_tokens": 65536,
        "tokenizer_name": "cl100k_base",
    },
    "Qwen/Qwen3-Coder-30B-A3B-Instruct": {
        "max_context_tokens": 256000,
        "tokenizer_name": "cl100k_base",
    },
    "Qwen/Qwen2.5-7B-Instruct": {
        "max_context_tokens": 32000,
        "tokenizer_name": "cl100k_base",
    },
    "gpt-4o": {
        "max_context_tokens": 128000,
        "tokenizer_name": "o200k_base",
    },
    "gpt-4o-mini": {
        "max_context_tokens": 128000,
        "tokenizer_name": "o200k_base",
    },
    "qwen3.5-plus-2026-04-20-51d4b322d37a-052502": {
        "max_context_tokens": 131072,
        "tokenizer_name": "cl100k_base",
    },
    "qwen3.6-plus-2026-04-02-15518e0fc994-052501": {
        "max_context_tokens": 131072,
        "tokenizer_name": "cl100k_base",
    },
}

LLM_PROVIDERS = {}

def _init_providers():
    raw = os.getenv("LLM_PROVIDERS", "")
    if raw:
        for entry in raw.split(","):
            entry = entry.strip()
            if not entry:
                continue
            parts = entry.split(":")
            if len(parts) >= 3:
                name = parts[0]
                LLM_PROVIDERS[name] = {
                    "base_url": parts[1],
                    "api_key": parts[2],
                }
    if not LLM_PROVIDERS:
        LLM_PROVIDERS["siliconflow"] = {
            "base_url": _env("SAGE_SQL_LLM_BASE_URL", "https://api.siliconflow.cn/v1"),
            "api_key": _env("SAGE_SQL_LLM_API_KEY") or _env("SAGE_SQL_LLM_API_KEYS").split(",")[0].strip(),
        }
    bailian_key = os.getenv("BAILIAN_LLM_API_KEY", "")
    if bailian_key:
        LLM_PROVIDERS["bailian"] = {
            "base_url": os.getenv("BAILIAN_LLM_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1"),
            "api_key": bailian_key,
        }
    sharedchat_key = os.getenv("SHAREDCHAT_LLM_API_KEY", "")
    if sharedchat_key:
        LLM_PROVIDERS["sharedchat"] = {
            "base_url": os.getenv("SHAREDCHAT_LLM_BASE_URL", "https://new.sharedchat.cc/codex/v1"),
            "api_key": sharedchat_key,
        }

_init_providers()

DEFAULT_MODEL_CONFIG = {
    "max_context_tokens": 1600000,
    "tokenizer_name": "cl100k_base",
}

# 运行时覆盖：用户可通过前端/API设置
_runtime_max_context_tokens: int | None = None


def set_max_context_tokens(value: int | None):
    """设置运行时max_context_tokens覆盖值"""
    global _runtime_max_context_tokens
    _runtime_max_context_tokens = value

_runtime_model: str | None = None
_runtime_base_url: str | None = None
_runtime_api_key: str | None = None


def set_runtime_model(value: str | None):
    global _runtime_model
    _runtime_model = value


def set_runtime_base_url(value: str | None):
    global _runtime_base_url
    _runtime_base_url = value


def set_runtime_api_key(value: str | None):
    global _runtime_api_key
    _runtime_api_key = value


def get_runtime_base_url() -> str | None:
    return _runtime_base_url


def get_runtime_api_key() -> str | None:
    return _runtime_api_key


PROMPT_ROT_CONFIG = {
    "schema_linking_max_tokens": 8000,
    "schema_linking_window_tokens": 5000,
    "sql_generation_max_tokens": 10000,
}

_runtime_prompt_rot_config: dict = {}


def set_prompt_rot_config(overrides: dict | None):
    global _runtime_prompt_rot_config
    if overrides:
        _runtime_prompt_rot_config = {k: v for k, v in overrides.items() if v is not None}
    else:
        _runtime_prompt_rot_config = {}


def _compute_dynamic_rot_config() -> dict:
    max_ctx = get_max_context_tokens()
    threshold = int(max_ctx * 0.40)
    window = int(max_ctx * 0.25)
    return {
        "schema_linking_max_tokens": threshold,
        "schema_linking_window_tokens": window,
        "sql_generation_max_tokens": threshold,
    }


def get_prompt_rot_config() -> dict:
    base = _compute_dynamic_rot_config()
    base.update(_runtime_prompt_rot_config)
    return base

_tokenizer_cache: dict[str, tiktoken.Encoding] = {}


def _get_current_model() -> str:
    if _runtime_model:
        return _runtime_model
    return _env("SAGE_SQL_LLM_MODEL", "deepseek-ai/DeepSeek-V3.1-Terminus")


def _get_model_config() -> dict:
    model = _get_current_model()
    return LLM_MODEL_CONFIG.get(model, DEFAULT_MODEL_CONFIG)


def count_tokens(text: str) -> int:
    """计算文本的token数"""
    config = _get_model_config()
    tokenizer_name = config["tokenizer_name"]
    if tokenizer_name not in _tokenizer_cache:
        _tokenizer_cache[tokenizer_name] = tiktoken.get_encoding(tokenizer_name)
    tokenizer = _tokenizer_cache[tokenizer_name]
    return len(tokenizer.encode(text))


def get_max_context_tokens() -> int:
    if _runtime_max_context_tokens is not None:
        return _runtime_max_context_tokens
    env_val = _env("SAGE_SQL_LLM_MAX_TOKENS", "")
    if env_val:
        return int(env_val)
    return _get_model_config()["max_context_tokens"]


def _load_api_keys() -> list[str]:
    keys_str = _env("SAGE_SQL_LLM_API_KEYS", "")
    keys = [k.strip() for k in keys_str.split(",") if k.strip()]
    if not keys:
        single = _env("SAGE_SQL_LLM_API_KEY", "")
        if single:
            keys = [single]
    return keys


_api_keys = _load_api_keys()
_key_cycle = itertools.cycle(_api_keys)
_key_index = 0


def _next_key() -> str:
    global _key_index
    key = next(_key_cycle)
    _key_index = (_key_index + 1) % len(_api_keys)
    short = key[:8] + "..." + key[-4:]
    logger.info("Using API key: %s (%d/%d)", short, _key_index, len(_api_keys))
    return key


def _is_responses_api_provider(base_url: str) -> bool:
    return "sharedchat" in base_url.lower()


def get_llm(
    model: str | None = None,
    base_url: str | None = None,
    temperature: float = 0.1,
    **kwargs,
) -> ChatOpenAI:
    resolved_base_url = base_url or _runtime_base_url or _env("SAGE_SQL_LLM_BASE_URL", "https://api.siliconflow.cn/v1")
    if _runtime_api_key:
        resolved_api_key = _runtime_api_key
    else:
        resolved_api_key = _next_key()
    resolved_model = model or _get_current_model()

    if _is_responses_api_provider(resolved_base_url):
        from sage_sql.config.responses_api_llm import ChatOpenAIResponsesAPI
        return ChatOpenAIResponsesAPI(
            base_url=resolved_base_url,
            api_key=resolved_api_key,
            model=resolved_model,
            temperature=temperature,
        )

    return ChatOpenAI(
        model=resolved_model,
        base_url=resolved_base_url,
        api_key=resolved_api_key,
        temperature=temperature,
        **kwargs,
    )


def _wait_if_paused() -> None:
    """如果当前处于暂停状态，阻塞等待直到恢复或停止。

    通过 lazy import server.run_state 避免循环依赖。
    """
    from sage_sql.agents.state import StopExecution
    from sage_sql.stop_event import should_stop

    try:
        from server import run_state, RunStatus
    except ImportError:
        return

    while run_state["status"] == RunStatus.PAUSED:
        if should_stop():
            raise StopExecution()
        time.sleep(0.3)


def _interruptible_sleep(seconds: float, check_stop: bool = False, check_pause: bool = False, interval: float = 0.2) -> None:
    """可中断的 sleep，每 interval 秒检查一次 stop/pause 信号。

    Args:
        seconds: 总休眠时间
        check_stop: 是否在休眠期间检查 should_stop()
        check_pause: 是否在休眠期间检查暂停状态（run_state PAUSED）
        interval: 检查间隔，默认 0.2 秒
    """
    from sage_sql.agents.state import StopExecution
    from sage_sql.stop_event import should_stop

    end = time.time() + seconds
    while time.time() < end:
        if check_stop and should_stop():
            raise StopExecution()
        if check_pause:
            try:
                from server import run_state, RunStatus
                while run_state["status"] == RunStatus.PAUSED:
                    time.sleep(0.3)
                    if should_stop():
                        raise StopExecution()
            except ImportError:
                pass
        time.sleep(min(interval, end - time.time()))


def invoke_llm_with_retry(prompt: str, max_retries: int = MAX_RETRIES, base_delay: float = BASE_DELAY, temperature: float | None = None) -> str:
    """带指数退避重试的LLM调用，处理429 rate limit和其他临时错误

    支持 stop 信号：每次尝试前和重试等待期间均检查 should_stop()，
    收到停止信号时立即抛出 StopExecution，避免多并发场景下长时间无法停止。
    """
    from sage_sql.agents.state import StopExecution
    from sage_sql.stop_event import should_stop

    if should_stop():
        raise StopExecution()
    _wait_if_paused()

    llm = get_llm(temperature=temperature if temperature is not None else 0.1)
    messages = [HumanMessage(content=prompt)]

    for attempt in range(max_retries):
        if should_stop():
            raise StopExecution()
        _wait_if_paused()
        try:
            response = llm.invoke(messages)
            if should_stop():
                raise StopExecution()
            return response.content.strip()
        except StopExecution:
            raise
        except Exception as e:
            error_str = str(e)
            is_rate_limit = "429" in error_str or "rate" in error_str.lower() or "tpm" in error_str.lower()
            is_server_error = "5" in error_str[:1] and error_str[0].isdigit()

            if is_rate_limit or is_server_error:
                delay = base_delay * (2 ** attempt)
                logger.warning(
                    "LLM API error (attempt %d/%d): %s. Retrying in %.1fs...",
                    attempt + 1, max_retries, error_str[:100], delay
                )
                _interruptible_sleep(delay, check_stop=True)
                if should_stop():
                    raise StopExecution()
                llm = get_llm(temperature=temperature if temperature is not None else 0.1)
            else:
                logger.error("LLM API non-retryable error: %s", error_str[:200])
                raise

    raise RuntimeError(f"LLM API failed after {max_retries} retries")
