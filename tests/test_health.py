from uuid import uuid4

from fastapi.testclient import TestClient

from memory_layer import __version__
from memory_layer.config import Settings, get_settings
from memory_layer.main import create_app
from memory_layer.storage.postgres import PostgresStorage


def test_health_reports_ok_and_version():
    client = TestClient(create_app())

    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "version": __version__, "graph_enabled": False}


def test_health_reflects_graph_flag():
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: Settings(graph_enabled=True)
    client = TestClient(app)

    assert client.get("/health").json()["graph_enabled"] is True


def test_ready_reports_unreachable_database():
    unreachable = PostgresStorage("postgresql://nobody@127.0.0.1:1/nothing", connect_timeout=0.5)
    with TestClient(create_app(unreachable)) as client:
        response = client.get("/health/ready")

    assert response.status_code == 503
    assert response.json() == {
        "status": "unavailable",
        "database": "unreachable",
        "model": "not loaded",
    }


def test_no_free_database_connection_is_a_503_to_retry():
    from psycopg_pool import PoolTimeout

    from memory_layer.db import get_session

    def busy():
        raise PoolTimeout("couldn't get a connection after 5.00 sec")

    app = create_app()
    app.dependency_overrides[get_session] = busy
    client = TestClient(app, raise_server_exceptions=False)

    response = client.get(f"/memories/{uuid4()}/history")

    assert response.status_code == 503
    assert response.headers["retry-after"] == "5"


def test_concurrent_first_requests_open_one_pool(monkeypatch):
    import threading

    opened = []
    database = PostgresStorage("postgresql://unused")

    def open_pool():
        opened.append(threading.get_ident())
        threading.Event().wait(0.05)  # long enough for the other threads to arrive
        return object()

    monkeypatch.setattr(database, "_open_pool", open_pool)
    threads = [threading.Thread(target=database._get_pool) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(opened) == 1


class _FakeStorage:
    """A backend that isn't Postgres: the app takes its error types and readiness from
    the storage, never from psycopg."""

    class Busy(Exception):
        pass

    class Refused(Exception):
        pass

    busy_errors = (Busy,)
    value_errors = (Refused,)

    def __init__(self, readiness="ok"):
        self._readiness = readiness

    def readiness(self, embedding_model=None):
        return self._readiness

    def session(self):
        raise AssertionError("these tests replace every session")

    def close(self):
        pass


def test_readiness_comes_from_the_storage():
    with TestClient(create_app(_FakeStorage("not migrated"))) as client:  # type: ignore[arg-type]
        response = client.get("/health/ready")

    assert response.status_code == 503
    assert response.json() == {
        "status": "unavailable",
        "database": "not migrated",
        "model": "not loaded",
    }


def test_the_storage_names_which_errors_are_busy_and_which_are_bad_values():
    from memory_layer.db import get_session

    app = create_app(_FakeStorage())  # type: ignore[arg-type]
    client = TestClient(app, raise_server_exceptions=False)

    def busy():
        raise _FakeStorage.Busy

    app.dependency_overrides[get_session] = busy
    response = client.get(f"/memories/{uuid4()}/history")
    assert response.status_code == 503
    assert response.headers["retry-after"] == "5"

    def refused():
        raise _FakeStorage.Refused

    app.dependency_overrides[get_session] = refused
    response = client.get(f"/memories/{uuid4()}/history")
    assert response.status_code == 422


def test_readiness_reports_the_embedding_model(monkeypatch):
    # OPS-005: loaded at start in the background; its state is reported, never a 503.
    import memory_layer.main as main_module

    class Model:
        def embed(self, texts):
            return [[0.0] * 384 for _ in texts]

    monkeypatch.setenv("MEMORY_LAYER_WARM_MODELS", "true")
    get_settings.cache_clear()
    monkeypatch.setattr("memory_layer.routes.memories.app_embedder", lambda app: Model())
    app = main_module.create_app(_FakeStorage())  # type: ignore[arg-type]
    main_module.warm_models(app)
    assert app.state.model_state == "ok"

    def broken(app):
        raise OSError("no network")

    monkeypatch.setattr("memory_layer.routes.memories.app_embedder", broken)
    main_module.warm_models(app)
    assert app.state.model_state == "failed"
    assert TestClient(app).get("/health/ready").json()["model"] == "failed"
