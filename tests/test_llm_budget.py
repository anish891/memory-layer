"""The per-request time budget for LLM work (llm/budget.py, middleware.LLMDeadline)."""

import threading
import time

import pytest
from fastapi import BackgroundTasks, FastAPI
from fastapi.testclient import TestClient

from memory_layer.llm import budget
from memory_layer.llm.budget import LLMBudgetExceeded, llm_deadline
from memory_layer.llm.client import LLMError
from memory_layer.llm.structured import ChatModel, ChatReply
from memory_layer.memory.models import Extraction
from memory_layer.middleware import LLMDeadline


def test_without_a_deadline_nothing_is_limited():
    assert budget.remaining() is None
    budget.check()
    assert budget.may_wait(3600) and budget.timeout(60) == 60


def test_a_deadline_bounds_waits_and_timeouts_and_then_refuses():
    with llm_deadline(0.2):
        assert budget.may_wait(0.05) and not budget.may_wait(5)
        assert budget.timeout(60) <= 0.2
        time.sleep(0.25)
        with pytest.raises(LLMBudgetExceeded):
            budget.check()
    assert budget.remaining() is None  # gone with the block


class SlowModel(ChatModel):
    """Answers each call after a pause, the first time with JSON that doesn't fit."""

    @property
    def model_name(self) -> str:
        return "slow"

    def __init__(self, pause: float) -> None:
        self.pause, self.calls = pause, 0

    def chat(self, messages, *, json_mode=False) -> ChatReply:
        self.calls += 1
        time.sleep(self.pause)
        return ChatReply(text='{"facts": "not a list"}', prompt_tokens=1, completion_tokens=1)


def test_a_call_isnt_started_once_the_budget_is_used_up():
    model = SlowModel(pause=0.15)

    with llm_deadline(0.1), pytest.raises(LLMBudgetExceeded):
        model.generate(system="s", user="u", schema=Extraction)
    assert model.calls == 1  # the retry for the bad JSON never went out
    assert issubclass(LLMBudgetExceeded, LLMError)  # handled like any LLM failure


def test_every_request_gets_its_own_deadline_including_sync_routes_and_background_work():
    seen = {}
    app = FastAPI()
    app.add_middleware(LLMDeadline, seconds=30)

    def later():
        seen["background"] = budget.remaining()

    @app.post("/work")
    def work(tasks: BackgroundTasks):
        seen["route"] = budget.remaining()
        seen["thread"] = threading.current_thread().name
        tasks.add_task(later)
        return {}

    TestClient(app).post("/work")

    assert 0 < seen["route"] <= 30 and 0 < seen["background"] <= 30
    assert seen["thread"] != threading.main_thread().name  # a worker thread, as in the API


def test_a_budget_of_zero_means_no_limit():
    seen = {}
    app = FastAPI()
    app.add_middleware(LLMDeadline, seconds=0)

    @app.get("/work")
    def work():
        seen["route"] = budget.remaining()
        return {}

    TestClient(app).get("/work")
    assert seen["route"] is None
