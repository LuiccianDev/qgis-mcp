"""The plugin's auth gate reads the shared token file, not only the env var.

The `plugin_handlers` fixture stubs `qgis`, so the server can be constructed
and driven with a plain dict exactly as the socket loop drives it.
"""

import json
import select
import socket
from pathlib import Path

import pytest

from qgis_mcp.protocol import HEADER_STRUCT


@pytest.fixture
def store(plugin_handlers, monkeypatch, tmp_path):
    from qgis_listener import token_store

    monkeypatch.delenv("QGIS_MCP_TOKEN", raising=False)
    monkeypatch.setattr(token_store, "_config_root", lambda: tmp_path / "config")
    return token_store


def _server(store):
    from qgis_listener.server import QgisMCPServer

    return QgisMCPServer(host="localhost", port=9878)


def test_plugin_accepts_token_from_file(store):
    server = _server(store)
    store.write_token("file-secret")
    ok = server.execute_command({"type": "ping", "token": "file-secret"})
    assert ok["status"] == "success"


def test_plugin_rejects_missing_token(store):
    server = _server(store)
    store.write_token("file-secret")
    bad = server.execute_command({"type": "ping"})
    assert bad["status"] == "error"
    assert "Authentication failed" in bad["message"]


def test_plugin_accepts_rotated_token(store):
    server = _server(store)
    store.write_token("old-token")
    assert server.execute_command({"type": "ping", "token": "old-token"})["status"] == "success"
    store.write_token("new-token")
    assert server.execute_command({"type": "ping", "token": "old-token"})["status"] == "error"
    assert server.execute_command({"type": "ping", "token": "new-token"})["status"] == "success"


def test_plugin_is_open_when_no_token_anywhere(store):
    server = _server(store)
    assert server.execute_command({"type": "ping"})["status"] == "success"


def test_plugin_start_fails_closed_on_invalid_utf8_token_file(store):
    target = Path(store.token_path())
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"\xff\xfe\xfd")

    server = _server(store)
    assert server.start() is False
    assert server.running is False
    assert server.start_error is not None
    assert "not valid UTF-8" in server.start_error
    assert str(target) in server.start_error


def test_plugin_execute_command_fails_closed_on_invalid_utf8_token_file(store):
    target = Path(store.token_path())
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"\xff\xfe\xfd")

    server = _server(store)
    response = server.execute_command({"type": "ping"})
    assert response["status"] == "error"
    assert "not valid UTF-8" in response["message"]
    assert str(target) in response["message"]


def test_plugin_socket_replies_with_error_without_disconnecting_on_invalid_utf8_token_file(store):
    target = Path(store.token_path())
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"\xff\xfe\xfd")

    server = _server(store)
    server.running = True
    ours, theirs = socket.socketpair()
    try:
        ours.setblocking(False)
        theirs.settimeout(1)
        server.clients[ours] = bytearray()

        payload = json.dumps({"type": "ping"}).encode("utf-8")
        theirs.sendall(HEADER_STRUCT.pack(len(payload)) + payload)
        select.select([ours], [], [], 1.0)
        server.process_server()

        (length,) = HEADER_STRUCT.unpack(theirs.recv(4))
        reply = json.loads(theirs.recv(length))
        assert reply["status"] == "error"
        assert "not valid UTF-8" in reply["message"]
        assert ours in server.clients
    finally:
        ours.close()
        theirs.close()
