import os
import socket

import pytest

from memory_layer.config import get_settings


@pytest.fixture(autouse=True)
def _isolate_settings(monkeypatch, tmp_path):
    """Keep a developer's local .env or shell variables from leaking into tests."""
    monkeypatch.chdir(tmp_path)
    aws_names = {
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_REGION",
        "AWS_PROFILE",
        "BEDROCK_MODEL",
    }
    for name in [key for key in os.environ if key.startswith("MEMORY_LAYER_") or key in aws_names]:
        monkeypatch.delenv(name)
    # Most tests exercise behaviour, not keys; test_auth.py turns this back on.
    monkeypatch.setenv("MEMORY_LAYER_AUTH_REQUIRED", "false")
    # The real embedding model is never loaded in tests (and the network is off).
    monkeypatch.setenv("MEMORY_LAYER_WARM_MODELS", "false")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


_LOOPBACK = ("127.", "::1", "localhost")


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    """No test may reach the network: the LLM and the embedding model are faked, and
    Postgres and Neo4j run on this machine. A test that needs a remote host fails here."""
    real_connect, real_connect_ex = socket.socket.connect, socket.socket.connect_ex

    def check(sock, address):
        if sock.family == getattr(socket, "AF_UNIX", None):
            return
        host = str(address[0]) if isinstance(address, tuple) else str(address)
        if not host.startswith(_LOOPBACK):
            raise RuntimeError(
                f"a test tried to connect to {host}; tests must not use the network. "
                "Fake the LLM or embedder (tests/fakes.py) or use a local service."
            )

    def connect(sock, address):
        check(sock, address)
        return real_connect(sock, address)

    def connect_ex(sock, address):
        check(sock, address)
        return real_connect_ex(sock, address)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
