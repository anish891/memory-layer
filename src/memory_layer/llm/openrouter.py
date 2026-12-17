"""Client for OpenAI-compatible chat-completions APIs: OpenRouter by default, but the
same code talks to a local Ollama (base_url http://localhost:11434/v1) or vLLM."""

import time
from collections.abc import Callable

import httpx

from memory_layer.llm import budget
from memory_layer.llm.client import LLMError, log_provider_error
from memory_layer.llm.structured import ChatModel, ChatReply

# Rate limits and provider hiccups; worth waiting out. Anything else fails at once.
_RETRYABLE_STATUS = {429, 500, 502, 503, 504}


class OpenRouterClient(ChatModel):
    def __init__(
        self,
        *,
        api_key: str | None,
        model: str,
        base_url: str = "https://openrouter.ai/api/v1",
        timeout: float = 60.0,
        max_retries: int = 3,
        data_collection: str | None = None,
        max_output_tokens: int | None = None,
        http: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._model = model
        self._timeout = timeout
        self._max_tokens = max_output_tokens
        # OpenRouter's provider routing field; other OpenAI-compatible servers don't get it.
        self._provider = {"data_collection": data_collection} if data_collection else None
        self._max_retries = max_retries
        self._sleep = sleep
        headers = {"X-Title": "memory_layer"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        self._http = http or httpx.Client(base_url=base_url, timeout=timeout, headers=headers)

    @property
    def model_name(self) -> str:
        return self._model

    def chat(self, messages: list[dict[str, str]], *, json_mode: bool = False) -> ChatReply:
        body: dict = {"model": self._model, "messages": messages, "temperature": 0}
        if self._max_tokens:  # without it, some models stop wherever they like
            body["max_tokens"] = self._max_tokens
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        if self._provider:
            body["provider"] = self._provider

        response = self._post_with_retries(body)
        try:
            data = response.json()
            usage = data.get("usage") or {}
            return ChatReply(
                text=data["choices"][0]["message"]["content"],
                prompt_tokens=usage.get("prompt_tokens"),
                completion_tokens=usage.get("completion_tokens"),
            )
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            log_provider_error("OpenRouter", exc)
            raise LLMError(f"unexpected response from {self._model}") from exc

    def _post_with_retries(self, body: dict) -> httpx.Response:
        attempt = 0
        while True:
            try:
                response = self._http.post(
                    "/chat/completions", json=body, timeout=budget.timeout(self._timeout)
                )
            except httpx.HTTPError as exc:
                budget.check()  # a timeout cut short by the budget says so
                log_provider_error("OpenRouter", exc)
                raise LLMError(f"LLM request failed: {type(exc).__name__}") from exc

            if response.status_code not in _RETRYABLE_STATUS or attempt >= self._max_retries:
                break
            wait = _backoff_seconds(response, attempt)
            if not budget.may_wait(wait):
                break  # no time to wait and try again: report this answer
            self._sleep(wait)
            attempt += 1

        if response.is_error:
            log_provider_error("OpenRouter", f"HTTP {response.status_code} {response.text[:500]}")
            raise LLMError(f"LLM request failed: HTTP {response.status_code}")
        return response


def _backoff_seconds(response: httpx.Response, attempt: int) -> float:
    """Honour Retry-After when the server sends one; otherwise 2, 4, 8... seconds."""
    try:
        return min(float(response.headers["Retry-After"]), 60.0)
    except (KeyError, ValueError):
        return min(2.0 * 2**attempt, 60.0)
