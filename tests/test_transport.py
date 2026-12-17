"""The socket transport: _send_sync's retry schedule, framing, the shared secret, version drift."""

import json
import re
from unittest.mock import MagicMock, patch

import pytest

import qgis_mcp.server as srv
from conftest import make_ctx
from qgis_mcp import protocol
from qgis_mcp.helpers import HEADER_STRUCT, enrich_diagnose, get_auth_token
from qgis_mcp.protocol import CommandTimeout, get_client_version
from qgis_mcp.server import QgisMCPClient, ToolError, _send_sync


def test_send_unwraps_success_envelope(mock_connection):
    mock_connection.returns({"pong": True})
    result = _send_sync("ping")
    assert result == {"pong": True}
    mock_connection.send_command.assert_called_once_with("ping", None, timeout=30)


def test_send_raises_on_error(mock_connection):
    mock_connection.send_command.return_value = {"status": "error", "message": "Layer not found"}
    with pytest.raises(ToolError, match="Layer not found"):
        _send_sync("get_layer_features", {"layer_id": "bad_id"})


def test_send_raises_on_none_response(mock_connection):
    mock_connection.send_command.return_value = None
    with pytest.raises(ToolError, match="No response"):
        _send_sync("ping")


def test_send_passes_timeout(mock_connection):
    mock_connection.returns({})
    _send_sync("execute_processing", {"algorithm": "test"}, timeout=60)
    mock_connection.send_command.assert_called_once_with(
        "execute_processing", {"algorithm": "test"}, timeout=60
    )


def test_send_empty_result(mock_connection):
    mock_connection.send_command.return_value = {"status": "success"}
    result = _send_sync("ping")
    assert result == {}


def test_send_retries_on_broken_pipe(connected):
    """When send_command raises BrokenPipeError, _send_sync reconnects and retries."""
    first_client = MagicMock(spec=QgisMCPClient)
    first_client.socket = MagicMock()
    first_client.socket.getpeername.return_value = ("localhost", 9876)
    first_client.send_command.side_effect = BrokenPipeError("[Errno 32] Broken pipe")

    second_client = MagicMock(spec=QgisMCPClient)
    second_client.socket = MagicMock()
    second_client.socket.getpeername.return_value = ("localhost", 9876)
    second_client.send_command.return_value = {"status": "success", "result": {"pong": True}}

    connected("default")  # already-connected state: the shorter retry schedule
    with (
        patch(
            "qgis_mcp.server.get_qgis_connection",
            side_effect=[first_client, second_client],
        ),
        patch("qgis_mcp.server._invalidate_connection"),
        patch("qgis_mcp.server.time.sleep"),
    ):
        result = _send_sync("ping")

    assert result == {"pong": True}
    first_client.send_command.assert_called_once()
    second_client.send_command.assert_called_once()


def test_send_raises_after_retry_fails(connected):
    """When all retry attempts raise connection errors, the last propagates."""
    client = MagicMock(spec=QgisMCPClient)
    client.socket = MagicMock()
    client.socket.getpeername.return_value = ("localhost", 9876)
    client.send_command.side_effect = ConnectionResetError("Connection reset")

    connected("default")  # already-connected state: 3 retries
    with (
        patch("qgis_mcp.server.get_qgis_connection", return_value=client),
        patch("qgis_mcp.server._invalidate_connection"),
        patch("qgis_mcp.server.time.sleep"),
        pytest.raises(ConnectionResetError),
    ):
        _send_sync("ping")

    assert client.send_command.call_count == 3  # 3 attempts with backoff


def test_first_connect_uses_patient_retries(cold_start):
    """First connection attempt uses more retries (5) with longer delays."""
    client = MagicMock(spec=QgisMCPClient)
    client.socket = MagicMock()
    client.socket.getpeername.return_value = ("localhost", 9876)
    client.send_command.side_effect = ConnectionRefusedError("Connection refused")

    with (
        patch("qgis_mcp.server.get_qgis_connection", return_value=client),
        patch("qgis_mcp.server._invalidate_connection"),
        patch("qgis_mcp.server.time.sleep") as mock_sleep,
        pytest.raises(ConnectionRefusedError),
    ):
        _send_sync("ping")

    assert client.send_command.call_count == 5  # 5 patient retries
    # Verify escalating delays: 1.0, 2.0, 3.0, 5.0
    delays = [call.args[0] for call in mock_sleep.call_args_list]
    assert delays == [1.0, 2.0, 3.0, 5.0]


def test_command_timeout_is_not_retried(connected):
    """A timed-out command already reached QGIS, so retrying would run it twice."""
    client = MagicMock(spec=QgisMCPClient)
    client.socket = MagicMock()
    client.socket.getpeername.return_value = ("localhost", 9876)
    client.send_command.side_effect = CommandTimeout("Socket operation timed out after 30s")

    connected("default")
    with (
        patch("qgis_mcp.server.get_qgis_connection", return_value=client),
        patch("qgis_mcp.server._invalidate_connection") as mock_invalidate,
        patch("qgis_mcp.server.time.sleep") as mock_sleep,
        pytest.raises(CommandTimeout),
    ):
        _send_sync("add_raster_layer", {"path": "/tmp/x.tif"})

    assert client.send_command.call_count == 1
    mock_sleep.assert_not_called()
    # The socket still has an abandoned response coming, so it must go.
    mock_invalidate.assert_called_once_with("default")


def test_connect_timeout_still_retries(cold_start):
    """A slow *connect* leaves nothing running in QGIS, so patience still applies."""
    failure = ConnectionError("Could not connect to QGIS instance 'default'")
    failure.__cause__ = TimeoutError("timed out")

    with (
        patch("qgis_mcp.server.get_qgis_connection", side_effect=failure) as mock_connect,
        patch("qgis_mcp.server._invalidate_connection"),
        patch("qgis_mcp.server.time.sleep"),
        pytest.raises(ConnectionError),
    ):
        _send_sync("ping")

    assert mock_connect.call_count == 5


def test_client_send_command_no_socket():
    client = QgisMCPClient()
    with pytest.raises(ConnectionError):
        client.send_command("ping")


@pytest.mark.asyncio
async def test_diagnose_tool(mock_connection):
    mock_connection.returns(
        {
            "status": "healthy",
            "checks": [
                {
                    "name": "qgis",
                    "status": "ok",
                    "detail": {
                        "qgis_version": "3.34.0",
                        "python_version": "3.12.0",
                        "qt_version": "5.15.2",
                    },
                },
                {"name": "plugin_version", "status": "ok", "detail": "0.1.3"},
                {"name": "connected_clients", "status": "ok", "detail": 1},
                {"name": "processing_providers", "status": "ok", "detail": ["native", "gdal"]},
                {
                    "name": "project",
                    "status": "ok",
                    "detail": {"loaded": True, "path": "/tmp/test.qgz", "layer_count": 3},
                },
            ],
        }
    )

    ctx = make_ctx()
    with patch("qgis_mcp.helpers.get_client_version", return_value="0.1.3"):
        output = await srv.diagnose(ctx)
    assert output["status"] == "healthy"
    # Should have added version_match check
    names = [c["name"] for c in output["checks"]]
    assert "version_match" in names
    ctx.info.assert_awaited_once_with("Running diagnostics...")


@pytest.mark.asyncio
async def test_diagnose_version_mismatch(mock_connection):
    mock_connection.returns(
        {
            "status": "healthy",
            "checks": [
                {"name": "plugin_version", "status": "ok", "detail": "0.1.2"},
            ],
        }
    )

    ctx = make_ctx()
    with patch("qgis_mcp.helpers.get_client_version", return_value="0.1.3"):
        output = await srv.diagnose(ctx)
    assert output["status"] == "degraded"
    version_check = next(c for c in output["checks"] if c["name"] == "version_match")
    assert version_check["status"] == "mismatch"


def test_get_auth_token_disabled_by_default(monkeypatch, tmp_path):
    from qgis_mcp import token_store

    monkeypatch.delenv("QGIS_MCP_TOKEN", raising=False)
    monkeypatch.setattr(token_store, "_config_root", lambda: tmp_path / "config")
    assert get_auth_token() is None
    # Whitespace-only is treated as unset.
    monkeypatch.setenv("QGIS_MCP_TOKEN", "   ")
    assert get_auth_token() is None


def test_get_auth_token_when_set(monkeypatch, tmp_path):
    from qgis_mcp import token_store

    monkeypatch.setattr(token_store, "_config_root", lambda: tmp_path / "config")
    monkeypatch.setenv("QGIS_MCP_TOKEN", "s3cr3t")
    assert get_auth_token() == "s3cr3t"


def test_get_auth_token_reads_file(monkeypatch, tmp_path):
    from qgis_mcp import protocol, token_store

    monkeypatch.delenv("QGIS_MCP_TOKEN", raising=False)
    monkeypatch.setattr(token_store, "_config_root", lambda: tmp_path)
    token_store.write_token("file-secret")
    assert protocol.get_auth_token() == "file-secret"


def test_get_auth_token_env_overrides_file(monkeypatch, tmp_path):
    from qgis_mcp import protocol, token_store

    monkeypatch.setattr(token_store, "_config_root", lambda: tmp_path)
    token_store.write_token("file-secret")
    monkeypatch.setenv("QGIS_MCP_TOKEN", "env-secret")
    assert protocol.get_auth_token() == "env-secret"


def _client_capturing_send(response):
    """A QgisMCPClient whose socket captures sent bytes and returns a framed
    response, so we can inspect the exact command payload that was sent."""
    client = QgisMCPClient()
    client.socket = MagicMock()
    sent = bytearray()
    client.socket.sendall.side_effect = lambda b: sent.extend(b)

    resp_bytes = json.dumps(response).encode("utf-8")
    frames = [HEADER_STRUCT.pack(len(resp_bytes)), resp_bytes]

    def fake_recv_exact(n):
        return frames.pop(0)

    client._recv_exact = fake_recv_exact  # type: ignore[method-assign]
    return client, sent


def _sent_command(sent):
    """Decode the JSON command from captured (header + payload) bytes."""
    return json.loads(bytes(sent)[4:].decode("utf-8"))


def test_send_command_attaches_token_when_set(monkeypatch):
    monkeypatch.setenv("QGIS_MCP_TOKEN", "tok123")
    client, sent = _client_capturing_send({"status": "success", "result": {}})
    client.send_command("ping")
    assert _sent_command(sent)["token"] == "tok123"


def test_send_command_omits_token_when_unset(monkeypatch):
    monkeypatch.delenv("QGIS_MCP_TOKEN", raising=False)
    client, sent = _client_capturing_send({"status": "success", "result": {}})
    client.send_command("ping")
    assert "token" not in _sent_command(sent)


def test_client_announces_its_version_on_every_command():
    """The plugin can only warn about drift if the client says who it is."""
    client, sent = _client_capturing_send({"status": "success", "result": {}})
    client.send_command("ping")

    assert _sent_command(sent)["client_version"] == get_client_version()


def test_diagnose_mismatch_carries_an_actionable_fix():
    """A reported mismatch is useless unless it says what to run."""
    result = {"status": "healthy", "checks": [{"name": "plugin_version", "detail": "9.9.9"}]}
    with patch("qgis_mcp.helpers.get_client_version", return_value="0.1.0"):
        enriched = enrich_diagnose(result)
    check = next(c for c in enriched["checks"] if c["name"] == "version_match")
    assert check["status"] == "mismatch"
    fix = check["detail"]["fix"]
    assert fix, check
    # Whichever install type is detected, the command must be runnable as-is.
    assert fix.startswith("uv "), fix
    assert "cache clean" in fix or "sync" in fix, fix
    # Never tell someone to move their own working tree around. Matched on a git
    # *invocation*, not the substring: a repo path may well contain "git".
    assert "git pull" not in fix, fix
    assert not re.search(r"(^|\s|&&)\s*git\s", fix), fix
    # A mismatch is advisory, and the report has to say so.
    assert "recommended" in check["detail"]["note"], check


def test_diagnose_match_has_no_fix_field():
    """No mismatch, no instruction - the field is the signal, not decoration."""
    result = {"status": "healthy", "checks": [{"name": "plugin_version", "detail": "1.2.3"}]}
    with patch("qgis_mcp.helpers.get_client_version", return_value="1.2.3"):
        enriched = enrich_diagnose(result)
    check = next(c for c in enriched["checks"] if c["name"] == "version_match")
    assert check["status"] == "ok"
    assert "fix" not in check["detail"]


def test_client_version_is_length_capped():
    """It reaches a QGIS user, so it is bounded before it goes on the wire."""
    original = protocol._client_version
    try:
        protocol._client_version = None
        with patch("qgis_mcp.protocol.importlib.metadata.version", return_value="x" * 200):
            assert len(protocol.get_client_version()) == protocol.MAX_VERSION_LENGTH
    finally:
        protocol._client_version = original


def test_client_connects_through_create_connection_for_ipv6(monkeypatch):
    from qgis_mcp import client as client_mod

    fake = MagicMock()
    create = MagicMock(return_value=fake)
    monkeypatch.setattr(client_mod.socket, "create_connection", create)

    c = client_mod.QgisMCPClient("::1", 9878)

    assert c.connect(timeout=3) is True
    create.assert_called_once_with(("::1", 9878), timeout=3)
    fake.setsockopt.assert_called_once()
    fake.settimeout.assert_called_once_with(None)


def test_setup_logging_falls_back_to_stderr_when_log_path_is_unwritable(monkeypatch, tmp_path):
    bad_file = tmp_path / "nonexistent_file_as_dir"
    bad_file.write_text("file blocking mkdir", encoding="utf-8")
    monkeypatch.setenv("QGIS_MCP_LOG_FILE", str(bad_file / "sub" / "server.log"))
    try:
        log = srv._setup_logging()
        assert log is not None
    finally:
        monkeypatch.setenv("QGIS_MCP_LOG_FILE", "")
        srv._setup_logging()


def test_client_send_command_rejects_non_positive_timeout_before_socket_io():
    client = QgisMCPClient()
    client.socket = MagicMock()
    with pytest.raises(ValueError, match="timeout must be positive"):
        client.send_command("ping", timeout=0)
    client.socket.sendall.assert_not_called()


@pytest.mark.asyncio
async def test_handle_completion_ignores_malformed_layer_entries(mock_connection):
    from types import SimpleNamespace

    srv._completion_cache.clear()
    srv._completion_cache_at = 0.0
    mock_connection.returns(
        {
            "layers": [
                "not-a-dict",
                {"name": "missing id"},
                {"id": 123},
                {"id": "roads_1"},
            ]
        }
    )

    completion = await srv.handle_completion(None, SimpleNamespace(name="layer_id", value="roads"))
    assert completion is not None
    assert completion.values == ["roads_1"]


def test_streamable_http_refuses_to_proxy_an_active_shared_token_by_default(monkeypatch):
    monkeypatch.setenv("QGIS_MCP_TRANSPORT", "streamable-http")
    monkeypatch.delenv("QGIS_MCP_ALLOW_UNAUTHENTICATED_HTTP", raising=False)
    monkeypatch.setattr(srv, "get_auth_token", lambda: "secret-token")
    run_mock = MagicMock()
    monkeypatch.setattr(srv.mcp, "run", run_mock)

    with pytest.raises(SystemExit, match="streamable-http"):
        srv.main()
    run_mock.assert_not_called()

    monkeypatch.setenv("QGIS_MCP_ALLOW_UNAUTHENTICATED_HTTP", "1")
    srv.main()
    run_mock.assert_called_once_with(transport="streamable-http")

    monkeypatch.delenv("QGIS_MCP_ALLOW_UNAUTHENTICATED_HTTP", raising=False)
    with pytest.raises(ToolError, match="streamable-http"):
        _send_sync("ping")


def test_oversized_request_raises_non_retryable_and_keeps_socket_open(connected, monkeypatch):
    """Oversized requests fail before socket writes, keep the socket open, and never retry."""
    from qgis_mcp import client as client_mod
    from qgis_mcp.protocol import PayloadTooLargeError

    monkeypatch.setattr(client_mod, "MAX_MESSAGE_SIZE", 256)
    client = QgisMCPClient()
    sock = MagicMock()
    client.socket = sock

    with pytest.raises(PayloadTooLargeError, match="Request too large"):
        client.send_command("ping", {"blob": "x" * 500})

    # Socket was never written to and remains open.
    sock.sendall.assert_not_called()
    sock.close.assert_not_called()
    assert client.socket is sock

    # _send_sync executes send_command once with zero retries and preserves the pooled socket.
    connected("default")
    with (
        patch("qgis_mcp.server.get_qgis_connection", return_value=client),
        patch("qgis_mcp.server._invalidate_connection") as mock_invalidate,
        patch("qgis_mcp.server.time.sleep") as mock_sleep,
        patch.object(client, "send_command", wraps=client.send_command) as spy_send,
        pytest.raises(PayloadTooLargeError, match="Request too large"),
    ):
        _send_sync("ping", {"blob": "x" * 500})

    assert spy_send.call_count == 1
    mock_sleep.assert_not_called()
    mock_invalidate.assert_not_called()
    assert client.socket is sock


def test_local_serialization_error_raises_non_retryable_and_keeps_socket_open(connected):
    """Local json.dumps failures raise SerializationError, keep socket open, and never retry."""
    from qgis_mcp.protocol import SerializationError

    client = QgisMCPClient()
    sock = MagicMock()
    client.socket = sock

    with pytest.raises(SerializationError, match="not JSON serializable"):
        client.send_command("ping", {"bad": {1, 2}})

    sock.sendall.assert_not_called()
    sock.close.assert_not_called()
    assert client.socket is sock

    connected("default")
    with (
        patch("qgis_mcp.server.get_qgis_connection", return_value=client),
        patch("qgis_mcp.server._invalidate_connection") as mock_invalidate,
        patch("qgis_mcp.server.time.sleep") as mock_sleep,
        patch.object(client, "send_command", wraps=client.send_command) as spy_send,
        pytest.raises(SerializationError, match="not JSON serializable"),
    ):
        _send_sync("ping", {"bad": {1, 2}})

    assert spy_send.call_count == 1
    mock_sleep.assert_not_called()
    mock_invalidate.assert_not_called()
    assert client.socket is sock


def test_oversized_response_disconnects_and_is_not_retried(connected):
    """Oversized responses disconnect the socket, avoid port-conflict message, and never retry."""
    from qgis_mcp.protocol import PayloadTooLargeError

    client = QgisMCPClient()
    sock = MagicMock()
    client.socket = sock
    oversized_len = client._MAX_RESPONSE_SIZE + 1
    header = HEADER_STRUCT.pack(oversized_len)

    def fake_recv_into(view, n):
        view[:4] = header
        return 4

    sock.recv_into.side_effect = fake_recv_into

    connected("default")
    with (
        patch("qgis_mcp.server.get_qgis_connection", return_value=client),
        patch("qgis_mcp.server._invalidate_connection") as mock_invalidate,
        patch("qgis_mcp.server.time.sleep") as mock_sleep,
        patch.object(client, "send_command", wraps=client.send_command) as spy_send,
        pytest.raises(PayloadTooLargeError) as exc_info,
    ):
        _send_sync("render_map")

    assert "Response too large" in str(exc_info.value)
    assert "another program may hold the port" not in str(exc_info.value)
    assert client.socket is None
    sock.close.assert_called_once()
    assert spy_send.call_count == 1
    mock_sleep.assert_not_called()
    mock_invalidate.assert_called_once_with("default")


def test_corrupt_response_disconnects_and_is_not_retried(connected):
    """Corrupt JSON responses disconnect the socket, raise FramingError, and never retry."""
    from qgis_mcp.protocol import FramingError

    client = QgisMCPClient()
    sock = MagicMock()
    client.socket = sock
    corrupt_body = b"not-valid-json{"
    chunks = [HEADER_STRUCT.pack(len(corrupt_body)), corrupt_body]

    def fake_recv_into(view, n):
        chunk = chunks.pop(0)
        view[: len(chunk)] = chunk
        return len(chunk)

    sock.recv_into.side_effect = fake_recv_into

    connected("default")
    with (
        patch("qgis_mcp.server.get_qgis_connection", return_value=client),
        patch("qgis_mcp.server._invalidate_connection") as mock_invalidate,
        patch("qgis_mcp.server.time.sleep") as mock_sleep,
        patch.object(client, "send_command", wraps=client.send_command) as spy_send,
        pytest.raises(FramingError) as exc_info,
    ):
        _send_sync("ping")

    assert "Invalid JSON response" in str(exc_info.value)
    assert "another program may hold the port" not in str(exc_info.value)
    assert client.socket is None
    sock.close.assert_called_once()
    assert spy_send.call_count == 1
    mock_sleep.assert_not_called()
    mock_invalidate.assert_called_once_with("default")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error_message", "expected_hint"),
    [
        ("Layer 'roads' not found", "get_layers"),
        ("Field 'pop' not found in layer", "qgis://layers/{layer_id}/schema"),
        ("Invalid CRS: 'EPSG:999999'", "transform_coordinates"),
    ],
)
async def test_send_appends_error_hints_to_plugin_tool_errors_without_duplication(
    mock_connection, error_message, expected_hint
):
    """Plugin ToolError responses include matching _get_error_hint text exactly once."""
    mock_connection.send_command.return_value = {"status": "error", "message": error_message}

    with pytest.raises(ToolError) as exc_info:
        await srv._send("get_layer_features", {"layer_id": "roads"})

    msg = str(exc_info.value)
    assert error_message in msg
    assert expected_hint in msg
    assert msg.count("HINT:") == 1


def test_client_send_command_raises_token_file_error_without_touching_socket(monkeypatch, tmp_path):
    from qgis_mcp import token_store

    monkeypatch.delenv("QGIS_MCP_TOKEN", raising=False)
    monkeypatch.setattr(token_store, "_config_root", lambda: tmp_path / "config")
    target = tmp_path / "config" / "qgis-mcp" / "token"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"\xff\xfe\xfd")

    client = QgisMCPClient()
    sock = MagicMock()
    client.socket = sock

    with pytest.raises(protocol.TokenFileError, match="not valid UTF-8"):
        client.send_command("ping")

    sock.sendall.assert_not_called()
    sock.close.assert_not_called()
    assert client.socket is sock


@pytest.mark.asyncio
async def test_send_surfaces_token_file_error_as_tool_error_without_retrying(
    connected, monkeypatch
):
    client = MagicMock(spec=QgisMCPClient)
    client.socket = MagicMock()
    client.socket.getpeername.return_value = ("localhost", 9876)
    client.send_command.side_effect = protocol.TokenFileError("Token file '/x' is not valid UTF-8.")

    connected("default")
    with (
        patch("qgis_mcp.server.get_qgis_connection", return_value=client),
        patch("qgis_mcp.server._invalidate_connection") as mock_invalidate,
        patch("qgis_mcp.server.time.sleep") as mock_sleep,
        pytest.raises(ToolError, match="not valid UTF-8"),
    ):
        await srv._send("ping")

    assert client.send_command.call_count == 1
    mock_invalidate.assert_not_called()
    mock_sleep.assert_not_called()


def test_streamable_http_fails_closed_on_invalid_utf8_token_file(monkeypatch, tmp_path):
    from qgis_mcp import token_store

    monkeypatch.delenv("QGIS_MCP_TOKEN", raising=False)
    monkeypatch.setenv("QGIS_MCP_TRANSPORT", "streamable-http")
    monkeypatch.delenv("QGIS_MCP_ALLOW_UNAUTHENTICATED_HTTP", raising=False)
    monkeypatch.setattr(token_store, "_config_root", lambda: tmp_path / "config")
    target = tmp_path / "config" / "qgis-mcp" / "token"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"\xff\xfe\xfd")

    run_mock = MagicMock()
    monkeypatch.setattr(srv.mcp, "run", run_mock)

    with pytest.raises(SystemExit, match="not valid UTF-8"):
        srv.main()
    run_mock.assert_not_called()

    with pytest.raises(ToolError, match="not valid UTF-8"):
        _send_sync("ping")
