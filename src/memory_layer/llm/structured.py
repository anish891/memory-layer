"""Structured output on top of any plain chat API.

Not every model or provider supports strict JSON output, so the JSON schema goes in
the system prompt and the reply is validated here. One retry, with the validation error
shown to the model, fixes most malformed replies. Providers only implement chat().
"""

import json
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import TypeVar

from pydantic import BaseModel, ValidationError

from memory_layer.llm import budget
from memory_layer.llm.client import LLMError

T = TypeVar("T", bound=BaseModel)


@dataclass(frozen=True)
class ChatReply:
    text: str
    prompt_tokens: int | None
    completion_tokens: int | None


class ChatModel(ABC):
    @property
    @abstractmethod
    def model_name(self) -> str: ...

    @abstractmethod
    def chat(self, messages: list[dict[str, str]], *, json_mode: bool = False) -> ChatReply:
        """messages: [{"role": "system" | "user" | "assistant", "content": str}, ...]"""

    def generate(self, *, system: str, user: str, schema: type[T]) -> T:
        messages = [
            {"role": "system", "content": _with_schema(system, schema)},
            {"role": "user", "content": user},
        ]
        reply = self._timed_chat(messages)
        try:
            return schema.model_validate_json(_strip_code_fence(reply))
        except ValidationError as first_error:
            messages += [
                {"role": "assistant", "content": reply},
                {"role": "user", "content": f"That JSON was invalid:\n{first_error}\nTry again."},
            ]
            reply = self._timed_chat(messages)
            try:
                return schema.model_validate_json(_strip_code_fence(reply))
            except ValidationError as exc:
                raise LLMError(f"{self.model_name} returned invalid JSON twice") from exc

    def _timed_chat(self, messages: list[dict[str, str]]) -> str:
        """One call, within the request's budget, counted in the metrics."""
        from memory_layer.observability import metrics

        try:
            budget.check()
        except budget.LLMBudgetExceeded:
            metrics.llm_call("budget", 0.0)
            raise
        started = time.perf_counter()
        try:
            text = self.chat(messages, json_mode=True).text
        except budget.LLMBudgetExceeded:
            metrics.llm_call("budget", time.perf_counter() - started)
            raise
        except LLMError:
            metrics.llm_call("error", time.perf_counter() - started)
            raise
        metrics.llm_call("ok", time.perf_counter() - started)
        return text


def _with_schema(system: str, schema: type[BaseModel]) -> str:
    schema_json = json.dumps(schema.model_json_schema(), indent=2)
    return f"{system}\n\nReply with a single JSON object matching this schema:\n{schema_json}"


def _strip_code_fence(text: str) -> str:
    """Some models wrap JSON in ```json fences despite being asked not to."""
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else ""
        text = text.rsplit("```", 1)[0]
    return text.strip()
