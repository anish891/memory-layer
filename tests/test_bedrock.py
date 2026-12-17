"""Bedrock client against botocore's Stubber: real request validation, no network."""

import boto3
import pytest
from botocore.exceptions import ConnectionClosedError, ReadTimeoutError
from botocore.stub import Stubber

from memory_layer.config import Settings
from memory_layer.llm.bedrock import MAX_OUTPUT_TOKENS, BedrockClient
from memory_layer.llm.client import LLMError
from memory_layer.llm.factory import LLMNotConfigured, build_llm
from memory_layer.llm.openrouter import OpenRouterClient
from memory_layer.memory.models import Extraction

MODEL = "us.amazon.nova-pro-v1:0"
SLEEPS: list[float] = []
VALID = '{"facts": [{"text": "User lives in Pune.", "confidence": 0.9, "source_message_id": "m1"}]}'


@pytest.fixture
def stubbed():
    # Dummy credentials: the Stubber answers before anything is signed or sent.
    client = boto3.client(
        "bedrock-runtime",
        region_name="us-east-1",
        aws_access_key_id="test",
        aws_secret_access_key="test",
    )
    with Stubber(client) as stubber:
        client_ = BedrockClient(model=MODEL, region="us-east-1", client=client, sleep=SLEEPS.append)
        SLEEPS.clear()
        yield client_, stubber


def reply(text, input_tokens=100, output_tokens=20):
    return {
        "output": {"message": {"role": "assistant", "content": [{"text": text}]}},
        "stopReason": "end_turn",
        "usage": {
            "inputTokens": input_tokens,
            "outputTokens": output_tokens,
            "totalTokens": input_tokens + output_tokens,
        },
        "metrics": {"latencyMs": 50},
    }


def test_system_prompt_goes_in_its_own_field(stubbed):
    client, stubber = stubbed
    stubber.add_response(
        "converse",
        reply("Pune."),
        expected_params={
            "modelId": MODEL,
            "system": [{"text": "Be brief."}],
            "messages": [{"role": "user", "content": [{"text": "Where?"}]}],
            "inferenceConfig": {"temperature": 0, "maxTokens": MAX_OUTPUT_TOKENS},
        },
    )

    result = client.chat(
        [{"role": "system", "content": "Be brief."}, {"role": "user", "content": "Where?"}]
    )

    assert (result.text, result.prompt_tokens, result.completion_tokens) == ("Pune.", 100, 20)


def test_structured_output_works_through_converse(stubbed):
    client, stubber = stubbed
    stubber.add_response("converse", reply(f"```json\n{VALID}\n```"))

    result = client.generate(system="Extract.", user="I live in Pune.", schema=Extraction)

    assert result.facts[0].text == "User lives in Pune."


def test_invalid_json_gets_one_retry(stubbed):
    client, stubber = stubbed
    stubber.add_response("converse", reply('{"facts": "nope"}'))
    stubber.add_response("converse", reply(VALID))

    assert len(client.generate(system="s", user="u", schema=Extraction).facts) == 1
    stubber.assert_no_pending_responses()


def test_aws_errors_become_llm_errors(stubbed):
    client, stubber = stubbed
    stubber.add_client_error(
        "converse",
        service_error_code="AccessDeniedException",
        http_status_code=403,
        service_message="You don't have access to the model with the specified model ID.",
    )

    with pytest.raises(LLMError, match="AccessDenied"):
        client.chat([{"role": "user", "content": "hi"}])


def throttle(stubber):
    stubber.add_client_error(
        "converse",
        service_error_code="ThrottlingException",
        http_status_code=429,
        service_message="Too many requests, please wait before trying again.",
    )


def test_throttling_is_waited_out(stubbed):
    client, stubber = stubbed
    throttle(stubber)
    throttle(stubber)
    stubber.add_response("converse", reply("ok"))

    assert client.chat([{"role": "user", "content": "hi"}]).text == "ok"
    assert SLEEPS == [5, 10]


def test_persistent_throttling_eventually_fails(stubbed):
    client, stubber = stubbed
    for _ in range(7):
        throttle(stubber)

    with pytest.raises(LLMError, match="ThrottlingException"):
        client.chat([{"role": "user", "content": "hi"}])
    assert SLEEPS == [5, 10, 20, 40, 60, 60]


def test_a_batch_job_can_wait_longer(stubbed):
    client, stubber = stubbed
    client.throttle_waits = (300,)
    throttle(stubber)
    stubber.add_response("converse", reply("ok"))

    assert client.chat([{"role": "user", "content": "hi"}]).text == "ok"
    assert SLEEPS == [300]


class FlakyClient:
    """Fails with the given network errors first, then answers."""

    def __init__(self, *errors):
        self.errors = list(errors)

    def converse(self, **_):
        if self.errors:
            raise self.errors.pop(0)
        return reply("ok")


def test_network_errors_are_retried():
    SLEEPS.clear()
    flaky = FlakyClient(
        ConnectionClosedError(endpoint_url="https://bedrock.example"),
        ReadTimeoutError(endpoint_url="https://bedrock.example"),
    )
    client = BedrockClient(model=MODEL, region="us-east-1", client=flaky, sleep=SLEEPS.append)

    assert client.chat([{"role": "user", "content": "hi"}]).text == "ok"
    assert SLEEPS == [5, 10]


def test_other_errors_are_not_retried(stubbed):
    client, stubber = stubbed
    stubber.add_client_error(
        "converse", service_error_code="ValidationException", http_status_code=400
    )

    with pytest.raises(LLMError, match="ValidationException"):
        client.chat([{"role": "user", "content": "hi"}])
    assert SLEEPS == []


def test_factory_picks_the_configured_provider(monkeypatch, tmp_path):
    # Keep the developer's own ~/.aws config out of the test.
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "credentials"))
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")  # no probe of 169.254.169.254

    bedrock = build_llm(
        Settings(_env_file=None, llm_provider="bedrock", bedrock_region="eu-west-1")
    )
    openrouter = build_llm(Settings(_env_file=None, openrouter_api_key="k"))

    assert isinstance(bedrock, BedrockClient) and bedrock.model_name == MODEL
    assert isinstance(openrouter, OpenRouterClient)


def test_openrouter_without_a_key_is_not_configured():
    with pytest.raises(LLMNotConfigured, match="OPENROUTER_API_KEY"):
        build_llm(Settings(_env_file=None))


def test_throttling_isnt_waited_past_the_requests_budget(stubbed):
    from memory_layer.llm.budget import llm_deadline

    client, stubber = stubbed
    throttle(stubber)
    throttle(stubber)

    with llm_deadline(8), pytest.raises(LLMError, match="ThrottlingException"):
        client.chat([{"role": "user", "content": "hi"}])
    assert SLEEPS == [5]  # 10 more seconds wouldn't fit in what was left


def test_an_aws_error_reaches_callers_as_its_code_only(stubbed, caplog):
    # AWS messages can name the account and the IAM principal (SEC-007).
    client, stubber = stubbed
    stubber.add_client_error(
        "converse",
        service_error_code="AccessDeniedException",
        http_status_code=403,
        service_message="User: arn:aws:iam::123456789012:user/ci is not authorized",
    )

    with pytest.raises(LLMError) as raised, caplog.at_level("WARNING"):
        client.generate(system="s", user="u", schema=Extraction)

    assert str(raised.value) == "Bedrock request failed: AccessDeniedException"
    assert "123456789012" in caplog.text  # the operator's log has the whole story
