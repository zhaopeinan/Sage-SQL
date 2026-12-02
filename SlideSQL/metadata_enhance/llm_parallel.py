"""Utilities for parallel LLM calls with key rotation."""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass

from openai import OpenAI


@dataclass(frozen=True)
class LLMCallConfig:
    api_key: str
    base_url: str
    model: str
    key_index: int


class LLMKeyRotator:
    """Thread-safe key rotator for round-robin LLM requests."""

    def __init__(self, api_keys: list[str], base_url: str, model: str) -> None:
        self._api_keys = api_keys if api_keys else [""]
        self.base_url = base_url
        self.model = model
        self._idx = 0
        self._lock = threading.Lock()

    @classmethod
    def from_env(
        cls,
        *,
        default_base_url: str = "https://api.siliconflow.cn/v1",
        default_model: str = "deepseek-ai/DeepSeek-V3.1-Terminus",
    ) -> "LLMKeyRotator":
        api_keys_str = os.getenv("SLIDESQL_LLM_API_KEYS", "")
        keys = [k.strip() for k in api_keys_str.split(",") if k.strip()]
        if not keys:
            single = os.getenv("SLIDESQL_LLM_API_KEY", "").strip()
            if single:
                keys = [single]

        base_url = os.getenv("SLIDESQL_LLM_BASE_URL", default_base_url)
        model = os.getenv("SLIDESQL_LLM_MODEL", default_model)
        return cls(keys, base_url, model)

    @property
    def key_count(self) -> int:
        return len(self._api_keys)

    def next_config(self) -> LLMCallConfig:
        with self._lock:
            idx = self._idx
            self._idx = (self._idx + 1) % len(self._api_keys)
        return LLMCallConfig(
            api_key=self._api_keys[idx],
            base_url=self.base_url,
            model=self.model,
            key_index=idx,
        )


def create_client(config: LLMCallConfig) -> OpenAI:
    return OpenAI(
        api_key=config.api_key,
        base_url=config.base_url,
        timeout=get_llm_timeout(default=120.0),
        max_retries=get_llm_max_retries(default=1),
    )


def get_llm_concurrency(default: int = 9) -> int:
    raw = os.getenv("SLIDESQL_LLM_CONCURRENCY", str(default)).strip()
    try:
        value = int(raw)
    except ValueError:
        value = default
    return max(1, value)


def get_llm_timeout(default: float = 120.0) -> float:
    raw = os.getenv("SLIDESQL_LLM_TIMEOUT_SECONDS", str(default)).strip()
    try:
        value = float(raw)
    except ValueError:
        value = default
    return max(5.0, value)


def get_llm_max_retries(default: int = 1) -> int:
    raw = os.getenv("SLIDESQL_LLM_MAX_RETRIES", str(default)).strip()
    try:
        value = int(raw)
    except ValueError:
        value = default
    return max(0, value)
