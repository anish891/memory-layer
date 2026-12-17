"""memory-layer-mcp runs the MCP server from the client package."""

import builtins

import pytest

from memory_layer import mcp_server


def test_runs_the_client_packages_server(monkeypatch):
    import memory_layer_client.mcp

    ran = []
    monkeypatch.setattr(memory_layer_client.mcp, "main", lambda: ran.append(True))

    mcp_server.main()

    assert ran == [True]


def test_says_what_to_install_when_the_client_is_missing(monkeypatch):
    real_import = builtins.__import__

    def without_client(name, *args, **kwargs):
        if name.startswith("memory_layer_client"):
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", without_client)

    with pytest.raises(SystemExit, match=r"memory-layer-client\[mcp\]"):
        mcp_server.main()
