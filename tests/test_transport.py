"""The socket transport: _send_sync's retry schedule, framing, the shared secret, version drift."""

import json
import re
import select
import socket
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import qgis_mcp.server as srv
from conftest import make_ctx
from qgis_mcp import protocol
from qgis_mcp.helpers import HEADER_STRUCT, enrich_diagnose, get_auth_token
from qgis_mcp.protocol import CommandTimeout, PostSendConnectionError, get_client_version
from qgis_mcp.server import QgisMCPClient, ToolError, _send, _send_sync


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


@pytest.mark.parametrize(
    "bad_timeout",
    [0, -1, -0.5, float("nan"), float("inf"), float("-inf"), True, False, "10"],
)
def test_client_send_command_rejects_invalid_timeouts_without_disconnecting(bad_timeout):
    client = QgisMCPClient()
    sock = MagicMock()
    client.socket = sock
    with pytest.raises(ValueError, match="timeout must be positive"):
        client.send_command("ping", timeout=bad_timeout)
    sock.sendall.assert_not_called()
    sock.close.assert_not_called()
    assert client.socket is sock


@pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf")])
def test_client_rejects_non_finite_floats_without_dropping_socket(bad_value):
    from qgis_mcp.protocol import SerializationError

    client = QgisMCPClient()
    sock = MagicMock()
    client.socket = sock

    with pytest.raises(SerializationError, match="not JSON serializable"):
        client.send_command("set_canvas_scale", {"scale": bad_value})
    sock.sendall.assert_not_called()
    sock.close.assert_not_called()
    assert client.socket is sock

    with pytest.raises(SerializationError, match="not JSON serializable"):
        client._send_and_recv_frame({"type": "ping", "params": {"x": bad_value}}, timeout=30)
    sock.sendall.assert_not_called()
    sock.close.assert_not_called()
    assert client.socket is sock


@pytest.mark.parametrize("kind", ["list", "dict"])
def test_client_rejects_circular_references_without_dropping_socket_or_retrying(connected, kind):
    from qgis_mcp.protocol import SerializationError

    if kind == "list":
        payload = []
        payload.append(payload)
    else:
        payload = {}
        payload["self"] = payload

    client = QgisMCPClient()
    sock = MagicMock()
    client.socket = sock

    with pytest.raises(SerializationError, match="not JSON serializable"):
        client.send_command("ping", {"cycle": payload})
    sock.sendall.assert_not_called()
    sock.close.assert_not_called()
    assert client.socket is sock

    with pytest.raises(SerializationError, match="not JSON serializable"):
        client._send_and_recv_frame({"type": "ping", "params": {"cycle": payload}}, timeout=30)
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
        _send_sync("ping", {"cycle": payload})

    assert spy_send.call_count == 1
    mock_sleep.assert_not_called()
    mock_invalidate.assert_not_called()
    assert client.socket is sock


@pytest.mark.asyncio
async def test_handle_completion_ignores_malformed_layer_entries(mock_connection):
    from types import SimpleNamespace

    srv._reset_completion_cache()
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
    mock_connection.send_command.assert_called_once_with(
        "get_layers",
        {"limit": 200, "offset": 0, "ids_only": True},
        timeout=srv._COMPLETION_TIMEOUT,
    )


@pytest.mark.asyncio
async def test_handle_completion_falls_back_when_older_plugin_rejects_ids_only(mock_connection):
    from types import SimpleNamespace

    srv._reset_completion_cache()
    mock_connection.send_command.side_effect = [
        {
            "status": "error",
            "message": "get_layers: unexpected parameter(s) ids_only. Accepted: limit, offset",
        },
        {
            "status": "success",
            "result": {"layers": [{"id": "parcels_1"}, {"id": "roads_1"}]},
        },
    ]

    completion = await srv.handle_completion(None, SimpleNamespace(name="layer_id", value="par"))
    assert completion is not None
    assert completion.values == ["parcels_1"]
    assert mock_connection.send_command.call_count == 2
    assert mock_connection.send_command.call_args_list[0].args == (
        "get_layers",
        {"limit": 200, "offset": 0, "ids_only": True},
    )
    assert mock_connection.send_command.call_args_list[0].kwargs == {
        "timeout": srv._COMPLETION_TIMEOUT
    }
    assert mock_connection.send_command.call_args_list[1].args == (
        "get_layers",
        {"limit": 200, "offset": 0},
    )
    assert mock_connection.send_command.call_args_list[1].kwargs == {
        "timeout": srv._COMPLETION_TIMEOUT
    }


@pytest.mark.asyncio
async def test_handle_completion_does_not_retry_unrelated_tool_error(mock_connection):
    from types import SimpleNamespace

    srv._reset_completion_cache()
    mock_connection.send_command.return_value = {
        "status": "error",
        "message": "QGIS is busy",
    }

    completion = await srv.handle_completion(None, SimpleNamespace(name="layer_id", value=""))
    assert completion is None
    assert mock_connection.send_command.call_count == 1


@pytest.mark.asyncio
async def test_handle_completion_caches_empty_layer_list_for_ttl(mock_connection):
    from types import SimpleNamespace

    srv._reset_completion_cache()
    mock_connection.returns({"layers": []})
    now = 100.0

    with patch("qgis_mcp.server.time.monotonic", side_effect=lambda: now):
        for _ in range(20):
            completion = await srv.handle_completion(
                None, SimpleNamespace(name="layer_id", value="")
            )
            assert completion is not None
            assert completion.values == []
            now += 0.2

        assert mock_connection.send_command.call_count == 1

        # Advance past TTL and verify a fresh RPC is issued.
        now += srv._COMPLETION_TTL
        completion = await srv.handle_completion(None, SimpleNamespace(name="layer_id", value=""))
        assert completion is not None
        assert completion.values == []
        assert mock_connection.send_command.call_count == 2


@pytest.mark.asyncio
async def test_handle_completion_coalesces_concurrent_expired_refreshes():
    import asyncio
    from types import SimpleNamespace

    srv._reset_completion_cache()
    entered = asyncio.Event()
    release = asyncio.Event()
    calls: list[tuple[str, dict | None, int, int | None]] = []

    async def fake_send(command_type, params=None, timeout=30, instance=None, retries=None):
        calls.append((command_type, params, timeout, retries))
        entered.set()
        await release.wait()
        return {"layers": [{"id": "roads_1"}, {"id": "roads_2"}, {"id": "parcels_1"}]}

    with patch("qgis_mcp.server._send", side_effect=fake_send):
        tasks = [
            asyncio.create_task(
                srv.handle_completion(None, SimpleNamespace(name="layer_id", value="roads"))
            )
            for _ in range(10)
        ]
        await entered.wait()
        release.set()
        results = await asyncio.gather(*tasks)

    assert len(calls) == 1
    assert calls[0] == (
        "get_layers",
        {"limit": 200, "offset": 0, "ids_only": True},
        srv._COMPLETION_TIMEOUT,
        1,
    )
    for completion in results:
        assert completion is not None
        assert completion.values == ["roads_1", "roads_2"]


@pytest.mark.asyncio
async def test_handle_completion_cold_start_refused_port_fails_fast(cold_start, monkeypatch):
    import sys
    import time
    from types import SimpleNamespace

    srv._reset_completion_cache()

    # Reserve an ephemeral localhost port and close it immediately so TCP connect refuses.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        unused_port = probe.getsockname()[1]

    monkeypatch.setenv("QGIS_MCP_HOST", "127.0.0.1")
    monkeypatch.setenv("QGIS_MCP_PORT", str(unused_port))
    monkeypatch.delenv("QGIS_MCP_INSTANCES", raising=False)

    with (
        patch.object(QgisMCPClient, "connect", wraps=QgisMCPClient.connect, autospec=True) as spy,
        patch("qgis_mcp.server.time.sleep") as mock_sleep,
    ):
        started = time.monotonic()
        completion = await srv.handle_completion(None, SimpleNamespace(name="layer_id", value=""))
        elapsed = time.monotonic() - started

    assert completion is None
    assert spy.call_count == 1
    mock_sleep.assert_not_called()
    max_elapsed = 0.05 if sys.platform != "win32" else 5.0
    assert elapsed < max_elapsed


@pytest.mark.asyncio
async def test_handle_completion_error_backoff_suppresses_probes_until_expiry():
    import asyncio
    from types import SimpleNamespace

    srv._reset_completion_cache()
    now = 50.0
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = 0
    should_fail = True

    async def fake_send(command_type, params=None, timeout=30, instance=None, retries=None):
        nonlocal calls
        calls += 1
        if should_fail:
            entered.set()
            await release.wait()
            raise ConnectionRefusedError("refused")
        return {"layers": [{"id": "rivers_1"}]}

    with (
        patch("qgis_mcp.server._send", side_effect=fake_send),
        patch("qgis_mcp.server.time.monotonic", side_effect=lambda: now),
    ):
        # Concurrent callers arriving on a failing refresh coalesce into 1 attempt and
        # activate the negative-cache backoff window for all waiters.
        tasks = [
            asyncio.create_task(
                srv.handle_completion(None, SimpleNamespace(name="layer_id", value=""))
            )
            for _ in range(5)
        ]
        await entered.wait()
        release.set()
        initial_results = await asyncio.gather(*tasks)
        assert all(c is None for c in initial_results)
        assert calls == 1

        # Repeated calls within the backoff window issue 0 probes.
        now += 1.0
        for _ in range(5):
            assert (
                await srv.handle_completion(None, SimpleNamespace(name="layer_id", value=""))
                is None
            )
        assert calls == 1

        # Once backoff expires, completion probes QGIS again and recovers.
        now += srv._COMPLETION_ERROR_TTL
        should_fail = False
        recovered = await srv.handle_completion(None, SimpleNamespace(name="layer_id", value="riv"))
        assert recovered is not None
        assert recovered.values == ["rivers_1"]
        assert calls == 2


@pytest.mark.asyncio
async def test_handle_completion_caches_ids_only_downgrade_across_ttl_cycles(mock_connection):
    from types import SimpleNamespace

    srv._reset_completion_cache()
    now = 200.0

    def older_plugin_send(command_type, params=None, timeout=30):
        if params and "ids_only" in params:
            return {
                "status": "error",
                "message": "get_layers: unexpected parameter(s) ids_only. Accepted: limit, offset",
            }
        return {
            "status": "success",
            "result": {"layers": [{"id": "parcels_1"}, {"id": "roads_1"}]},
        }

    mock_connection.send_command.side_effect = older_plugin_send

    with patch("qgis_mcp.server.time.monotonic", side_effect=lambda: now):
        for cycle in range(5):
            completion = await srv.handle_completion(
                None, SimpleNamespace(name="layer_id", value="par")
            )
            assert completion is not None
            assert completion.values == ["parcels_1"]
            if cycle < 4:
                now += srv._COMPLETION_TTL + 1.0

    # 2 RPCs on cycle 1 (ids_only probe + fallback) + 1 RPC on each of cycles 2..5 = 6 total.
    assert mock_connection.send_command.call_count == 6
    assert mock_connection.send_command.call_args_list[0].args == (
        "get_layers",
        {"limit": 200, "offset": 0, "ids_only": True},
    )
    for call in mock_connection.send_command.call_args_list[1:]:
        assert call.args == ("get_layers", {"limit": 200, "offset": 0})
        assert call.kwargs == {"timeout": srv._COMPLETION_TIMEOUT}


@pytest.mark.asyncio
async def test_handle_completion_records_cache_timestamp_after_rpc_completes():
    from types import SimpleNamespace

    srv._reset_completion_cache()
    now = 100.0

    async def slow_send(command_type, params=None, timeout=30, instance=None, retries=None):
        nonlocal now
        now += 1.5  # simulate RPC latency
        return {"layers": [{"id": "buildings_1"}]}

    with (
        patch("qgis_mcp.server._send", side_effect=slow_send),
        patch("qgis_mcp.server.time.monotonic", side_effect=lambda: now),
    ):
        completion = await srv.handle_completion(
            None, SimpleNamespace(name="layer_id", value="build")
        )
        assert completion is not None
        assert completion.values == ["buildings_1"]
        assert srv._completion_cache_at == 101.5


def test_handle_completion_works_across_multiple_event_loops(mock_connection):
    import asyncio
    from types import SimpleNamespace

    srv._reset_completion_cache()
    mock_connection.returns({"layers": [{"id": "lakes_1"}]})

    first = asyncio.run(srv.handle_completion(None, SimpleNamespace(name="layer_id", value="lake")))
    assert first is not None
    assert first.values == ["lakes_1"]

    # Expire the cache and refresh on a brand-new event loop to ensure no cross-loop lock error.
    srv._completion_cache_at -= srv._COMPLETION_TTL + 1.0
    second = asyncio.run(
        srv.handle_completion(None, SimpleNamespace(name="layer_id", value="lake"))
    )
    assert second is not None
    assert second.values == ["lakes_1"]
    assert mock_connection.send_command.call_count == 2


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


@pytest.mark.asyncio
async def test_server_lifespan_waits_for_active_send_sync_before_disconnecting(monkeypatch):
    import asyncio
    import threading

    in_send = threading.Event()
    release_send = threading.Event()
    disconnected = threading.Event()
    events: list[str] = []

    client = MagicMock(spec=QgisMCPClient)
    client.socket = MagicMock()
    client.socket.getpeername.return_value = ("localhost", 9878)
    client.is_alive.return_value = True

    def blocking_send_command(command_type, params=None, timeout=30):
        in_send.set()
        assert release_send.wait(timeout=5.0)
        events.append("send_done")
        return {"status": "success", "result": {"ok": True}}

    def record_disconnect():
        events.append("disconnect")
        disconnected.set()

    client.send_command.side_effect = blocking_send_command
    client.disconnect.side_effect = record_disconnect

    monkeypatch.setitem(srv._qgis_connections, "default", client)

    send_task = asyncio.create_task(asyncio.to_thread(_send_sync, "ping", None, 30, "default", 1))
    assert await asyncio.to_thread(in_send.wait, 5.0)

    async def run_lifespan():
        async with srv.server_lifespan(srv.mcp):
            pass

    shutdown_task = asyncio.create_task(run_lifespan())
    await asyncio.sleep(0.05)
    assert not disconnected.is_set()
    assert not shutdown_task.done()

    release_send.set()
    result, _ = await asyncio.gather(send_task, shutdown_task)
    assert result == {"ok": True}
    assert events == ["send_done", "disconnect"]
    assert "default" not in srv._qgis_connections


@pytest.mark.parametrize("bad_transport", ["sse", "http", "", "   "])
def test_main_rejects_unknown_transport(monkeypatch, bad_transport):
    monkeypatch.setenv("QGIS_MCP_TRANSPORT", bad_transport)
    run_mock = MagicMock()
    monkeypatch.setattr(srv.mcp, "run", run_mock)

    with pytest.raises(SystemExit) as exc_info:
        srv.main()

    msg = str(exc_info.value)
    assert repr(bad_transport.strip()) in msg
    assert "stdio" in msg
    assert "streamable-http" in msg
    run_mock.assert_not_called()


def test_main_strips_whitespace_on_valid_transports(monkeypatch):
    monkeypatch.setattr(srv, "get_auth_token", lambda: None)
    run_mock = MagicMock()
    monkeypatch.setattr(srv.mcp, "run", run_mock)

    monkeypatch.setenv("QGIS_MCP_TRANSPORT", "  stdio  ")
    srv.main()
    run_mock.assert_called_once_with()

    run_mock.reset_mock()
    monkeypatch.setenv("QGIS_MCP_TRANSPORT", "  streamable-http  ")
    srv.main()
    run_mock.assert_called_once_with(transport="streamable-http")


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


# ---------------------------------------------------------------------------
# Socket liveness probe on checkout & pre-send vs post-send retry gating
# ---------------------------------------------------------------------------


def test_get_qgis_connection_replaces_peer_closed_socket_immediately(clean_pool, monkeypatch):
    """A peer-closed loopback socket in CLOSE_WAIT is replaced on the very next checkout."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(2)
    port = listener.getsockname()[1]
    accepted: list[socket.socket] = []

    try:
        monkeypatch.setenv("QGIS_MCP_HOST", "127.0.0.1")
        monkeypatch.setenv("QGIS_MCP_PORT", str(port))
        monkeypatch.delenv("QGIS_MCP_INSTANCES", raising=False)

        first = srv.get_qgis_connection("default")
        peer1, _ = listener.accept()
        accepted.append(peer1)

        # While the peer stays open and idle, the pooled connection is reused.
        assert first.is_alive() is True
        assert srv.get_qgis_connection("default") is first

        # Peer closes the socket, putting the client end in CLOSE_WAIT immediately (<5s).
        peer1.close()
        # Wait until the FIN reaches our loopback socket so the probe is deterministic.
        ready, _, _ = select.select([first.socket], [], [], 1.0)
        assert ready, "peer FIN did not arrive on loopback socket"

        assert first.is_alive() is False

        # The very next checkout detects CLOSE_WAIT and opens a fresh connection.
        second = srv.get_qgis_connection("default")
        peer2, _ = listener.accept()
        accepted.append(peer2)

        assert second is not first
        assert first.socket is None
        assert second.is_alive() is True
    finally:
        for sock in accepted:
            sock.close()
        listener.close()


def test_get_qgis_connection_replaces_socket_with_residual_bytes(clean_pool, monkeypatch):
    """An idle pooled socket with unexpected residual bytes is treated as unhealthy and replaced."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(2)
    port = listener.getsockname()[1]
    accepted: list[socket.socket] = []

    try:
        monkeypatch.setenv("QGIS_MCP_HOST", "127.0.0.1")
        monkeypatch.setenv("QGIS_MCP_PORT", str(port))
        monkeypatch.delenv("QGIS_MCP_INSTANCES", raising=False)

        first = srv.get_qgis_connection("default")
        peer1, _ = listener.accept()
        accepted.append(peer1)

        # Unsolicited bytes arrive on an idle socket (e.g. desynced framing).
        peer1.sendall(b"stale")
        ready, _, _ = select.select([first.socket], [], [], 1.0)
        assert ready, "residual bytes did not arrive on loopback socket"

        assert first.is_alive() is False

        second = srv.get_qgis_connection("default")
        peer2, _ = listener.accept()
        accepted.append(peer2)

        assert second is not first
        assert first.socket is None
        assert second.is_alive() is True
    finally:
        for sock in accepted:
            sock.close()
        listener.close()


def test_client_send_command_raises_pre_send_error_when_sendall_fails():
    """Writing failure before transmission raises a pre-send ConnectionError, not post-send."""
    client = QgisMCPClient()
    sock = MagicMock()
    sock.sendall.side_effect = BrokenPipeError("[Errno 32] Broken pipe")
    client.socket = sock

    with pytest.raises(BrokenPipeError) as exc_info:
        client.send_command("add_features", {"layer_id": "l1", "features": []})

    assert not isinstance(exc_info.value, PostSendConnectionError)
    assert client.socket is None
    sock.close.assert_called_once()


def test_client_send_command_raises_post_send_error_when_recv_exact_fails():
    """Disconnects in _recv_exact after sendall raise PostSendConnectionError and disconnect."""
    client = QgisMCPClient()
    sock = MagicMock()
    client.socket = sock
    client._recv_exact = MagicMock(side_effect=ConnectionError("Connection closed"))  # type: ignore[method-assign]

    with pytest.raises(PostSendConnectionError, match="verify project state"):
        client.send_command("add_features", {"layer_id": "l1", "features": []})

    sock.sendall.assert_called_once()
    assert client.socket is None
    sock.close.assert_called_once()


def test_client_send_command_raises_post_send_error_when_json_loads_fails():
    """Malformed JSON response after sendall raises FramingError and disconnects."""
    from qgis_mcp.protocol import FramingError

    client = QgisMCPClient()
    sock = MagicMock()
    client.socket = sock
    bad_payload = b"{not valid json"
    frames = [HEADER_STRUCT.pack(len(bad_payload)), bad_payload]
    client._recv_exact = MagicMock(side_effect=lambda _n: frames.pop(0))  # type: ignore[method-assign]

    with pytest.raises(FramingError, match="Invalid JSON response"):
        client.send_command("execute_code", {"code": "x = 1"})

    sock.sendall.assert_called_once()
    assert client.socket is None
    sock.close.assert_called_once()


def test_client_send_command_preserves_command_timeout_after_sendall():
    """TimeoutError during response read still raises CommandTimeout, not PostSendConnectionError."""
    client = QgisMCPClient()
    sock = MagicMock()
    client.socket = sock
    client._recv_exact = MagicMock(side_effect=TimeoutError("timed out"))  # type: ignore[method-assign]

    with pytest.raises(CommandTimeout) as exc_info:
        client.send_command("ping", timeout=5)

    assert not isinstance(exc_info.value, PostSendConnectionError)
    assert client.socket is None


@pytest.mark.parametrize(
    "command_type",
    ["add_features", "delete_features", "execute_code", "create_new_project"],
)
def test_send_sync_does_not_retry_mutating_commands_on_post_send_disconnect(
    connected, command_type
):
    """Post-send disconnects never re-execute mutating commands."""
    client = MagicMock(spec=QgisMCPClient)
    client.send_command.side_effect = PostSendConnectionError(
        "Connection lost after sending command; verify project state."
    )

    connected("default")
    with (
        patch("qgis_mcp.server.get_qgis_connection", return_value=client),
        patch("qgis_mcp.server._invalidate_connection") as mock_invalidate,
        patch("qgis_mcp.server.time.sleep") as mock_sleep,
        pytest.raises(PostSendConnectionError, match="verify project state"),
    ):
        _send_sync(command_type, {})

    assert client.send_command.call_count == 1
    mock_sleep.assert_not_called()
    mock_invalidate.assert_called_once_with("default")


@pytest.mark.parametrize(
    "command_type",
    ["add_features", "delete_features", "execute_code", "create_new_project"],
)
def test_send_sync_still_retries_mutating_commands_on_pre_send_connect_failure(
    connected, command_type
):
    """Pre-send connect failures still retry mutating commands on the normal schedule."""
    second_client = MagicMock(spec=QgisMCPClient)
    second_client.send_command.return_value = {"status": "success", "result": {"ok": True}}

    connected("default")
    with (
        patch(
            "qgis_mcp.server.get_qgis_connection",
            side_effect=[ConnectionError("Could not connect"), second_client],
        ) as mock_connect,
        patch("qgis_mcp.server._invalidate_connection"),
        patch("qgis_mcp.server.time.sleep") as mock_sleep,
    ):
        result = _send_sync(command_type, {})

    assert result == {"ok": True}
    assert mock_connect.call_count == 2
    second_client.send_command.assert_called_once()
    mock_sleep.assert_called_once_with(0.5)


@pytest.mark.parametrize("command_type", ["ping", "get_layers", "get_project_info"])
def test_send_sync_retries_read_only_commands_on_post_send_disconnect(connected, command_type):
    """Allowlisted read-only commands recover automatically from post-send disconnects."""
    first_client = MagicMock(spec=QgisMCPClient)
    first_client.send_command.side_effect = PostSendConnectionError("Connection lost after send")
    second_client = MagicMock(spec=QgisMCPClient)
    second_client.send_command.return_value = {"status": "success", "result": {"ok": True}}

    connected("default")
    with (
        patch(
            "qgis_mcp.server.get_qgis_connection",
            side_effect=[first_client, second_client],
        ),
        patch("qgis_mcp.server._invalidate_connection") as mock_invalidate,
        patch("qgis_mcp.server.time.sleep") as mock_sleep,
    ):
        result = _send_sync(command_type)

    assert result == {"ok": True}
    first_client.send_command.assert_called_once()
    second_client.send_command.assert_called_once()
    mock_invalidate.assert_called_once_with("default")
    mock_sleep.assert_called_once_with(0.5)


@pytest.mark.asyncio
async def test_async_send_gates_post_send_retries_for_mutations_and_allows_read_only(connected):
    """Async _send enforces the same post-send retry gate as _send_sync."""
    mutating_client = MagicMock(spec=QgisMCPClient)
    mutating_client.send_command.side_effect = PostSendConnectionError(
        "Connection lost after sending command; verify project state."
    )

    connected("default")
    with (
        patch("qgis_mcp.server.get_qgis_connection", return_value=mutating_client),
        patch("qgis_mcp.server._invalidate_connection"),
        patch("qgis_mcp.server.asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
        pytest.raises(ToolError, match="verify project state"),
    ):
        await _send("add_features", {"layer_id": "l1", "features": []})

    assert mutating_client.send_command.call_count == 1
    mock_sleep.assert_not_awaited()

    ro_first = MagicMock(spec=QgisMCPClient)
    ro_first.send_command.side_effect = PostSendConnectionError("Connection lost after send")
    ro_second = MagicMock(spec=QgisMCPClient)
    ro_second.send_command.return_value = {"status": "success", "result": {"layers": []}}

    with (
        patch("qgis_mcp.server.get_qgis_connection", side_effect=[ro_first, ro_second, ro_second]),
        patch("qgis_mcp.server._invalidate_connection"),
        patch("qgis_mcp.server.asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
    ):
        result = await _send("get_layers")

    assert result == {"layers": []}
    ro_first.send_command.assert_called_once()
    ro_second.send_command.assert_called_once()
    mock_sleep.assert_awaited_once_with(0.5)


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


def test_streamable_http_send_sync_resolves_token_once_outside_instance_lock(
    connected, monkeypatch
):
    from qgis_mcp import client as client_mod

    monkeypatch.setenv("QGIS_MCP_TRANSPORT", "streamable-http")
    monkeypatch.setenv("QGIS_MCP_ALLOW_UNAUTHENTICATED_HTTP", "1")

    client = QgisMCPClient()
    sent_payloads: list[dict] = []

    def fake_send_and_recv(command, timeout):
        sent_payloads.append(command)
        return {"status": "success", "result": {"pong": True}}

    client.socket = MagicMock()
    monkeypatch.setattr(client, "_send_and_recv_frame", fake_send_and_recv)
    connected("default")

    lock = srv._get_instance_lock("default")
    current_token: dict[str, str | None] = {"value": "http-secret"}
    call_records: list[tuple[str, bool]] = []

    def make_counter(label):
        def _resolve():
            call_records.append((label, lock.locked()))
            return current_token["value"]

        return _resolve

    monkeypatch.setattr(srv, "get_auth_token", make_counter("server"))
    monkeypatch.setattr(client_mod, "get_auth_token", make_counter("client"))

    with patch("qgis_mcp.server.get_qgis_connection", return_value=client):
        result = _send_sync("ping")
        assert result == {"pong": True}
        assert call_records == [("server", False)]
        assert sent_payloads[-1]["token"] == "http-secret"

        # Also verify None token is NOT re-resolved inside client.send_command().
        call_records.clear()
        current_token["value"] = None
        result = _send_sync("ping")
        assert result == {"pong": True}
        assert call_records == [("server", False)]
        assert "token" not in sent_payloads[-1]


def test_streamable_http_send_sync_re_resolves_token_on_retry(connected, monkeypatch):
    from qgis_mcp import client as client_mod

    monkeypatch.setenv("QGIS_MCP_TRANSPORT", "streamable-http")
    monkeypatch.setenv("QGIS_MCP_ALLOW_UNAUTHENTICATED_HTTP", "1")

    sent_payloads: list[dict] = []
    tokens = iter(["token-attempt-1", "token-attempt-2"])
    resolve_calls: list[str] = []

    def resolve_server():
        resolve_calls.append("server")
        return next(tokens)

    def resolve_client():
        resolve_calls.append("client")
        raise AssertionError("client.get_auth_token() should not be called when pre-resolved")

    monkeypatch.setattr(srv, "get_auth_token", resolve_server)
    monkeypatch.setattr(client_mod, "get_auth_token", resolve_client)

    first_client = QgisMCPClient()
    first_client.socket = MagicMock()

    def fail_first(command, timeout):
        sent_payloads.append(command)
        raise BrokenPipeError("broken pipe")

    monkeypatch.setattr(first_client, "_send_and_recv_frame", fail_first)

    second_client = QgisMCPClient()
    second_client.socket = MagicMock()

    def succeed_second(command, timeout):
        sent_payloads.append(command)
        return {"status": "success", "result": {"pong": True}}

    monkeypatch.setattr(second_client, "_send_and_recv_frame", succeed_second)

    connected("default")
    with (
        patch("qgis_mcp.server.get_qgis_connection", side_effect=[first_client, second_client]),
        patch("qgis_mcp.server.time.sleep"),
    ):
        result = _send_sync("ping")

    assert result == {"pong": True}
    assert resolve_calls == ["server", "server"]
    assert [p["token"] for p in sent_payloads] == ["token-attempt-1", "token-attempt-2"]


def test_client_send_command_optional_auth_token_backward_compatible(monkeypatch):
    from qgis_mcp import client as client_mod

    client = QgisMCPClient()
    client.socket = MagicMock()
    sent_payloads: list[dict] = []
    monkeypatch.setattr(
        client,
        "_send_and_recv_frame",
        lambda cmd, timeout: sent_payloads.append(cmd) or {"status": "success", "result": {}},
    )

    calls = 0

    def fake_get_auth_token():
        nonlocal calls
        calls += 1
        return "from-getter"

    monkeypatch.setattr(client_mod, "get_auth_token", fake_get_auth_token)

    # Omitting auth_token falls back to get_auth_token().
    client.send_command("ping")
    assert calls == 1
    assert sent_payloads[-1]["token"] == "from-getter"

    # Explicit auth_token bypasses get_auth_token().
    explicit_value = "pre-resolved"
    client.send_command("ping", auth_token=explicit_value)
    assert calls == 1
    assert sent_payloads[-1]["token"] == explicit_value

    # Explicit auth_token=None also bypasses get_auth_token() and omits token.
    client.send_command("ping", auth_token=None)
    assert calls == 1
    assert "token" not in sent_payloads[-1]


# ---------------------------------------------------------------------------
# Zero-copy framing reads, scatter-gather sendmsg, and cached socket timeouts
# ---------------------------------------------------------------------------


def test_recv_exact_returns_bytearray_and_passes_uncapped_remaining_length():
    """_recv_exact returns the pre-allocated bytearray directly without capping at 64 KiB."""
    from qgis_mcp.protocol import RECV_CHUNK_SIZE

    total = RECV_CHUNK_SIZE * 2 + 123
    payload = bytes(range(256)) * (total // 256) + b"x" * (total % 256)
    first_chunk = RECV_CHUNK_SIZE + 1000  # larger than 64 KiB cap
    chunks = [payload[:first_chunk], payload[first_chunk:]]
    requested_sizes: list[int] = []

    client = QgisMCPClient()
    sock = MagicMock()
    client.socket = sock

    def fake_recv_into(view, n):
        requested_sizes.append(n)
        chunk = chunks.pop(0)
        view[: len(chunk)] = chunk
        return len(chunk)

    sock.recv_into.side_effect = fake_recv_into

    result = client._recv_exact(total)

    assert type(result) is bytearray
    assert result == payload
    assert requested_sizes == [total, total - first_chunk]
    assert requested_sizes[0] > RECV_CHUNK_SIZE


class _PartialSendmsgSocket(socket.socket):
    """Real socket.socket subclass simulating partial sendmsg writes cross-platform."""

    def __init__(self, write_plan):
        super().__init__(socket.AF_INET, socket.SOCK_STREAM)
        self._write_plan = list(write_plan)
        self.sent = bytearray()
        self.sendmsg_calls: list[tuple[bytes, ...]] = []
        self.sendall_calls: list[bytes] = []
        self.timeouts: list[float | None] = []

    def settimeout(self, value):
        self.timeouts.append(value)

    def sendmsg(self, buffers, *args, **kwargs):
        buf_bytes = tuple(bytes(b) for b in buffers)
        self.sendmsg_calls.append(buf_bytes)
        joined = b"".join(buf_bytes)
        step = self._write_plan.pop(0) if self._write_plan else len(joined)
        if isinstance(step, BaseException):
            raise step
        if step <= 0:
            return step
        n = min(step, len(joined))
        self.sent.extend(joined[:n])
        return n

    def sendall(self, data, *args, **kwargs):
        self.sendall_calls.append(bytes(data))
        self.sent.extend(data)


@pytest.mark.parametrize(
    "write_plan",
    [
        [],  # single full scatter-gather write
        [1, 2, 1, 5, 1000],  # splits inside 4-byte header, exact header boundary, and payload
        [2, 10, 1000],  # splits inside 4-byte header and crosses header-payload boundary
        [4, 7, 1000],  # exact 4-byte header then partial payload
        [1, 1, 1, 1, 1, 1000],  # single-byte trickles across header and into payload
    ],
)
def test_send_frame_scatter_gather_handles_partial_sendmsg_writes(write_plan):
    """_send_frame advances memoryview slices across header and data on partial sendmsg writes."""
    client = QgisMCPClient()
    sock = _PartialSendmsgSocket(write_plan)
    try:
        client.socket = sock
        command = {"type": "add_features", "params": {"layer_id": "roads", "count": 42}}
        expected_body = client._encode_command(command)
        expected_frame = HEADER_STRUCT.pack(len(expected_body)) + expected_body

        client._send_frame(command, timeout=30)

        assert bytes(sock.sent) == expected_frame
        assert sock.sendall_calls == []
        assert len(sock.sendmsg_calls) >= 1
        # First call must pass header and payload as two separate buffers.
        assert len(sock.sendmsg_calls[0]) == 2
        assert sock.sendmsg_calls[0][0] == HEADER_STRUCT.pack(len(expected_body))
        assert sock.sendmsg_calls[0][1] == expected_body
    finally:
        sock.close()


def test_send_frame_raises_pre_send_error_when_sendmsg_returns_zero():
    """A zero-byte sendmsg write raises a pre-send ConnectionError and disconnects."""
    client = QgisMCPClient()
    sock = _PartialSendmsgSocket([2, 0])
    try:
        client.socket = sock
        with pytest.raises(ConnectionError, match="Connection closed during send") as exc_info:
            client.send_command("add_features", {"layer_id": "l1", "features": []})

        assert not isinstance(exc_info.value, PostSendConnectionError)
        assert client.socket is None
    finally:
        sock.close()


def test_send_frame_raises_pre_send_error_when_sendmsg_raises_broken_pipe():
    """A BrokenPipeError from sendmsg propagates as a pre-send error and disconnects."""
    client = QgisMCPClient()
    sock = _PartialSendmsgSocket([BrokenPipeError("[Errno 32] Broken pipe")])
    try:
        client.socket = sock
        with pytest.raises(BrokenPipeError) as exc_info:
            client.send_command("add_features", {"layer_id": "l1", "features": []})

        assert not isinstance(exc_info.value, PostSendConnectionError)
        assert client.socket is None
    finally:
        sock.close()


def test_send_frame_falls_back_to_sendall_without_sendmsg():
    """Sockets lacking sendmsg (e.g. Windows) and non-socket mocks fall back to sendall."""

    class _NoSendmsgSocket(socket.socket):
        def __init__(self):
            super().__init__(socket.AF_INET, socket.SOCK_STREAM)
            self.sendall_calls: list[bytes] = []

        def __getattribute__(self, name):
            if name == "sendmsg":
                raise AttributeError(name)
            return super().__getattribute__(name)

        def settimeout(self, value):
            pass

        def sendall(self, data, *args, **kwargs):
            self.sendall_calls.append(bytes(data))

    client = QgisMCPClient()
    sock = _NoSendmsgSocket()
    try:
        client.socket = sock
        command = {"type": "ping", "params": {}}
        expected_body = client._encode_command(command)
        expected_frame = HEADER_STRUCT.pack(len(expected_body)) + expected_body

        client._send_frame(command, timeout=30)

        assert sock.sendall_calls == [expected_frame]
    finally:
        sock.close()

    # Non-socket MagicMock also falls back to sendall even though hasattr(mock, "sendmsg") is True.
    mock_client = QgisMCPClient()
    mock_sock = MagicMock()
    mock_client.socket = mock_sock
    mock_client._send_frame(command, timeout=30)
    mock_sock.sendall.assert_called_once_with(expected_frame)
    mock_sock.sendmsg.assert_not_called()


def test_consecutive_rpcs_cache_socket_timeout_and_update_on_change():
    """_recv_frame keeps timeout armed so repeated RPCs with the same timeout call settimeout once."""
    client = QgisMCPClient()
    sock = MagicMock()
    client.socket = sock

    resp_bytes = json.dumps({"status": "success", "result": {"pong": True}}).encode("utf-8")
    resp_header = HEADER_STRUCT.pack(len(resp_bytes))

    def make_frames(count):
        out = []
        for _ in range(count):
            out.append(resp_header)
            out.append(resp_bytes)
        return out

    chunks = make_frames(5)

    def fake_recv_into(view, n):
        chunk = chunks.pop(0)
        view[: len(chunk)] = chunk
        return len(chunk)

    sock.recv_into.side_effect = fake_recv_into

    for _ in range(3):
        res = client.send_command("ping", timeout=30)
        assert res == {"status": "success", "result": {"pong": True}}

    # Only the first RPC should have called settimeout(30); _recv_frame must not reset to None.
    assert [call.args for call in sock.settimeout.call_args_list] == [(30,)]
    assert client._current_timeout == 30

    # Changing timeout triggers a new settimeout call, then stays cached.
    client.send_command("ping", timeout=60)
    client.send_command("ping", timeout=60)
    assert [call.args for call in sock.settimeout.call_args_list] == [(30,), (60,)]
    assert client._current_timeout == 60
