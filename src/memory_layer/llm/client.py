"""The one interface the rest of the code uses to talk to a language model.

Anything that can turn (system prompt, user prompt) into an instance of a Pydantic
model can be plugged in: OpenRouter today, Claude or Bedrock later, a fake in tests.
"""

import logging
from typing import Protocol, TypeVar

from pydantic import BaseModel

T = TypeVar("T", bound=BaseModel)


class LLMError(RuntimeError):
    """The model couldn't be reached or didn't return valid structured output.

    Its text reaches API callers (502 bodies, a job's error, a fact's error), so it says
    only what kind of failure it was: an HTTP status, a provider's error code, a timeout.
    What the provider said can name the cloud account, an IAM principal or the request,
    so it goes to the server log instead (log_provider_error)."""


def log_provider_error(provider: str, exc: BaseException | str) -> None:
    """The provider's own words, for the operator only."""
    logging.getLogger("memory_layer.llm").warning("%s call failed: %s", provider, exc)


class LLMClient(Protocol):
    @property
    def model_name(self) -> str:
        """Recorded in provenance so every memory says which model extracted it."""
        ...

    def generate(self, *, system: str, user: str, schema: type[T]) -> T: ...
