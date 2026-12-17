from urllib.parse import urlparse

from pydantic import SecretStr

from memory_layer.config import Settings
from memory_layer.llm.client import LLMError
from memory_layer.llm.structured import ChatModel, ChatReply


class LLMNotConfigured(LLMError):
    """No LLM is set up. An LLMError, so a fact that needed one is reported like any
    other LLM failure; the API answers 503 (llm_status), not 502."""


class UnconfiguredLLM(ChatModel):
    """Stands in when no LLM is set up (DX-004): the API still starts, and facts a
    caller extracted are kept. Only a step that needs the model (extracting from
    messages, comparing with a similar memory) fails, saying what to set."""

    def __init__(self, reason: str) -> None:
        self._reason = reason

    @property
    def reason(self) -> str:
        return self._reason

    @property
    def model_name(self) -> str:
        return "none"

    def chat(self, messages: list[dict[str, str]], *, json_mode: bool = False) -> ChatReply:
        raise LLMNotConfigured(self._reason)


def llm_status(exc: LLMError) -> int:
    """The HTTP status for an LLM failure: 503 when none is set up, else 502."""
    return 503 if isinstance(exc, LLMNotConfigured) else 502


def build_llm(settings: Settings, model: str | None = None) -> ChatModel:
    """The configured provider's client. model overrides the configured model name."""
    if settings.llm_provider == "bedrock":
        from memory_layer.llm.bedrock import BedrockClient

        return BedrockClient(
            model=model or settings.bedrock_model,
            region=settings.bedrock_region,
            profile=settings.aws_profile,
            access_key_id=_reveal(settings.aws_access_key_id),
            secret_access_key=_reveal(settings.aws_secret_access_key),
            session_token=_reveal(settings.aws_session_token),
            timeout=settings.llm_timeout_seconds,
            max_output_tokens=settings.llm_max_output_tokens,
        )

    from memory_layer.llm.openrouter import OpenRouterClient

    if not settings.openrouter_api_key:
        raise LLMNotConfigured(
            "LLM not configured: set MEMORY_LAYER_OPENROUTER_API_KEY (or another provider), "
            "or send facts you extracted"
        )
    openrouter = _is_openrouter(settings.openrouter_base_url)
    return OpenRouterClient(
        api_key=settings.openrouter_api_key.get_secret_value(),
        max_output_tokens=settings.llm_max_output_tokens,
        model=model or settings.openrouter_model,
        base_url=settings.openrouter_base_url,
        timeout=settings.llm_timeout_seconds,
        data_collection=settings.openrouter_data_policy if openrouter else None,
    )


def _is_openrouter(base_url: str) -> bool:
    host = urlparse(base_url).hostname or ""
    return host == "openrouter.ai" or host.endswith(".openrouter.ai")


def _reveal(secret: SecretStr | None) -> str | None:
    return secret.get_secret_value() if secret else None
