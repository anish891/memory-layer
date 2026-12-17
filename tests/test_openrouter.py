"""OpenRouter client against a fake HTTP transport. No network."""

import json

import httpx
import pytest

from memory_layer.llm.client import LLMError
from memory_layer.llm.openrouter import OpenRouterClient
from memory_layer.memory.models import Extraction

VALID = '{"facts": [{"text": "User lives in Pune.", "confidence": 0.9, "source_message_id": "m1"}]}'


class Server:
    """Answers each request with the next reply in order. A reply is either the content
    string (HTTP 200) or an httpx.Response for errors."""

    def __init__(self, *replies):
        self.pending = list(replies)
        self.requests = []
        self.sleeps = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(json.loads(request.content))
        reply = self.pending.pop(0)
        if isinstance(reply, httpx.Response):
            return reply
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": reply}}],
                "usage": {"prompt_tokens": 120, "completion_tokens": 30},
            },
        )

    def client(self, **kwargs):
        http = httpx.Client(base_url="https://test", transport=httpx.MockTransport(self.handle))
        return OpenRouterClient(
            api_key="k", model="some/model:free", http=http, sleep=self.sleeps.append, **kwargs
        )


def client_replying(*replies):
    server = Server(*replies)
    return server.client(), server.requests


def test_parses_valid_json_reply():
    client, requests = client_replying(VALID)

    result = client.generate(system="sys", user="convo", schema=Extraction)

    assert result.facts[0].text == "User lives in Pune."
    assert len(requests) == 1


def test_request_asks_for_deterministic_json_and_includes_schema():
    client, requests = client_replying(VALID)

    client.generate(system="sys", user="convo", schema=Extraction)

    body = requests[0]
    assert body["model"] == "some/model:free"
    assert body["temperature"] == 0
    assert body["response_format"] == {"type": "json_object"}
    assert '"source_message_id"' in body["messages"][0]["content"]


def test_sends_the_data_policy_only_when_given():
    server = Server(VALID, VALID)
    server.client(data_collection="deny").generate(system="s", user="u", schema=Extraction)
    server.client().generate(system="s", user="u", schema=Extraction)

    assert server.requests[0]["provider"] == {"data_collection": "deny"}
    assert "provider" not in server.requests[1]


def test_strips_markdown_code_fence():
    client, _ = client_replying(f"```json\n{VALID}\n```")

    assert len(client.generate(system="s", user="u", schema=Extraction).facts) == 1


def test_retries_once_with_the_validation_error():
    client, requests = client_replying('{"facts": "oops"}', VALID)

    result = client.generate(system="s", user="u", schema=Extraction)

    assert len(result.facts) == 1
    assert len(requests) == 2
    assert "invalid" in requests[1]["messages"][-1]["content"]


def test_gives_up_after_two_invalid_replies():
    client, _ = client_replying("not json", "still not json")

    with pytest.raises(LLMError, match="invalid JSON twice"):
        client.generate(system="s", user="u", schema=Extraction)


def test_rate_limit_is_waited_out_using_retry_after():
    server = Server(httpx.Response(429, headers={"Retry-After": "7"}), VALID)

    result = server.client().generate(system="s", user="u", schema=Extraction)

    assert len(result.facts) == 1
    assert server.sleeps == [7.0]


def test_server_errors_back_off_exponentially_then_give_up():
    server = Server(*[httpx.Response(503) for _ in range(4)])

    with pytest.raises(LLMError, match="HTTP 503"):
        server.client(max_retries=3).generate(system="s", user="u", schema=Extraction)

    assert server.sleeps == [2.0, 4.0, 8.0]


def test_client_errors_are_not_retried():
    server = Server(httpx.Response(401, json={"error": "bad key"}))

    with pytest.raises(LLMError, match="HTTP 401"):
        server.client().generate(system="s", user="u", schema=Extraction)

    assert server.sleeps == []


def test_chat_reports_token_usage():
    client, requests = client_replying("Pune.")

    reply = client.chat([{"role": "user", "content": "where?"}])

    assert (reply.text, reply.prompt_tokens, reply.completion_tokens) == ("Pune.", 120, 30)
    assert "response_format" not in requests[0]


def test_no_auth_header_without_a_key():
    seen = []
    transport = httpx.MockTransport(
        lambda r: (
            seen.append(r.headers)
            or httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})
        )
    )
    client = OpenRouterClient(api_key=None, model="llama3.1", base_url="http://local/v1")
    client._http = httpx.Client(base_url="http://local/v1", transport=transport)

    client.chat([{"role": "user", "content": "hi"}])

    assert "authorization" not in seen[0]


def test_a_retry_isnt_waited_for_past_the_requests_budget():
    from memory_layer.llm.budget import llm_deadline

    server = Server(httpx.Response(429, headers={"Retry-After": "30"}), VALID)

    with llm_deadline(5), pytest.raises(LLMError, match="HTTP 429"):
        server.client().generate(system="s", user="u", schema=Extraction)
    assert server.sleeps == []  # it reports the 429 instead of waiting 30 s


def test_the_providers_words_go_to_the_log_not_the_caller(caplog):
    body = {"error": {"message": "key sk-or-v1-abc is over its limit for org 7731"}}
    server = Server(httpx.Response(402, json=body))

    with pytest.raises(LLMError) as raised, caplog.at_level("WARNING"):
        server.client().generate(system="s", user="u", schema=Extraction)

    assert str(raised.value) == "LLM request failed: HTTP 402"  # SEC-007
    assert "org 7731" in caplog.text


def test_replies_are_capped_in_tokens():
    server = Server(VALID)
    client = server.client(max_output_tokens=4096)

    client.generate(system="s", user="u", schema=Extraction)

    assert server.requests[0]["max_tokens"] == 4096  # AI-006
