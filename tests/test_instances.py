"""Multi-instance configuration (QGIS_MCP_INSTANCES): parsing, resolution, pool and routing.

Everything keyed by instance name: parse_instances/get_instances/resolve_instance,
the per-instance connection pool and locks, _probe_instance, and the end-to-end
check that two instances really talk over two sockets.
"""

import asyncio
import contextlib
import inspect
import json
import os
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

import qgis_mcp.server as srv
from conftest import TOOL_COUNT, make_ctx
from qgis_mcp.helpers import HEADER_STRUCT, ToolError
from qgis_mcp.protocol import CommandTimeout
from qgis_mcp.server import QgisMCPClient, _send_sync


def test_parse_instances_name_port():
    """`name=port` entries take the default host."""
    assert srv.parse_instances("default=9876,b=9877") == {
        "default": ("localhost", 9876),
        "b": ("localhost", 9877),
    }


def test_parse_instances_host_port():
    """`name=host:port` entries carry their own host."""
    assert srv.parse_instances("lab=192.168.1.5:9876, local = 9877 , v6=[::1]:9878") == {
        "lab": ("192.168.1.5", 9876),
        "local": ("localhost", 9877),
        "v6": ("::1", 9878),
    }


def test_parse_instances_uses_supplied_default_host():
    """A hostless entry inherits the QGIS_MCP_HOST-derived default."""
    assert srv.parse_instances("a=9876", default_host="10.0.0.2") == {"a": ("10.0.0.2", 9876)}


def test_parse_instances_preserves_order():
    assert list(srv.parse_instances("z=9876,a=9877,m=9878")) == ["z", "a", "m"]


@pytest.mark.parametrize(
    ("spec", "match"),
    [
        ("9876", "must be 'name=port'"),
        ("a=", "must be 'name=port'"),
        ("bad name=9876", r"\[A-Za-z0-9_-\]\+"),
        ("a.b=9876", r"\[A-Za-z0-9_-\]\+"),
        ("a=9876,a=9877", "duplicate instance name"),
        ("a=notaport", "must be an integer 1-65535"),
        ("a=0", "must be an integer 1-65535"),
        ("a=70000", "must be an integer 1-65535"),
        (",  ,", "lists no instances"),
    ],
)
def test_parse_instances_rejects_invalid(spec, match):
    with pytest.raises(ValueError, match=match):
        srv.parse_instances(spec)


def test_get_instances_unset_env_is_backward_compatible():
    """No QGIS_MCP_INSTANCES → exactly one 'default' instance on the new defaults."""
    with patch.dict(os.environ, {}, clear=True):
        assert srv.get_instances() == {"default": ("localhost", 9878)}


def test_get_instances_unset_env_honours_host_port():
    with patch.dict(os.environ, {"QGIS_MCP_HOST": "10.0.0.9", "QGIS_MCP_PORT": "9999"}, clear=True):
        assert srv.get_instances() == {"default": ("10.0.0.9", 9999)}


def test_get_instances_rejects_bad_port_env():
    with (
        patch.dict(os.environ, {"QGIS_MCP_PORT": "abc"}, clear=True),
        pytest.raises(ValueError, match="QGIS_MCP_PORT must be an integer 1-65535"),
    ):
        srv.get_instances()


def test_get_instances_reads_instances_env():
    with patch.dict(os.environ, {"QGIS_MCP_INSTANCES": "a=9876,b=lab:9877"}, clear=True):
        assert srv.get_instances() == {"a": ("localhost", 9876), "b": ("lab", 9877)}


def test_resolve_instance_defaults_to_default():
    with patch.dict(os.environ, {}, clear=True):
        assert srv.resolve_instance(None) == "default"
        assert srv.resolve_instance("default") == "default"
        with pytest.raises(ValueError, match="Unknown QGIS instance: ''"):
            srv.resolve_instance("")


def test_unknown_instance_error_lists_configured_names():
    with (
        patch.dict(os.environ, {"QGIS_MCP_INSTANCES": "a=9876,b=9877"}, clear=True),
        pytest.raises(
            ValueError, match=r"Unknown QGIS instance: 'nope'.*Configured instances: a, b"
        ),
    ):
        srv.resolve_instance("nope")


def test_instance_less_call_falls_back_to_first_entry():
    """Without a 'default' entry, an instance-less call uses the FIRST configured one.

    Requiring an entry literally named 'default' would break the natural config
    'a=9876,b=9877' for every instance-less call, which is how tools are
    overwhelmingly invoked.
    """
    with patch.dict(os.environ, {"QGIS_MCP_INSTANCES": "a=9876,b=9877"}, clear=True):
        assert srv.resolve_instance(None) == "a"
    # Written in the other order, the other entry wins - insertion order, not sorted.
    with patch.dict(os.environ, {"QGIS_MCP_INSTANCES": "zeta=9877,alpha=9876"}, clear=True):
        assert srv.resolve_instance(None) == "zeta"


def test_explicit_default_entry_wins_over_first():
    """'default' is preferred wherever it appears in the spec, not just first."""
    with patch.dict(os.environ, {"QGIS_MCP_INSTANCES": "a=9876,default=9877"}, clear=True):
        assert srv.resolve_instance(None) == "default"


def test_pool_keys_connections_by_instance(clean_pool):
    """Two instance names produce two distinct, separately cached clients."""

    def make_client(host, port):
        m = MagicMock(spec=QgisMCPClient)
        m.connect.return_value = True
        m.socket = MagicMock()
        return m

    with (
        patch.dict(os.environ, {"QGIS_MCP_INSTANCES": "a=9876,b=9877"}, clear=True),
        patch("qgis_mcp.server.QgisMCPClient", side_effect=make_client) as mock_cls,
    ):
        client_a = srv.get_qgis_connection("a")
        client_b = srv.get_qgis_connection("b")

        assert client_a is not client_b
        assert srv._qgis_connections == {"a": client_a, "b": client_b}
        assert mock_cls.call_args_list == [
            call(host="localhost", port=9876),
            call(host="localhost", port=9877),
        ]
        # Within the TTL the pooled client is reused, not recreated.
        assert srv.get_qgis_connection("a") is client_a
        assert mock_cls.call_count == 2


def test_get_qgis_connection_rejects_unknown_instance():
    with (
        patch.dict(os.environ, {"QGIS_MCP_INSTANCES": "a=9876"}, clear=True),
        pytest.raises(ValueError, match="Unknown QGIS instance: 'ghost'"),
    ):
        srv.get_qgis_connection("ghost")


def test_invalidate_connection_only_drops_its_own_instance(clean_pool):
    client_a = MagicMock(spec=QgisMCPClient)
    client_b = MagicMock(spec=QgisMCPClient)
    srv._qgis_connections.update({"a": client_a, "b": client_b})

    srv._invalidate_connection("a")

    assert srv._qgis_connections == {"b": client_b}
    client_a.disconnect.assert_called_once()
    client_b.disconnect.assert_not_called()


def test_locks_are_per_instance(connected):
    """A call in flight on one instance must not serialize calls to another.

    Holds instance 'a's lock (as a live send would) and checks that a send to
    'b' completes while a second send to 'a' blocks until the lock is released.
    """
    client = MagicMock(spec=QgisMCPClient)
    client.socket = MagicMock()
    client.send_command.return_value = {"status": "success", "result": {"pong": True}}

    assert srv._get_instance_lock("a") is not srv._get_instance_lock("b")
    assert srv._get_instance_lock("a") is srv._get_instance_lock("a")

    with (
        patch.dict(os.environ, {"QGIS_MCP_INSTANCES": "a=9876,b=9877"}, clear=True),
        patch("qgis_mcp.server.get_qgis_connection", return_value=client),
    ):
        connected("a", "b")
        done_b = threading.Event()

        def send_to_b():
            _send_sync("ping", instance="b")
            done_b.set()

        # Both threads are daemons and time-limited: with a single global lock
        # they would never finish, and the test must fail rather than hang.
        other = threading.Thread(target=send_to_b, daemon=True)
        blocked = threading.Thread(target=_send_sync, args=("ping", None, 30, "a"), daemon=True)
        try:
            with srv._get_instance_lock("a"):
                # 'b' is unaffected by 'a' being busy...
                other.start()
                assert done_b.wait(timeout=5), "call to 'b' serialized behind in-flight call to 'a'"
                # ...while a second call to 'a' really does wait
                blocked.start()
                blocked.join(timeout=0.3)
                assert blocked.is_alive(), "second call to 'a' was not serialized"
            blocked.join(timeout=5)
            assert not blocked.is_alive(), "call to 'a' did not proceed after the lock was released"
        finally:
            for thread in (other, blocked):
                if thread.ident is not None:  # started; a failed assert may skip one
                    thread.join(timeout=5)


def test_send_sync_resolves_instance_and_uses_its_connection(connected):
    client = MagicMock(spec=QgisMCPClient)
    client.socket = MagicMock()
    client.send_command.return_value = {"status": "success", "result": {"ok": True}}

    with (
        patch.dict(os.environ, {"QGIS_MCP_INSTANCES": "a=9876,b=9877"}, clear=True),
        patch("qgis_mcp.server.get_qgis_connection", return_value=client) as mock_get,
    ):
        connected("a", "b")
        assert _send_sync("ping", instance="b") == {"ok": True}
    mock_get.assert_called_once_with("b")


def test_send_sync_rejects_unknown_instance(mock_connection):
    with (
        patch.dict(os.environ, {"QGIS_MCP_INSTANCES": "a=9876"}, clear=True),
        pytest.raises(ValueError, match="Unknown QGIS instance: 'b'"),
    ):
        _send_sync("ping", instance="b")
    mock_connection.send_command.assert_not_called()


def test_send_sync_defaults_to_default_instance(mock_connection, connected):
    """No instance argument keeps the pre-multi-instance behaviour."""
    with (
        patch.dict(os.environ, {}, clear=True),
        patch("qgis_mcp.server.get_qgis_connection", return_value=mock_connection) as mock_get,
    ):
        connected("default")
        mock_connection.returns({"pong": True})
        assert _send_sync("ping") == {"pong": True}
    mock_get.assert_called_once_with("default")


@pytest.mark.asyncio
async def test_every_tool_forwards_instance():
    """Every @mcp.tool function must pass its `instance` argument to _send_sync.

    Calls each registered tool with instance='probe' and a stubbed _send_sync,
    then asserts the stub only ever saw 'probe'. A tool that drops the argument
    (or forgets to declare it) silently talks to the wrong QGIS window, which no
    per-tool assertion would catch.
    """
    seen: list = []

    def fake_send_sync(command_type, params=None, timeout=30, instance=None, retries=None):
        # Mirror _send_sync's real signature: _send passes every argument
        # positionally, so a stub that is one parameter short raises TypeError and
        # the suppress() below would hide it as "never reached _send_sync".
        seen.append((command_type, instance))
        return {}

    def dummy(annotation):
        text = str(annotation)
        for needle, value in (
            ("list", []),
            ("dict", {}),
            ("bool", False),
            ("float", 1.0),
            ("int", 1),
        ):
            if needle in text:
                return value
        return "x"

    tools = await srv.mcp.list_tools()
    tool_fns = [getattr(srv, t.name) for t in tools if hasattr(srv, t.name)]
    assert len(tool_fns) == len(tools), "some tools are not module-level functions"

    checked, skipped = 0, []
    with (
        patch.dict(os.environ, {"QGIS_MCP_INSTANCES": "default=9878,probe=9879"}, clear=True),
        patch("qgis_mcp.server._send_sync", fake_send_sync),
    ):
        for fn in tool_fns:
            sig = inspect.signature(fn)
            if "instance" not in sig.parameters:
                skipped.append(fn.__name__)
                continue
            kwargs = {
                name: dummy(p.annotation)
                for name, p in sig.parameters.items()
                if name not in ("ctx", "instance") and p.default is inspect.Parameter.empty
            }
            seen.clear()
            with contextlib.suppress(KeyError, TypeError, ToolError):
                # Some tools post-process the (empty) stub result and raise a
                # KeyError on a missing field, a TypeError on None where a
                # number was expected, or ToolError (e.g. missing image data);
                # the forwarding is already recorded by then. Anything else is
                # a real defect and must not be swallowed.
                await fn(make_ctx(), instance="probe", **kwargs)
            assert seen, f"{fn.__name__} never reached _send_sync"
            assert all(i == "probe" for _, i in seen), f"{fn.__name__} dropped instance: {seen}"
            checked += 1

    assert checked == TOOL_COUNT - len(skipped), f"only {checked} of {TOOL_COUNT} tools exercised"
    assert skipped == ["list_qgis_instances"], f"tools missing an instance parameter: {skipped}"


@pytest.mark.asyncio
async def test_list_qgis_instances_reports_configuration_and_reachability():
    identity = {"qgis_version": "3.40.15-Bratislava", "profile": "default", "pid": 4242}
    with (
        patch.dict(os.environ, {"QGIS_MCP_INSTANCES": "a=9876,b=lab:9877"}, clear=True),
        patch("qgis_mcp.server._probe_instance", side_effect=[True, False]),
        # The reachable instance answers with an identity, which must be merged
        # into its entry; the unreachable one is never asked. Stubbed at this
        # level so the report is tested without socket I/O.
        patch("qgis_mcp.server._instance_identity", AsyncMock(return_value=identity)),
    ):
        result = await srv.list_qgis_instances(make_ctx())

    assert result == {
        "instances": [
            {"name": "a", "host": "localhost", "port": 9876, "reachable": True, **identity},
            {"name": "b", "host": "lab", "port": 9877, "reachable": False},
        ],
        # No entry is named 'default', so instance-less calls land on 'a' -
        # reporting the constant "default" here would misdirect every caller
        # that reads this field to find out where its calls go.
        "implicit_instance": "a",
        "count": 2,
    }


@pytest.mark.asyncio
async def test_list_instances_reports_default_when_one_is_named_default():
    """With an explicit 'default' entry, that is what instance-less calls use."""
    with (
        patch.dict(os.environ, {"QGIS_MCP_INSTANCES": "a=9876,default=9877"}, clear=True),
        patch("qgis_mcp.server._probe_instance", side_effect=[True, True]),
        patch("qgis_mcp.server._instance_identity", AsyncMock(return_value={})),
    ):
        result = await srv.list_qgis_instances(make_ctx())

    assert result["implicit_instance"] == "default"


def test_probe_instance_reports_unreachable_port():
    """An unused port probes False (and does not take the retry-loop path)."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        free_port = sock.getsockname()[1]
    assert srv._probe_instance("gone", "127.0.0.1", free_port, timeout=0.5) is False


def test_probe_instance_reports_reachable_listener():
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    try:
        port = listener.getsockname()[1]
        assert srv._probe_instance("live", "127.0.0.1", port, timeout=0.5) is True
    finally:
        listener.close()


def _stub_plugin_server(label, stop):
    """Minimal length-prefixed echo server standing in for the QGIS plugin.

    Returns (port, received) - `received` collects the decoded commands so a
    test can prove which socket a call actually reached.
    """
    received: list = []
    listener = socket.socket()
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(5)
    listener.settimeout(0.2)
    port = listener.getsockname()[1]

    def serve():
        conns: list = []
        try:
            while not stop.is_set():
                try:
                    conn, _ = listener.accept()
                except TimeoutError:
                    continue
                conns.append(conn)
                threading.Thread(target=handle, args=(conn,), daemon=True).start()
        finally:
            listener.close()
            for conn in conns:
                with contextlib.suppress(OSError):
                    conn.close()

    def handle(conn):
        conn.settimeout(0.2)
        while not stop.is_set():
            try:
                header = conn.recv(4)
            except TimeoutError:
                continue
            except OSError:
                return
            if len(header) < 4:
                return
            size = HEADER_STRUCT.unpack(header)[0]
            payload = b""
            while len(payload) < size:
                chunk = conn.recv(size - len(payload))
                if not chunk:
                    return
                payload += chunk
            command = json.loads(payload.decode("utf-8"))
            received.append(command)
            body = json.dumps(
                {"status": "success", "result": {"served_by": label, "type": command["type"]}}
            ).encode("utf-8")
            conn.sendall(HEADER_STRUCT.pack(len(body)) + body)

    threading.Thread(target=serve, daemon=True).start()
    return port, received


def test_two_instances_route_over_their_own_sockets(clean_pool, cold_start):
    """End-to-end over real sockets: each instance reaches only its own server.

    Mocked-client tests cannot show that the pool actually opens two distinct
    TCP connections and sends each command to the right one.
    """
    stop = threading.Event()
    port_a, received_a = _stub_plugin_server("alpha", stop)
    port_b, received_b = _stub_plugin_server("beta", stop)

    try:
        with patch.dict(
            os.environ,
            {"QGIS_MCP_INSTANCES": f"default=127.0.0.1:{port_a},b=127.0.0.1:{port_b}"},
            clear=True,
        ):
            assert _send_sync("ping") == {"served_by": "alpha", "type": "ping"}
            assert _send_sync("get_layers", instance="b") == {
                "served_by": "beta",
                "type": "get_layers",
            }
            # Both connections stay pooled and independent.
            assert set(srv._qgis_connections) == {"default", "b"}
            assert srv._qgis_connections["default"] is not srv._qgis_connections["b"]
            assert srv._qgis_connections["default"].port == port_a
            assert srv._qgis_connections["b"].port == port_b
            # A second call reuses the same socket rather than reconnecting.
            assert _send_sync("ping", instance="b") == {"served_by": "beta", "type": "ping"}

        assert [c["type"] for c in received_a] == ["ping"]
        assert [c["type"] for c in received_b] == ["get_layers", "ping"]
    finally:
        stop.set()


def test_probe_instance_reports_a_closed_peer_as_unreachable():
    """getpeername() on the pooled socket answers long after the peer is gone."""
    ours, theirs = socket.socketpair()
    with socket.socket() as closed:
        closed.bind(("localhost", 0))
        port = closed.getsockname()[1]

    conn = MagicMock()
    conn.socket = ours
    srv._qgis_connections["closed-peer"] = conn
    try:
        theirs.close()  # the QGIS side went away, the pooled socket has not noticed
        assert srv._probe_instance("closed-peer", "localhost", port) is False
    finally:
        srv._qgis_connections.pop("closed-peer", None)
        ours.close()


@pytest.mark.asyncio
async def test_list_instances_flags_a_listener_that_is_not_qgis():
    """A port that accepts but never answers as QGIS is reachable, with a note saying so.

    Issue #54: Blender's MCP add-on also defaults to 9876, and a bare
    `reachable: True` sent the user looking for a QGIS problem.
    """
    with (
        patch.dict(os.environ, {"QGIS_MCP_INSTANCES": "a=9876"}, clear=True),
        patch("qgis_mcp.server._probe_instance", side_effect=[True]),
        patch("qgis_mcp.server._instance_identity", AsyncMock(return_value={})),
    ):
        result = await srv.list_qgis_instances(make_ctx())

    entry = result["instances"][0]
    assert entry["reachable"] is True
    assert "another program holds this port" in entry["note"]


def test_client_names_a_foreign_listener_on_framing_errors():
    """A peer that answers with something other than a QGIS frame gets a usable error."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    # Keep the connection open until the client has read: closing with unread
    # bytes queued sends an RST on Windows, which can discard the garbage frame
    # and surface as WSAECONNABORTED instead of the framing error.
    done = threading.Event()

    def answer_garbage():
        conn, _ = listener.accept()
        with conn:
            conn.recv(65536)
            conn.sendall(HEADER_STRUCT.pack(9) + b"not json!")
            done.wait(timeout=5)

    thread = threading.Thread(target=answer_garbage, daemon=True)
    thread.start()
    client = QgisMCPClient("127.0.0.1", port)
    try:
        from qgis_mcp.protocol import FramingError

        assert client.connect()
        with pytest.raises(FramingError, match=rf"127\.0\.0\.1:{port}") as exc_info:
            client.send_command("ping", timeout=5)
        assert not isinstance(exc_info.value, ConnectionError)
        assert "another program" not in str(exc_info.value)
        assert client.socket is None
    finally:
        done.set()
        thread.join(timeout=5)
        listener.close()


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, None), ("", None), ("  ", None), ("9877", 9877), (" 9877 ", 9877)],
)
def test_plugin_env_port(plugin_handlers, monkeypatch, value, expected):
    """QGIS_MCP_PORT reaches the plugin too, so one value configures both halves (#54)."""
    from qgis_listener.constants import env_port

    if value is None:
        monkeypatch.delenv("QGIS_MCP_PORT", raising=False)
    else:
        monkeypatch.setenv("QGIS_MCP_PORT", value)
    assert env_port() == expected


@pytest.mark.parametrize("value", ["abc", "80", "70000", "0"])
def test_plugin_env_port_rejects_what_the_spin_box_cannot_hold(plugin_handlers, monkeypatch, value):
    from qgis_listener.constants import env_port

    monkeypatch.setenv("QGIS_MCP_PORT", value)
    with pytest.raises(ValueError, match="QGIS_MCP_PORT"):
        env_port()


@pytest.mark.asyncio
async def test_busy_instance_does_not_starve_idle_instance_ping_or_probe(connected):
    """Saturating one slow instance with >max_workers calls must not stall an idle instance."""
    max_workers = min(32, (os.cpu_count() or 1) + 4)
    num_busy = max_workers + 4
    busy_started = threading.Event()
    release_busy = threading.Event()
    in_flight = 0
    max_in_flight = 0
    counter_lock = threading.Lock()

    def slow_send(command_type, params=None, timeout=30):
        nonlocal in_flight, max_in_flight
        with counter_lock:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
        busy_started.set()
        try:
            release_busy.wait(timeout=5.0)
            return {"status": "success", "result": {"ok": True}}
        finally:
            with counter_lock:
                in_flight -= 1

    busy_client = MagicMock(spec=QgisMCPClient)
    busy_client.socket = MagicMock()
    busy_client.send_command.side_effect = slow_send

    idle_client = MagicMock(spec=QgisMCPClient)
    idle_client.socket = MagicMock()
    idle_client.send_command.return_value = {"status": "success", "result": {"pong": True}}
    clients = {"busy": busy_client, "idle": idle_client}

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(5)
    idle_port = listener.getsockname()[1]

    try:
        with (
            patch.dict(
                os.environ,
                {"QGIS_MCP_INSTANCES": f"busy=127.0.0.1:9876,idle=127.0.0.1:{idle_port}"},
                clear=True,
            ),
            patch("qgis_mcp.server.get_qgis_connection", side_effect=lambda name: clients[name]),
        ):
            connected("busy", "idle")
            busy_tasks = [
                asyncio.create_task(srv._send("render_map", instance="busy"))
                for _ in range(num_busy)
            ]
            # Wait for the first call to occupy a worker thread and the rest to queue on the lock.
            assert await asyncio.to_thread(busy_started.wait, 5.0)
            await asyncio.sleep(0.02)

            t0 = time.perf_counter()
            ping_res = await srv._send("ping", instance="idle")
            ping_elapsed = time.perf_counter() - t0
            assert ping_res == {"pong": True}
            assert ping_elapsed < 0.1, f"idle ping stalled for {ping_elapsed * 1000:.1f} ms"

            t0 = time.perf_counter()
            probe_ok = await asyncio.to_thread(srv._probe_instance, "idle", "127.0.0.1", idle_port)
            probe_elapsed = time.perf_counter() - t0
            assert probe_ok is True
            assert probe_elapsed < 0.1, f"idle probe stalled for {probe_elapsed * 1000:.1f} ms"

            release_busy.set()
            results = await asyncio.gather(*busy_tasks)
            assert len(results) == num_busy
            assert max_in_flight == 1
    finally:
        release_busy.set()
        listener.close()


@pytest.mark.asyncio
async def test_retrying_instance_uses_async_sleep_and_does_not_starve_idle(connected):
    """Retrying calls release their worker thread during backoff and never starve idle instances."""
    max_workers = min(32, (os.cpu_count() or 1) + 4)
    num_retrying = max_workers + 4
    first_failure = threading.Event()

    def failing_send(command_type, params=None, timeout=30):
        first_failure.set()
        raise ConnectionResetError("Connection reset")

    retrying_client = MagicMock(spec=QgisMCPClient)
    retrying_client.socket = MagicMock()
    retrying_client.send_command.side_effect = failing_send

    idle_client = MagicMock(spec=QgisMCPClient)
    idle_client.socket = MagicMock()
    idle_client.send_command.return_value = {"status": "success", "result": {"pong": True}}
    clients = {"retrying": retrying_client, "idle": idle_client}

    with (
        patch.dict(
            os.environ,
            {"QGIS_MCP_INSTANCES": "retrying=127.0.0.1:9876,idle=127.0.0.1:9877"},
            clear=True,
        ),
        patch("qgis_mcp.server.get_qgis_connection", side_effect=lambda name: clients[name]),
        patch("qgis_mcp.server._invalidate_connection"),
        patch("qgis_mcp.server.time.sleep", wraps=time.sleep) as mock_time_sleep,
    ):
        connected("retrying", "idle")
        retrying_tasks = [
            asyncio.create_task(srv._send("ping", instance="retrying")) for _ in range(num_retrying)
        ]
        try:
            assert await asyncio.to_thread(first_failure.wait, 5.0)
            await asyncio.sleep(0.02)

            t0 = time.perf_counter()
            ping_res = await srv._send("ping", instance="idle")
            ping_elapsed = time.perf_counter() - t0
            assert ping_res == {"pong": True}
            assert ping_elapsed < 0.1, f"idle ping stalled for {ping_elapsed * 1000:.1f} ms"
            assert mock_time_sleep.call_count == 0
        finally:
            for task in retrying_tasks:
                task.cancel()
            await asyncio.gather(*retrying_tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_implicit_and_explicit_calls_share_async_lock(connected):
    """instance=None and the resolved implicit instance name must serialize on one asyncio.Lock."""
    in_flight = 0
    max_in_flight = 0
    counter_lock = threading.Lock()

    def slow_send(command_type, params=None, timeout=30):
        nonlocal in_flight, max_in_flight
        with counter_lock:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
        try:
            time.sleep(0.03)
            return {"status": "success", "result": {"ok": True}}
        finally:
            with counter_lock:
                in_flight -= 1

    client = MagicMock(spec=QgisMCPClient)
    client.socket = MagicMock()
    client.send_command.side_effect = slow_send

    with (
        patch.dict(os.environ, {"QGIS_MCP_INSTANCES": "alpha=9876,beta=9877"}, clear=True),
        patch("qgis_mcp.server.get_qgis_connection", return_value=client),
    ):
        connected("alpha", "beta")
        assert srv._resolve_async_lock_key(None) == "alpha"
        assert srv._get_async_instance_lock("alpha") is srv._get_async_instance_lock(
            srv._resolve_async_lock_key(None)
        )
        res_implicit, res_explicit = await asyncio.gather(
            srv._send("ping", instance=None),
            srv._send("ping", instance="alpha"),
        )
        assert res_implicit == {"ok": True}
        assert res_explicit == {"ok": True}
        assert max_in_flight == 1


@pytest.mark.asyncio
async def test_cancelling_queued_caller_leaves_inflight_and_lock_healthy(connected):
    """Cancelling a coroutine queued on asyncio.Lock must not corrupt the in-flight call or lock."""
    started = threading.Event()
    release = threading.Event()
    calls: list[str] = []

    def gated_send(command_type, params=None, timeout=30):
        calls.append(command_type)
        if command_type == "first":
            started.set()
            release.wait(timeout=5.0)
        return {"status": "success", "result": {"cmd": command_type}}

    client = MagicMock(spec=QgisMCPClient)
    client.socket = MagicMock()
    client.send_command.side_effect = gated_send

    with (
        patch.dict(os.environ, {"QGIS_MCP_INSTANCES": "a=9876"}, clear=True),
        patch("qgis_mcp.server.get_qgis_connection", return_value=client),
    ):
        connected("a")
        first = asyncio.create_task(srv._send("first", instance="a"))
        assert await asyncio.to_thread(started.wait, 5.0)

        queued = asyncio.create_task(srv._send("queued", instance="a"))
        await asyncio.sleep(0.01)
        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued

        release.set()
        assert await first == {"cmd": "first"}
        assert await srv._send("after", instance="a") == {"cmd": "after"}
        assert calls == ["first", "after"]


@pytest.mark.asyncio
async def test_async_send_preserves_retry_schedules_and_error_hints(cold_start):
    """_send() preserves cold-start, post-connect, refusal, timeout, and ToolError hint semantics."""
    client = MagicMock(spec=QgisMCPClient)
    client.socket = MagicMock()

    # 1. Cold start: 5 patient attempts with escalating asyncio.sleep delays
    client.send_command.side_effect = ConnectionRefusedError("Connection refused")
    with (
        patch.dict(os.environ, {"QGIS_MCP_INSTANCES": "a=9876"}, clear=True),
        patch("qgis_mcp.server.get_qgis_connection", return_value=client),
        patch("qgis_mcp.server._invalidate_connection"),
        patch("qgis_mcp.server.asyncio.sleep", new_callable=AsyncMock) as mock_async_sleep,
        patch("qgis_mcp.server.time.sleep") as mock_time_sleep,
        pytest.raises(ToolError, match=r"(?s)Connection refused.*HINT:"),
    ):
        await srv._send("ping", instance="a")

    assert client.send_command.call_count == 5
    assert [c.args[0] for c in mock_async_sleep.await_args_list] == [1.0, 2.0, 3.0, 5.0]
    mock_time_sleep.assert_not_called()

    # 2. Post-connect: 3 attempts with (0.5, 1.0) delays on ConnectionResetError
    srv._first_connected.add("a")
    client.send_command.reset_mock()
    client.send_command.side_effect = ConnectionResetError("Connection reset")
    with (
        patch.dict(os.environ, {"QGIS_MCP_INSTANCES": "a=9876"}, clear=True),
        patch("qgis_mcp.server.get_qgis_connection", return_value=client),
        patch("qgis_mcp.server._invalidate_connection"),
        patch("qgis_mcp.server.asyncio.sleep", new_callable=AsyncMock) as mock_async_sleep,
        pytest.raises(ToolError, match=r"(?s)Connection reset.*HINT:"),
    ):
        await srv._send("ping", instance="a")

    assert client.send_command.call_count == 3
    assert [c.args[0] for c in mock_async_sleep.await_args_list] == [0.5, 1.0]

    # 3. Post-connect refusal: fast failure on attempt 1
    client.send_command.reset_mock()
    client.send_command.side_effect = ConnectionRefusedError("Connection refused")
    with (
        patch.dict(os.environ, {"QGIS_MCP_INSTANCES": "a=9876"}, clear=True),
        patch("qgis_mcp.server.get_qgis_connection", return_value=client),
        patch("qgis_mcp.server._invalidate_connection"),
        patch("qgis_mcp.server.asyncio.sleep", new_callable=AsyncMock) as mock_async_sleep,
        pytest.raises(ToolError, match=r"(?s)Connection refused.*HINT:"),
    ):
        await srv._send("ping", instance="a")

    assert client.send_command.call_count == 1
    mock_async_sleep.assert_not_awaited()

    # 4. CommandTimeout: never retried, wrapped with timeout hint
    client.send_command.reset_mock()
    client.send_command.side_effect = CommandTimeout("Command timeout after 30s")
    with (
        patch.dict(os.environ, {"QGIS_MCP_INSTANCES": "a=9876"}, clear=True),
        patch("qgis_mcp.server.get_qgis_connection", return_value=client),
        patch("qgis_mcp.server._invalidate_connection"),
        patch("qgis_mcp.server.asyncio.sleep", new_callable=AsyncMock) as mock_async_sleep,
        pytest.raises(ToolError, match=r"(?s)Command timeout.*HINT:.*operation took too long"),
    ):
        await srv._send("render_map", instance="a")

    assert client.send_command.call_count == 1
    mock_async_sleep.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("env", "expected_match"),
    [
        ({"QGIS_MCP_INSTANCES": "bad_entry_without_port"}, "must be 'name=port'"),
        ({"QGIS_MCP_PORT": "not-a-port"}, "QGIS_MCP_PORT must be an integer 1-65535"),
    ],
)
async def test_list_qgis_instances_wraps_invalid_config_as_tool_error(env, expected_match):
    """Invalid QGIS_MCP_INSTANCES or QGIS_MCP_PORT surfaces as ToolError, not raw ValueError."""
    with (
        patch.dict(os.environ, env, clear=True),
        pytest.raises(ToolError, match=expected_match),
    ):
        await srv.list_qgis_instances(make_ctx())


@pytest.mark.asyncio
async def test_cancelling_inflight_calls_does_not_starve_healthy_instance_or_default_executor(
    connected,
):
    """Repeated in-flight cancellations on a blocked instance must not exhaust the default pool."""
    loop = asyncio.get_running_loop()
    prev_default_executor = getattr(loop, "_default_executor", None)
    bounded_default = ThreadPoolExecutor(max_workers=2, thread_name_prefix="test-bounded-default")
    loop.set_default_executor(bounded_default)

    slow_started = threading.Event()
    release_slow = threading.Event()
    in_flight = 0
    max_in_flight = 0
    worker_threads: set[int] = set()
    counter_lock = threading.Lock()

    def slow_send(command_type, params=None, timeout=30):
        nonlocal in_flight, max_in_flight
        with counter_lock:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            worker_threads.add(threading.get_ident())
        slow_started.set()
        try:
            release_slow.wait(timeout=5.0)
            return {"status": "success", "result": {"cmd": command_type}}
        finally:
            with counter_lock:
                in_flight -= 1

    slow_client = MagicMock(spec=QgisMCPClient)
    slow_client.socket = MagicMock()
    slow_client.send_command.side_effect = slow_send

    healthy_client = MagicMock(spec=QgisMCPClient)
    healthy_client.socket = MagicMock()
    healthy_client.send_command.return_value = {
        "status": "success",
        "result": {"pong": True, "qgis_version": "3.40.0", "profile_folder": "/p/default"},
    }
    clients = {"slow": slow_client, "healthy": healthy_client}

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(5)
    healthy_port = listener.getsockname()[1]

    cache_uri = srv._cache_as_resource({"hello": "world"})
    cache_id = cache_uri.rsplit("/", 1)[-1]

    try:
        with (
            patch.dict(
                os.environ,
                {"QGIS_MCP_INSTANCES": f"slow=127.0.0.1:9876,healthy=127.0.0.1:{healthy_port}"},
                clear=True,
            ),
            patch("qgis_mcp.server.get_qgis_connection", side_effect=lambda name: clients[name]),
            patch(
                "qgis_mcp.server._probe_instance",
                side_effect=lambda name, host, port: name == "healthy",
            ),
        ):
            connected("slow", "healthy")

            # Start and cancel more in-flight calls than the bounded default executor has workers.
            for idx in range(4):
                task = asyncio.create_task(srv._send(f"render_{idx}", instance="slow"))
                if idx == 0:
                    assert await asyncio.to_thread(slow_started.wait, 5.0)
                else:
                    await asyncio.sleep(0.01)
                t0 = time.perf_counter()
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                cancel_elapsed = time.perf_counter() - t0
                assert cancel_elapsed < 0.1, (
                    f"cancelled caller blocked for {cancel_elapsed * 1000:.1f} ms"
                )

            # Healthy instance, list_qgis_instances, and cached_resource must stay responsive.
            t0 = time.perf_counter()
            ping_res = await asyncio.wait_for(srv._send("ping", instance="healthy"), timeout=0.5)
            assert ping_res["pong"] is True
            assert time.perf_counter() - t0 < 0.2

            t0 = time.perf_counter()
            listed = await asyncio.wait_for(srv.list_qgis_instances(make_ctx()), timeout=0.5)
            assert listed["count"] == 2
            assert time.perf_counter() - t0 < 0.2

            t0 = time.perf_counter()
            cached = await asyncio.wait_for(srv.cached_resource(cache_id), timeout=0.5)
            assert json.loads(cached) == {"hello": "world"}
            assert time.perf_counter() - t0 < 0.2

            # Release the blocked worker and confirm a follow-up call uses the same single worker.
            release_slow.set()
            followup = await asyncio.wait_for(srv._send("after", instance="slow"), timeout=1.0)
            assert followup == {"cmd": "after"}
            assert max_in_flight == 1
            assert len(worker_threads) == 1
    finally:
        release_slow.set()
        srv._resource_cache.pop(cache_id, None)
        listener.close()
        if prev_default_executor is not None:
            loop.set_default_executor(prev_default_executor)
            bounded_default.shutdown(wait=False)


@pytest.mark.asyncio
async def test_followup_after_inflight_cancellation_waits_for_prior_worker_asynchronously(
    connected,
):
    """A follow-up call after in-flight cancellation waits on the prior worker without overlapping."""
    started = threading.Event()
    release = threading.Event()
    in_flight = 0
    max_in_flight = 0
    calls: list[str] = []
    counter_lock = threading.Lock()

    def gated_send(command_type, params=None, timeout=30):
        nonlocal in_flight, max_in_flight
        with counter_lock:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            calls.append(command_type)
        try:
            if command_type == "first":
                started.set()
                release.wait(timeout=5.0)
                raise CommandTimeout("first timed out after caller cancelled")
            return {"status": "success", "result": {"cmd": command_type}}
        finally:
            with counter_lock:
                in_flight -= 1

    client = MagicMock(spec=QgisMCPClient)
    client.socket = MagicMock()
    client.send_command.side_effect = gated_send

    try:
        with (
            patch.dict(os.environ, {"QGIS_MCP_INSTANCES": "a=9876"}, clear=True),
            patch("qgis_mcp.server.get_qgis_connection", return_value=client),
            patch("qgis_mcp.server._invalidate_connection"),
        ):
            connected("a")
            first = asyncio.create_task(srv._send("first", instance="a"))
            assert await asyncio.to_thread(started.wait, 5.0)

            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first

            # Second caller waits asynchronously on the orphaned worker; cancelling it is prompt too.
            second = asyncio.create_task(srv._send("second", instance="a"))
            await asyncio.sleep(0.02)
            assert not second.done()
            assert calls == ["first"]

            second.cancel()
            with pytest.raises(asyncio.CancelledError):
                await second

            # Third caller waits for the first worker, ignores its orphaned error, then runs cleanly.
            third = asyncio.create_task(srv._send("third", instance="a"))
            await asyncio.sleep(0.02)
            assert not third.done()
            assert calls == ["first"]

            release.set()
            assert await asyncio.wait_for(third, timeout=1.0) == {"cmd": "third"}
            assert max_in_flight == 1
            assert calls == ["first", "third"]
    finally:
        release.set()


@pytest.mark.asyncio
async def test_unknown_instance_names_do_not_allocate_locks_or_executors():
    """Rejecting unknown instance names in _send must add zero lock or executor entries."""
    loop = asyncio.get_running_loop()
    locks_before = set(srv._async_instance_locks.get(loop, ()))
    inflight_before = set(srv._inflight_instance_workers.get(loop, ()))
    executors_before = set(srv._instance_executors)

    with patch.dict(os.environ, {"QGIS_MCP_INSTANCES": "a=9876,b=9877"}, clear=True):
        for name in ["", *(f"unknown_{i}" for i in range(25))]:
            with pytest.raises(
                ToolError,
                match=r"Unknown QGIS instance: .*Configured instances: a, b",
            ):
                await srv._send("ping", instance=name)

    assert set(srv._async_instance_locks.get(loop, ())) == locks_before
    assert set(srv._inflight_instance_workers.get(loop, ())) == inflight_before
    assert set(srv._instance_executors) == executors_before


@pytest.mark.asyncio
async def test_server_lifespan_shutdown_clears_executors_without_hanging_on_stalled_worker(
    connected,
):
    """server_lifespan teardown shuts down per-instance executors without waiting on stalled sockets."""
    started = threading.Event()
    release = threading.Event()

    def stalled_send(command_type, params=None, timeout=30):
        started.set()
        release.wait(timeout=5.0)
        return {"status": "success", "result": {"ok": True}}

    client = MagicMock(spec=QgisMCPClient)
    client.socket = MagicMock()
    client.send_command.side_effect = stalled_send

    try:
        with (
            patch.dict(os.environ, {"QGIS_MCP_INSTANCES": "stalled=9876"}, clear=True),
            patch("qgis_mcp.server.get_qgis_connection", return_value=client),
        ):
            connected("stalled")
            t_exit_start = 0.0
            async with srv.server_lifespan(srv.mcp):
                task = asyncio.create_task(srv._send("render_map", instance="stalled"))
                assert await asyncio.to_thread(started.wait, 5.0)
                assert "stalled" in srv._instance_executors

                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                t_exit_start = time.perf_counter()

            shutdown_elapsed = time.perf_counter() - t_exit_start
            assert shutdown_elapsed < 0.2, (
                f"lifespan shutdown stalled for {shutdown_elapsed * 1000:.1f} ms"
            )
            assert srv._instance_executors == {}
    finally:
        release.set()


@pytest.mark.asyncio
async def test_server_lifespan_force_closes_stalled_tcp_socket_and_disconnects_healthy_instance(
    clean_pool, monkeypatch
):
    """Stalled cached TCP socket is force-closed on shutdown without blocking healthy instances."""
    stop = threading.Event()
    request_received = threading.Event()
    healthy_port, healthy_received = _stub_plugin_server("healthy", stop)

    silent_listener = socket.socket()
    silent_listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    silent_listener.bind(("127.0.0.1", 0))
    silent_listener.listen(5)
    silent_listener.settimeout(0.2)
    stalled_port = silent_listener.getsockname()[1]

    def serve_silent():
        conns: list[socket.socket] = []
        try:
            while not stop.is_set():
                try:
                    conn, _ = silent_listener.accept()
                except TimeoutError:
                    continue
                conns.append(conn)
                conn.settimeout(1.0)
                with contextlib.suppress(OSError):
                    header = conn.recv(HEADER_STRUCT.size)
                    if len(header) == HEADER_STRUCT.size:
                        size = HEADER_STRUCT.unpack(header)[0]
                        remaining = size
                        while remaining > 0:
                            chunk = conn.recv(remaining)
                            if not chunk:
                                break
                            remaining -= len(chunk)
                        request_received.set()
                stop.wait(timeout=15.0)
        finally:
            silent_listener.close()
            for conn in conns:
                with contextlib.suppress(OSError):
                    conn.close()

    silent_thread = threading.Thread(target=serve_silent, daemon=True)
    silent_thread.start()
    monkeypatch.setattr(srv, "_SHUTDOWN_DISCONNECT_TIMEOUT", 0.15)

    try:
        with patch.dict(
            os.environ,
            {
                "QGIS_MCP_INSTANCES": (
                    f"stalled=127.0.0.1:{stalled_port},healthy=127.0.0.1:{healthy_port}"
                )
            },
            clear=True,
        ):
            t_exit_start = 0.0
            async with srv.server_lifespan(srv.mcp):
                # Start stalled call first so "stalled" sits ahead of "healthy" in _qgis_connections.
                stalled_task = asyncio.create_task(
                    srv._send("ping", instance="stalled", timeout=10, retries=1)
                )
                assert await asyncio.to_thread(request_received.wait, 5.0)

                healthy_res = await srv._send("ping", instance="healthy", timeout=5, retries=1)
                assert healthy_res["served_by"] == "healthy"
                assert healthy_received

                stalled_conn = srv._qgis_connections["stalled"]
                healthy_conn = srv._qgis_connections["healthy"]
                worker_fut = srv._get_inflight_workers()["stalled"]
                assert not worker_fut.done()

                stalled_task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await stalled_task

                t_exit_start = time.perf_counter()

            shutdown_elapsed = time.perf_counter() - t_exit_start
            assert shutdown_elapsed < 1.0, (
                f"lifespan shutdown stalled for {shutdown_elapsed:.2f}s on stalled TCP socket"
            )
            assert srv._qgis_connections == {}
            assert srv._instance_executors == {}
            assert healthy_conn.socket is None
            assert stalled_conn.socket is None

            # Force-closing the stalled socket must unblock the worker thread promptly.
            with pytest.raises(ConnectionError):
                await asyncio.wait_for(asyncio.shield(worker_fut), timeout=1.0)
            stalled_lock = srv._get_instance_lock("stalled")
            assert stalled_lock.acquire(blocking=False)
            stalled_lock.release()
    finally:
        stop.set()
        silent_thread.join(timeout=2.0)


@pytest.mark.asyncio
async def test_server_lifespan_parallel_disconnect_and_async_lock_timeout_fallback(
    clean_pool, monkeypatch
):
    """Healthy instances disconnect in parallel while a held async lock falls back to force-close."""
    monkeypatch.setattr(srv, "_SHUTDOWN_DISCONNECT_TIMEOUT", 0.2)

    disconnect_times: dict[str, float] = {}
    t_exit_start = 0.0

    def make_client(name: str) -> MagicMock:
        client = MagicMock(spec=QgisMCPClient)
        client.socket = MagicMock()
        client.disconnect.side_effect = lambda: disconnect_times.__setitem__(
            name, time.perf_counter() - t_exit_start
        )
        return client

    stalled_client = make_client("stalled")
    healthy_client = make_client("healthy")
    monkeypatch.setitem(srv._qgis_connections, "stalled", stalled_client)
    monkeypatch.setitem(srv._qgis_connections, "healthy", healthy_client)

    async_lock = srv._get_async_instance_lock("stalled")
    await async_lock.acquire()
    try:
        async with srv.server_lifespan(srv.mcp):
            t_exit_start = time.perf_counter()

        total_elapsed = time.perf_counter() - t_exit_start
        assert total_elapsed < 1.0
        assert srv._qgis_connections == {}
        assert srv._instance_executors == {}
        assert "healthy" in disconnect_times
        assert "stalled" in disconnect_times
        # Healthy instance disconnects immediately rather than waiting for stalled's timeout.
        assert disconnect_times["healthy"] < 0.1
        assert disconnect_times["stalled"] >= 0.15
    finally:
        async_lock.release()


def test_client_disconnect_is_idempotent_and_shuts_down_before_close():
    """QgisMCPClient.disconnect shuts down before closing, suppresses OSError, and is idempotent."""
    client = QgisMCPClient()
    events: list[str] = []

    sock = MagicMock()
    sock.shutdown.side_effect = lambda how: events.append(f"shutdown:{how}")
    sock.close.side_effect = lambda: events.append("close")
    client.socket = sock
    client._current_timeout = 30

    client.disconnect()
    assert client.socket is None
    assert client._current_timeout is None
    assert events == [f"shutdown:{socket.SHUT_RDWR}", "close"]

    # Second call is a no-op.
    client.disconnect()
    assert events == [f"shutdown:{socket.SHUT_RDWR}", "close"]

    # OSError from shutdown (e.g. ENOTCONN) does not prevent close().
    sock2 = MagicMock()
    sock2.shutdown.side_effect = OSError("not connected")
    client.socket = sock2
    client.disconnect()
    sock2.close.assert_called_once()
    assert client.socket is None

    # _recv_exact raises ConnectionError when socket is None.
    with pytest.raises(ConnectionError, match="Not connected"):
        client._recv_exact(4)


@pytest.mark.asyncio
@pytest.mark.parametrize("concurrency", [4, 8])
async def test_concurrent_cold_start_coalesces_reconnect_attempts(
    cold_start, clean_pool, concurrency
):
    """4 or 8 concurrent cold-start calls share one 5-attempt / 11.0s reconnect schedule."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        closed_port = probe.getsockname()[1]

    connect_calls = 0
    real_connect = QgisMCPClient.connect

    def counting_connect(self, timeout=3.0):
        nonlocal connect_calls
        connect_calls += 1
        return real_connect(self, timeout=timeout)

    with (
        patch.dict(os.environ, {"QGIS_MCP_INSTANCES": f"a=127.0.0.1:{closed_port}"}, clear=True),
        patch.object(QgisMCPClient, "connect", autospec=True, side_effect=counting_connect),
        patch("qgis_mcp.server.asyncio.sleep", new_callable=AsyncMock) as mock_async_sleep,
        patch("qgis_mcp.server.time.sleep") as mock_time_sleep,
    ):
        results = await asyncio.gather(
            *(srv._send("ping", instance="a") for _ in range(concurrency)),
            return_exceptions=True,
        )

    assert len(results) == concurrency
    for res in results:
        assert isinstance(res, ToolError)
        assert "Could not connect to QGIS instance 'a'" in str(res)
    assert connect_calls == srv._FIRST_CONNECT_RETRIES
    assert [c.args[0] for c in mock_async_sleep.await_args_list] == list(srv._FIRST_CONNECT_DELAYS)
    mock_time_sleep.assert_not_called()


@pytest.mark.asyncio
async def test_concurrent_post_connect_timeout_coalesces_reconnect_attempts(connected, clean_pool):
    """4 concurrent post-connect TimeoutError calls share one 3-attempt reconnect schedule."""
    connect_calls = 0

    def timeout_connect(self, timeout=3.0):
        nonlocal connect_calls
        connect_calls += 1
        self.last_error = TimeoutError("timed out")
        return False

    with (
        patch.dict(os.environ, {"QGIS_MCP_INSTANCES": "a=127.0.0.1:9876"}, clear=True),
        patch.object(QgisMCPClient, "connect", autospec=True, side_effect=timeout_connect),
        patch("qgis_mcp.server.asyncio.sleep", new_callable=AsyncMock) as mock_async_sleep,
        patch("qgis_mcp.server.time.sleep") as mock_time_sleep,
    ):
        connected("a")
        results = await asyncio.gather(
            *(srv._send("ping", instance="a") for _ in range(4)),
            return_exceptions=True,
        )

    assert len(results) == 4
    for res in results:
        assert isinstance(res, ToolError)
        assert "Could not connect to QGIS instance 'a'" in str(res)
    assert connect_calls == srv._MAX_RETRIES
    assert [c.args[0] for c in mock_async_sleep.await_args_list] == list(srv._RETRY_DELAYS)
    mock_time_sleep.assert_not_called()


@pytest.mark.asyncio
async def test_coalesced_followers_preserve_error_hint_formatting(cold_start, clean_pool):
    """Terminal leader errors reach every coalesced follower with _get_error_hint intact."""
    with (
        patch.dict(os.environ, {"QGIS_MCP_INSTANCES": "a=127.0.0.1:9876"}, clear=True),
        patch(
            "qgis_mcp.server.get_qgis_connection",
            side_effect=ConnectionRefusedError("Connection refused"),
        ) as mock_get_conn,
        patch("qgis_mcp.server.asyncio.sleep", new_callable=AsyncMock) as mock_async_sleep,
    ):
        results = await asyncio.gather(
            *(srv._send("ping", instance="a") for _ in range(4)),
            return_exceptions=True,
        )

    assert len(results) == 4
    for res in results:
        assert isinstance(res, ToolError)
        assert "Connection refused" in str(res)
        assert "HINT:" in str(res)
    assert mock_get_conn.call_count == srv._FIRST_CONNECT_RETRIES
    assert [c.args[0] for c in mock_async_sleep.await_args_list] == list(srv._FIRST_CONNECT_DELAYS)


@pytest.mark.asyncio
async def test_concurrent_cold_start_recovers_on_late_connect(cold_start, clean_pool):
    """When QGIS starts on attempt 3, all waiting callers reuse the socket and succeed serially."""
    connect_calls = 0
    in_flight = 0
    max_in_flight = 0
    counter_lock = threading.Lock()

    def late_connect(self, timeout=3.0):
        nonlocal connect_calls
        connect_calls += 1
        if connect_calls < 3:
            self.last_error = ConnectionRefusedError("Connection refused")
            return False
        self.socket = MagicMock()
        self.socket.getpeername.return_value = ("127.0.0.1", 9876)
        self.last_error = None
        return True

    def serialized_send(self, command_type, params=None, timeout=30):
        nonlocal in_flight, max_in_flight
        with counter_lock:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
        try:
            time.sleep(0.01)
            return {"status": "success", "result": {"cmd": command_type}}
        finally:
            with counter_lock:
                in_flight -= 1

    with (
        patch.dict(os.environ, {"QGIS_MCP_INSTANCES": "a=127.0.0.1:9876"}, clear=True),
        patch.object(QgisMCPClient, "connect", autospec=True, side_effect=late_connect),
        patch.object(
            QgisMCPClient,
            "is_alive",
            autospec=True,
            side_effect=lambda self: self.socket is not None,
        ),
        patch.object(QgisMCPClient, "send_command", autospec=True, side_effect=serialized_send),
        patch("qgis_mcp.server.asyncio.sleep", new_callable=AsyncMock) as mock_async_sleep,
    ):
        results = await asyncio.gather(
            srv._send("cmd_0", instance="a"),
            srv._send("cmd_1", instance="a"),
            srv._send("cmd_2", instance="a"),
            srv._send("cmd_3", instance="a"),
        )

    assert results == [{"cmd": f"cmd_{i}"} for i in range(4)]
    assert connect_calls == 3
    assert max_in_flight == 1
    assert [c.args[0] for c in mock_async_sleep.await_args_list] == [1.0, 2.0]


@pytest.mark.asyncio
async def test_cancelling_leader_caller_keeps_followers_healthy_and_cleans_up_last_waiter(
    cold_start, clean_pool
):
    """Cancelling the leader caller preserves followers; cancelling the last waiter cancels leader."""
    loop = asyncio.get_running_loop()
    sleep_entered = asyncio.Event()
    release_sleep = asyncio.Event()
    allow_connect = False
    connect_calls = 0

    def controlled_connect(self, timeout=3.0):
        nonlocal connect_calls
        connect_calls += 1
        if not allow_connect:
            self.last_error = ConnectionRefusedError("Connection refused")
            return False
        self.socket = MagicMock()
        self.socket.getpeername.return_value = ("127.0.0.1", 9876)
        self.last_error = None
        return True

    def ok_send(self, command_type, params=None, timeout=30):
        return {"status": "success", "result": {"cmd": command_type}}

    async def gated_sleep(delay):
        sleep_entered.set()
        await release_sleep.wait()

    real_sleep = asyncio.sleep
    with (
        patch.dict(os.environ, {"QGIS_MCP_INSTANCES": "a=127.0.0.1:9876"}, clear=True),
        patch.object(QgisMCPClient, "connect", autospec=True, side_effect=controlled_connect),
        patch.object(
            QgisMCPClient,
            "is_alive",
            autospec=True,
            side_effect=lambda self: self.socket is not None,
        ),
        patch.object(QgisMCPClient, "send_command", autospec=True, side_effect=ok_send),
        patch("qgis_mcp.server.asyncio.sleep", side_effect=gated_sleep),
    ):
        # 1. Cancel the leader caller while two followers wait: followers still recover.
        leader_caller = asyncio.create_task(srv._send("leader_cmd", instance="a"))
        await sleep_entered.wait()

        follower_1 = asyncio.create_task(srv._send("f1", instance="a"))
        follower_2 = asyncio.create_task(srv._send("f2", instance="a"))
        await real_sleep(0)
        await real_sleep(0)

        flight = srv._get_active_reconnect(loop, "a")
        assert flight is not None
        assert flight.waiters == 3

        leader_caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await leader_caller

        assert not flight.task.done()
        assert flight.waiters == 2

        allow_connect = True
        release_sleep.set()
        res_1, res_2 = await asyncio.gather(follower_1, follower_2)
        assert res_1 == {"cmd": "f1"}
        assert res_2 == {"cmd": "f2"}
        assert flight.task.done()
        assert srv._get_active_reconnect(loop, "a") is None
        assert connect_calls == 2

        # 2. Cancel all waiters on a new flight: leader task is cancelled cleanly with no leak.
        srv._invalidate_connection("a")
        srv._first_connected.clear()
        allow_connect = False
        sleep_entered.clear()
        release_sleep.clear()

        w1 = asyncio.create_task(srv._send("w1", instance="a"))
        await sleep_entered.wait()
        w2 = asyncio.create_task(srv._send("w2", instance="a"))
        await real_sleep(0)
        await real_sleep(0)

        flight2 = srv._get_active_reconnect(loop, "a")
        assert flight2 is not None
        assert flight2.waiters == 2

        w1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await w1
        assert not flight2.task.done()
        assert flight2.waiters == 1

        w2.cancel()
        with pytest.raises(asyncio.CancelledError):
            await w2
        assert flight2.task.done()
        assert flight2.task.cancelled()
        assert srv._get_active_reconnect(loop, "a") is None


@pytest.mark.asyncio
async def test_fast_fail_retries_1_does_not_wait_on_sleeping_reconnect_leader(
    cold_start, clean_pool
):
    """Explicit retries=1 bypasses an active cold-start leader sleeping in asyncio.sleep."""
    sleep_entered = asyncio.Event()
    release_sleep = asyncio.Event()
    connect_calls = 0

    def failing_connect(self, timeout=3.0):
        nonlocal connect_calls
        connect_calls += 1
        self.last_error = ConnectionRefusedError("Connection refused")
        return False

    async def gated_sleep(delay):
        sleep_entered.set()
        await release_sleep.wait()

    with (
        patch.dict(os.environ, {"QGIS_MCP_INSTANCES": "a=127.0.0.1:9876"}, clear=True),
        patch.object(QgisMCPClient, "connect", autospec=True, side_effect=failing_connect),
        patch("qgis_mcp.server.asyncio.sleep", side_effect=gated_sleep),
    ):
        leader_caller = asyncio.create_task(srv._send("ping", instance="a"))
        try:
            await sleep_entered.wait()
            assert connect_calls == 1

            # Fast-fail probe must not block on the sleeping leader's release_sleep event.
            with pytest.raises(ToolError, match="Could not connect"):
                await asyncio.wait_for(
                    srv._send("get_qgis_info", instance="a", retries=1),
                    timeout=1.0,
                )
            assert connect_calls == 2
        finally:
            leader_caller.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await leader_caller
