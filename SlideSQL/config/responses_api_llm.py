from __future__ import annotations

from typing import Any, List, Optional

from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from openai import OpenAI


class ChatOpenAIResponsesAPI(BaseChatModel):
    base_url: str = ""
    api_key: str = ""
    model: str = "gpt-5.4-mini"
    temperature: float = 0.1

    @property
    def _llm_type(self) -> str:
        return "openai-responses-api"

    def _build_input_from_messages(self, messages: List[BaseMessage]) -> str:
        parts = []
        for msg in messages:
            if isinstance(msg, SystemMessage):
                parts.append(f"[System]\n{msg.content}")
            elif isinstance(msg, HumanMessage):
                parts.append(f"[User]\n{msg.content}")
            elif isinstance(msg, AIMessage):
                parts.append(f"[Assistant]\n{msg.content}")
            else:
                parts.append(msg.content)
        return "\n\n".join(parts)

    def _generate(
        self,
        messages: List[BaseMessage],
        stop: Optional[List[str]] = None,
        run_manager: Optional[CallbackManagerForLLMRun] = None,
        **kwargs: Any,
    ) -> ChatResult:
        client = OpenAI(
            base_url=self.base_url,
            api_key=self.api_key,
            default_headers={"User-Agent": "Mozilla/5.0"},
        )

        input_text = self._build_input_from_messages(messages)

        response = client.responses.create(
            model=self.model,
            input=input_text,
            temperature=self.temperature,
        )

        text = ""
        for item in response.output:
            if item.type == "message":
                for content in item.content:
                    if content.type == "output_text":
                        text += content.text

        usage = response.usage
        token_usage = {}
        if usage:
            token_usage = {
                "prompt_tokens": usage.input_tokens or 0,
                "completion_tokens": usage.output_tokens or 0,
                "total_tokens": usage.total_tokens or 0,
            }

        generation = ChatGeneration(
            message=AIMessage(content=text),
            generation_info=token_usage,
        )
        return ChatResult(generations=[generation])
