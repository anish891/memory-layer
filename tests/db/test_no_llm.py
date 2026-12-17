"""Without an LLM (DX-004): the API starts and keeps facts a caller extracted, so a first
try needs no account. A step that needs the model answers 503 saying what to set."""

from fakes import HashingEmbedder, use_connection
from fastapi.testclient import TestClient

from memory_layer.main import create_app
from memory_layer.routes.memories import get_embedder


def test_own_facts_are_kept_and_model_steps_say_what_is_missing(conn):
    app = create_app()  # no LLM configured in tests
    use_connection(app, conn)
    app.dependency_overrides[get_embedder] = HashingEmbedder
    api = TestClient(app)
    fact = {"text": "Asha lives in Pune.", "confidence": 0.9, "source_message_id": "m1"}

    first = api.post("/memories/add", json={"user_id": "asha", "facts": [fact]})
    assert first.status_code == 200, first.text
    assert first.json()["changes"][0]["relation"] == "NEW"
    found = api.post("/memories/search", json={"user_id": "asha", "query": "Pune"}).json()
    assert [h["memory"]["text"] for h in found["hits"]] == ["Asha lives in Pune."]

    # Compared with the first, so it needs the model.
    second = {**fact, "text": "Asha lives in Mumbai.", "source_message_id": "m2"}
    compared = api.post("/memories/add", json={"user_id": "asha", "facts": [second]})
    assert compared.status_code == 503
    assert "MEMORY_LAYER_OPENROUTER_API_KEY" in compared.json()["detail"]

    said = {"user_id": "asha", "messages": [{"id": "m3", "role": "user", "content": "Hi."}]}
    extract = api.post("/memories/add", json=said)
    assert extract.status_code == 503
    assert "send facts you extracted" in extract.json()["detail"]
