"""Amazon Bedrock through the Converse API, which is the same for every model on it.

Credentials: keys passed in (from .env via Settings) if given, otherwise the standard
AWS chain (environment, ~/.aws profile, aws login, instance role). They are only
handed to boto3, never logged. Throttling is retried by botocore's adaptive mode.
"""

import logging
import time
from collections.abc import Callable
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    HTTPClientError,
)
from botocore.exceptions import ConnectionError as NetworkError

from memory_layer.llm import budget
from memory_layer.llm.client import LLMError, log_provider_error
from memory_layer.llm.structured import ChatModel, ChatReply

# Extraction from a long session can list 40+ facts; at 2048 the JSON was cut off
# mid-string (LoCoMo conv-26). Only tokens actually produced are billed.
MAX_OUTPUT_TOKENS = 8192
# Seconds to wait after each ThrottlingException before giving up (about 3 minutes).
THROTTLE_WAITS = (5, 10, 20, 40, 60, 60)

log = logging.getLogger(__name__)


class BedrockClient(ChatModel):
    def __init__(
        self,
        *,
        model: str,
        region: str,
        profile: str | None = None,
        access_key_id: str | None = None,
        secret_access_key: str | None = None,
        session_token: str | None = None,
        timeout: float = 60.0,
        client: Any = None,
        sleep: Callable[[float], None] = time.sleep,
        throttle_waits: tuple[float, ...] = THROTTLE_WAITS,
        max_output_tokens: int = MAX_OUTPUT_TOKENS,
    ) -> None:
        self._model = model
        self._max_tokens = max_output_tokens
        self._sleep = sleep
        # Public so a batch job (the evaluation) can wait longer than a live request should.
        self.throttle_waits = throttle_waits
        session = boto3.Session(
            profile_name=profile,
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
            aws_session_token=session_token,
        )
        self._client = client or session.client(
            "bedrock-runtime",
            region_name=region,
            config=Config(
                read_timeout=timeout,
                # Few: the loop below waits out throttling, within the request's budget.
                retries={"max_attempts": 3, "mode": "adaptive"},
            ),
        )

    @property
    def model_name(self) -> str:
        return self._model

    def chat(self, messages: list[dict[str, str]], *, json_mode: bool = False) -> ChatReply:
        # Converse has no JSON switch; generate() already puts the schema in the prompt.
        system = [{"text": m["content"]} for m in messages if m["role"] == "system"]
        turns = [
            {"role": m["role"], "content": [{"text": m["content"]}]}
            for m in messages
            if m["role"] != "system"
        ]
        request: dict[str, Any] = {
            "modelId": self._model,
            "messages": turns,
            "inferenceConfig": {"temperature": 0, "maxTokens": self._max_tokens},
        }
        if system:
            request["system"] = system

        response = self._converse_with_patience(request)

        try:
            blocks = response["output"]["message"]["content"]
            text = "".join(block["text"] for block in blocks if "text" in block)
        except (KeyError, TypeError) as exc:
            log_provider_error("Bedrock", exc)
            raise LLMError(f"unexpected response from {self._model}") from exc
        usage = response.get("usage", {})
        return ChatReply(
            text=text,
            prompt_tokens=usage.get("inputTokens"),
            completion_tokens=usage.get("outputTokens"),
        )

    def _converse_with_patience(self, request: dict[str, Any]) -> dict:
        """botocore's own retries give up within seconds. New accounts can have very low
        per-minute quotas, so throttling is also waited out here, on a minutes scale.
        So are network failures (connection dropped or refused, read timed out):
        botocore gives up on those quickly too."""
        for attempt, wait in enumerate([*self.throttle_waits, None]):
            budget.check()
            try:
                return self._client.converse(**request)
            except ClientError as exc:
                throttled = exc.response.get("Error", {}).get("Code") == "ThrottlingException"
                if not throttled or wait is None or not budget.may_wait(wait):
                    log_provider_error("Bedrock", exc)
                    # The error code (AccessDeniedException, ValidationException...), not
                    # the message, which can name the AWS account and IAM principal.
                    code = exc.response.get("Error", {}).get("Code", "ClientError")
                    raise LLMError(f"Bedrock request failed: {code}") from exc
                log.warning("Bedrock throttled (attempt %d); waiting %ss", attempt + 1, wait)
                self._sleep(wait)
            except (HTTPClientError, NetworkError) as exc:
                if wait is None or not budget.may_wait(wait):
                    log_provider_error("Bedrock", exc)
                    raise LLMError(f"Bedrock request failed: {type(exc).__name__}") from exc
                log.warning("Bedrock network error (attempt %d); waiting %ss", attempt + 1, wait)
                self._sleep(wait)
            except BotoCoreError as exc:
                log_provider_error("Bedrock", exc)
                raise LLMError(f"Bedrock request failed: {type(exc).__name__}") from exc
        raise AssertionError("unreachable")
