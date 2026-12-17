"""MEMORY_LAYER_LLM_MAX_CONCURRENT_REQUESTS: requests that call the LLM take a slot, and
when every slot is taken the next one gets 503 at once instead of a worker thread."""

from test_screening_gaps import bearer, client, llm  # noqa: F401  (fixtures)

from memory_layer.memory.models import ExtractedFact, Extraction


def add(api, headers):
    return api.post(
        "/memories/add",
        json={"user_id": "asha", "messages": [{"id": "m1", "role": "user", "content": "Hi"}]},
        headers=headers,
    )


def test_when_every_slot_is_taken_the_next_llm_request_gets_503(client, conn, llm):  # noqa: F811
    admin = bearer(conn, "ops")
    slots = client.app.state.llm_slots  # type: ignore[attr-defined]
    taken = [slots.acquire(blocking=False) for _ in range(8)]  # the default: 8
    assert all(taken)

    busy = add(client, admin)

    assert busy.status_code == 503 and busy.headers["Retry-After"] == "5"
    assert "waiting on the LLM" in busy.json()["detail"]
    # Requests that don't call the LLM aren't held back.
    search = {"user_id": "asha", "query": "hi"}
    assert client.post("/memories/search", json=search, headers=admin).status_code == 200

    slots.release()
    llm.queue(
        Extraction(
            facts=[ExtractedFact(text="User said hi.", confidence=0.9, source_message_id="m1")]
        )
    )
    assert add(client, admin).status_code == 200
    # The slot came back when the request ended.
    assert slots.acquire(blocking=False)
