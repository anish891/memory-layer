from fastapi.testclient import TestClient

from memory_layer.db import get_session
from memory_layer.main import create_app


def test_add_without_an_llm_key_explains_what_is_missing():
    app = create_app()
    app.dependency_overrides[get_session] = lambda: None
    client = TestClient(app)

    response = client.post(
        "/memories/add",
        json={"user_id": "asha", "messages": [{"role": "user", "content": "hi"}]},
    )

    assert response.status_code == 503
    assert "MEMORY_LAYER_OPENROUTER_API_KEY" in response.json()["detail"]
