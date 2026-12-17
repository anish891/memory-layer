"""Logs, request ids and metrics (observability.py)."""

import json
import logging

from fastapi import FastAPI
from fastapi.testclient import TestClient

from memory_layer.llm.structured import ChatModel, ChatReply
from memory_layer.memory.models import Extraction
from memory_layer.observability import (
    Metrics,
    RequestContext,
    _JsonFormatter,
    _RequestIdFilter,
    metrics,
    user_ref,
)


def app_with(route="/scopes/{user_id:path}/forget"):
    app = FastAPI()
    app.add_middleware(RequestContext)
    log = logging.getLogger("memory_layer.test")

    @app.post(route)
    def handler(user_id: str):
        log.warning("working")
        return {"ok": True}

    return TestClient(app)


def test_each_request_gets_an_id_in_the_response_and_on_its_log_lines(caplog):
    caplog.handler.addFilter(_RequestIdFilter())
    with caplog.at_level(logging.INFO):
        response = app_with().post("/scopes/asha/forget")

    rid = response.headers["x-request-id"]
    assert len(rid) == 32
    ids = {getattr(r, "request_id", None) for r in caplog.records if r.name == "memory_layer.test"}
    assert ids == {rid}


def test_a_callers_id_is_kept_unless_it_could_forge_log_lines():
    client = app_with()
    kept = client.post("/scopes/a/forget", headers={"X-Request-ID": "ticket-7.retry:2"})
    forged = client.post("/scopes/a/forget", headers={"X-Request-ID": "x\n200 OK fake line"})

    assert kept.headers["x-request-id"] == "ticket-7.retry:2"
    assert forged.headers["x-request-id"] != "x\n200 OK fake line"


def test_the_access_log_names_the_route_not_the_user(caplog):
    with caplog.at_level(logging.INFO, logger="memory_layer.access"):
        app_with().post("/scopes/acme%2Fasha/forget")

    [line] = [r for r in caplog.records if r.name == "memory_layer.access"]
    assert line.getMessage().startswith("POST /scopes/{user_id}/forget 200 ")
    assert "asha" not in line.getMessage()


def test_json_lines_carry_the_request_fields():
    record = logging.LogRecord("memory_layer.access", logging.INFO, "", 0, "POST x 200", (), None)
    record.request_id, record.route, record.status = "abc", "/x", 200

    line = json.loads(_JsonFormatter().format(record))

    assert line["level"] == "INFO" and line["request_id"] == "abc"
    assert line["route"] == "/x" and line["status"] == 200


def test_logs_name_users_by_a_hash():
    assert user_ref("asha") == user_ref("asha") != user_ref("ravi")
    assert "asha" not in user_ref("asha") and user_ref(None) == "-"


def test_metrics_render_as_prometheus_text():
    m = Metrics()
    m.request("POST", "/memories/add", 200, 0.5)
    m.request("POST", "/memories/add", 200, 1.5)
    m.facts_failed(3)

    text = m.render({"memory_layer_audit_log_entries": ("Entries", 42)})

    assert (
        'memory_layer_http_requests_total{method="POST",route="/memories/add",status="200"} 2'
        in text
    )
    assert 'memory_layer_http_request_seconds_sum{method="POST",route="/memories/add"} 2' in text
    assert "memory_layer_facts_failed_total 3" in text
    assert "# TYPE memory_layer_audit_log_entries gauge\nmemory_layer_audit_log_entries 42" in text


class Model(ChatModel):
    @property
    def model_name(self) -> str:
        return "m"

    def __init__(self, replies):
        self.replies = list(replies)

    def chat(self, messages, *, json_mode=False):
        return ChatReply(text=self.replies.pop(0), prompt_tokens=1, completion_tokens=1)


def test_llm_calls_are_counted_by_outcome():
    before = metrics.render()
    Model(['{"facts": "bad"}', '{"facts": []}']).generate(system="s", user="u", schema=Extraction)

    after = metrics.render()

    def count(text):
        for line in text.splitlines():
            if line.startswith('memory_layer_llm_calls_total{outcome="ok"}'):
                return int(line.split()[-1])
        return 0

    assert count(after) - count(before) == 2  # the bad reply and its retry
