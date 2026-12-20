"""QgisMCPServer's read loop against a stubbed qgis, driven over a socketpair.

Covers the paths that never reach a handler: the auth lockout, batch shape checks,
and a handler result json cannot encode. Each used to drop the connection or leak
a traceback instead of answering.
"""

import json
import select
import selectors
import socket
import threading
import time
from types import SimpleNamespace
from typing import ClassVar

import pytest

from conftest import FakeQVariant
from qgis_mcp.protocol import HEADER_STRUCT


@pytest.fixture
def server_module(plugin_handlers):
    import qgis_listener.server as mod

    return mod


@pytest.fixture
def server(server_module):
    srv = server_module.QgisMCPServer()
    srv.running = True
    return srv


@pytest.fixture
def peer(server):
    """The client end of a connected pair; the server end is registered as a client."""
    ours, theirs = socket.socketpair()
    ours.setblocking(False)
    theirs.settimeout(1)
    server.clients[ours] = bytearray()
    yield theirs
    ours.close()
    theirs.close()


def _frame(obj):
    data = json.dumps(obj).encode("utf-8")
    return HEADER_STRUCT.pack(len(data)) + data


def _read_frame(sock):
    (length,) = HEADER_STRUCT.unpack(sock.recv(4))
    return json.loads(sock.recv(length))


def test_repeated_bad_tokens_disconnect_the_client(server, server_module, peer, monkeypatch):
    monkeypatch.setenv("QGIS_MCP_TOKEN", "right")
    peer.sendall(_frame({"type": "ping", "token": "wrong"}) * server.MAX_AUTH_FAILURES)

    server.process_server()

    assert server.clients == {} and server._auth_failures == {}
    for _ in range(server.MAX_AUTH_FAILURES - 1):
        assert _read_frame(peer)["message"] == server_module.AUTH_FAILED_MESSAGE
    assert peer.recv(4) == b"", "the server closed its end"


def test_accepted_command_resets_the_failure_count(server, peer, monkeypatch):
    monkeypatch.setenv("QGIS_MCP_TOKEN", "right")
    bad = _frame({"type": "ping", "token": "wrong"})
    good = _frame({"type": "ping", "token": "right"})
    peer.sendall(bad * (server.MAX_AUTH_FAILURES - 1) + good + bad)

    server.process_server()

    assert len(server.clients) == 1
    assert list(server._auth_failures.values()) == [1]


def test_batch_rejects_malformed_shapes(server, server_module):
    with pytest.raises(server_module.CommandError):
        server.batch("ping")

    results = server.batch([42, {"type": "batch", "params": {"commands": []}}])

    assert [r["status"] for r in results] == ["error", "error"]
    assert "object" in results[0]["message"]
    assert "'batch'" in results[1]["message"]


def test_batch_blocks_high_risk_processing_and_models_but_allows_benign(server, monkeypatch):
    dispatched = []
    monkeypatch.setattr(
        server,
        "_dispatch",
        lambda cmd: (dispatched.append(cmd), {"status": "success", "result": {"ok": True}})[1],
    )

    results = server.batch(
        [
            {
                "type": "execute_processing",
                "params": {
                    "algorithm": "native:postgisexecutesql",
                    "parameters": {"DATABASE": "db", "SQL": "SELECT 1"},
                },
            },
            {
                "type": "execute_processing",
                "params": {
                    "algorithm": "NATIVE:FileDownloader",
                    "parameters": {"URL": "http://127.0.0.1/m", "OUTPUT": "/tmp/m"},
                },
            },
            {
                "type": "start_processing_job",
                "params": {"algorithm": "gdal:translate", "parameters": {"OUTPUT": "/tmp/a.tif"}},
            },
            {
                "type": "execute_processing_batch",
                "params": {
                    "algorithm": "script:evil",
                    "parameters_list": [{}],
                },
            },
            {"type": "run_model", "params": {"model": "model:x"}},
            {"type": "create_processing_model", "params": {"name": "m", "steps": []}},
            {
                "type": "execute_processing",
                "params": {"algorithm": "gdal:translate", "parameters": {"OUTPUT": "memory:"}},
            },
            {
                "type": "execute_processing",
                "params": {"algorithm": "grass7:db.execute", "parameters": {"sql": "SELECT 1"}},
            },
            {
                "type": "execute_processing",
                "params": {"algorithm": "grass:db.execute", "parameters": {"sql": "SELECT 1"}},
            },
            {
                "type": "execute_processing",
                "params": {"algorithm": "saga:rastercalculator", "parameters": {}},
            },
            {
                "type": "execute_processing",
                "params": {"algorithm": "sagang:rastercalculator", "parameters": {}},
            },
            {
                "type": "execute_processing",
                "params": {"algorithm": "otb:BandMath", "parameters": {}},
            },
            {
                "type": "execute_processing",
                "params": {"algorithm": "pdal:info", "parameters": {}},
            },
            {
                "type": "execute_processing",
                "params": {"algorithm": "r:custom_script", "parameters": {}},
            },
            {
                "type": "execute_processing",
                "params": {
                    "algorithm": "native:savefeatures",
                    "parameters": {
                        "INPUT": "/vsicurl/http://127.0.0.1:9/canary.geojson",
                        "OUTPUT": "\\\\127.0.0.1\\share\\canary.gpkg",
                    },
                },
            },
            {
                "type": "execute_processing",
                "params": {"algorithm": "native:buffer", "parameters": {"OUTPUT": "memory:"}},
            },
            {
                "type": "execute_processing",
                "params": {"algorithm": "native:clip", "parameters": {"OUTPUT": "memory:"}},
            },
        ]
    )

    assert [r["status"] for r in results] == [
        "error",
        "error",
        "error",
        "error",
        "error",
        "error",
        "error",
        "error",
        "error",
        "error",
        "error",
        "error",
        "error",
        "error",
        "error",
        "success",
        "success",
    ]
    assert [c["params"]["algorithm"] for c in dispatched] == ["native:buffer", "native:clip"]


def test_unserializable_result_is_answered_not_dropped(server, peer):
    (ours,) = server.clients

    server._send_response(ours, {"status": "success", "result": {1, 2}})

    reply = _read_frame(peer)
    assert reply["status"] == "error" and reply["internal"] is True
    assert "serializable" in reply["message"]
    assert ours in server.clients


def test_finite_response_encodes_directly_without_json_safe(
    server, server_module, peer, monkeypatch
):
    (ours,) = server.clients

    def fail_if_called(_value):
        raise AssertionError("_json_safe should not run for finite payloads")

    monkeypatch.setattr(server_module, "_json_safe", fail_if_called)
    response = {
        "status": "success",
        "result": {"rows": [{"id": 1, "val": 3.5, "ok": True, "empty": None}], "tuple": (1, 2.0)},
    }

    server._send_response(ours, response)

    reply = _read_frame(peer)
    assert reply == {
        "status": "success",
        "result": {"rows": [{"id": 1, "val": 3.5, "ok": True, "empty": None}], "tuple": [1, 2.0]},
    }


def test_non_finite_floats_fall_back_to_json_safe_as_null(server, peer):
    (ours,) = server.clients
    response = {
        "status": "success",
        "result": {
            "nan": float("nan"),
            "pos_inf": float("inf"),
            "neg_inf": float("-inf"),
            "nested": [1.5, (float("nan"), {"inf": float("inf")})],
        },
    }

    server._send_response(ours, response)

    reply = _read_frame(peer)
    assert reply == {
        "status": "success",
        "result": {
            "nan": None,
            "pos_inf": None,
            "neg_inf": None,
            "nested": [1.5, [None, {"inf": None}]],
        },
    }


def test_non_finite_float_with_unserializable_value_returns_internal_error(server, peer):
    (ours,) = server.clients

    server._send_response(
        ours,
        {"status": "success", "result": {"nan": float("nan"), "bad": {1, 2}}},
    )

    reply = _read_frame(peer)
    assert reply["status"] == "error" and reply["internal"] is True
    assert "serializable" in reply["message"]
    assert ours in server.clients


def test_non_finite_float_dict_key_returns_internal_error(server, peer):
    (ours,) = server.clients

    server._send_response(ours, {"status": "success", "result": {float("nan"): 1}})

    reply = _read_frame(peer)
    assert reply["status"] == "error" and reply["internal"] is True
    assert "serializable" in reply["message"]
    assert ours in server.clients


def test_circular_reference_returns_internal_error(server, peer):
    (ours,) = server.clients
    circular = {}
    circular["self"] = circular

    server._send_response(ours, {"status": "success", "result": circular})

    reply = _read_frame(peer)
    assert reply["status"] == "error" and reply["internal"] is True
    assert "serializable" in reply["message"]
    assert ours in server.clients


def test_send_response_emits_compact_json(server, peer):
    (ours,) = server.clients

    server._send_response(ours, {"status": "success", "result": {"a": 1, "b": [2, 3]}})
    (length,) = HEADER_STRUCT.unpack(peer.recv(4))
    raw_finite = peer.recv(length)
    assert raw_finite == b'{"status":"success","result":{"a":1,"b":[2,3]}}'

    server._send_response(ours, {"status": "success", "result": {"x": float("nan"), "y": 1}})
    (length,) = HEADER_STRUCT.unpack(peer.recv(4))
    raw_fallback = peer.recv(length)
    assert raw_fallback == b'{"status":"success","result":{"x":null,"y":1}}'


def test_json_safe_reuses_clean_subtrees_copy_on_write(server_module):
    import math

    clean_dict = {"a": 1, "b": [2, 3.5]}
    clean_list = [{"id": 1}, {"id": 2}]
    clean_tuple = (1, 2.5)
    dirty_branch = {"ok": clean_dict, "bad": float("nan")}
    root = {
        "clean_dict": clean_dict,
        "clean_list": clean_list,
        "clean_tuple": clean_tuple,
        "dirty": dirty_branch,
    }

    sanitized = server_module._json_safe(root)

    assert sanitized is not root
    assert sanitized["clean_dict"] is clean_dict
    assert sanitized["clean_list"] is clean_list
    assert sanitized["clean_tuple"] is clean_tuple
    assert sanitized["dirty"] is not dirty_branch
    assert sanitized["dirty"]["ok"] is clean_dict
    assert sanitized["dirty"]["bad"] is None
    assert math.isnan(dirty_branch["bad"]), "original input must not be mutated"
    assert server_module._json_safe(clean_dict) is clean_dict
    assert server_module._json_safe(clean_list) is clean_list


def test_misspelled_parameter_is_rejected_not_silently_ignored(server):
    """Nearly every handler ends in **kwargs, which swallows a typo otherwise."""
    response = server._dispatch({"type": "get_layers", "params": {"limits": 5}})

    assert response["status"] == "error"
    assert "limits" in response["message"]
    assert "ids_only, include_counts, limit, offset" in response["message"], (
        "the accepted names are the hint"
    )
    assert "internal" not in response, "a caller mistake, not a plugin defect"


def test_known_parameters_still_reach_the_handler(server):
    assert server._dispatch({"type": "ping", "params": {}}) == {
        "status": "success",
        "result": {"pong": True},
    }
    assert server._dispatch({"type": "ping"})["status"] == "success"


def test_frames_split_across_recv_chunks_are_reassembled(server, peer):
    """One request arriving in pieces must be answered once, not dropped."""
    (ours,) = server.clients
    payload = _frame({"type": "ping"})
    peer.sendall(payload[:3])

    server.process_server()
    assert bytes(server.clients[ours]) == payload[:3], "held until the frame completes"

    peer.sendall(payload[3:] + _frame({"type": "ping"}))
    server.process_server()

    assert _read_frame(peer)["result"] == {"pong": True}
    assert _read_frame(peer)["result"] == {"pong": True}
    assert bytes(server.clients[ours]) == b"", "consumed bytes are dropped"


def test_convert_attribute_turns_qt_dates_into_iso_strings(server):
    import datetime

    class FakeQDate:
        def toPyDate(self):
            return datetime.date(2020, 1, 2)

    class FakeQDateTime:
        def toPyDateTime(self):
            return datetime.datetime(2021, 3, 4, 5, 6, 7)

    class NullVariant(FakeQVariant):
        def isNull(self):
            return True

    assert server._convert_attribute(NullVariant()) is None
    assert server._convert_attribute(FakeQDate()) == "2020-01-02"
    assert server._convert_attribute(FakeQDateTime()) == "2021-03-04T05:06:07"
    assert server._convert_attribute(datetime.date(2020, 1, 2)) == "2020-01-02"
    assert server._convert_attribute(3.5) == 3.5


def test_set_layer_style_validates_and_applies_opacity(server, monkeypatch):
    from unittest.mock import MagicMock

    from qgis_listener.errors import CommandError

    layer = MagicMock()
    layer.id.return_value = "L1"
    monkeypatch.setattr(server, "iface", MagicMock())
    monkeypatch.setattr(server, "_get_vector_layer", lambda lid: layer)
    monkeypatch.setattr(server, "_style_single", lambda *a: MagicMock())

    for bad in (-0.1, 1.5):
        with pytest.raises(CommandError, match="opacity"):
            server.set_layer_style(layer_id="L1", style_type="single", opacity=bad)

    res = server.set_layer_style(layer_id="L1", style_type="single", opacity=0.6)
    assert res == {"ok": True}
    layer.setOpacity.assert_called_once_with(0.6)


def test_create_layout_validates_page_size_and_orientation(server, monkeypatch):
    from unittest.mock import MagicMock

    import qgis_listener.handlers.layout as layout_mod
    from qgis_listener.errors import CommandError

    project = MagicMock()
    monkeypatch.setattr(layout_mod, "QgsProject", MagicMock(**{"instance.return_value": project}))
    monkeypatch.setattr(
        layout_mod, "QgsLayoutItemPage", MagicMock(Portrait=0, Landscape=1), raising=False
    )

    with pytest.raises(CommandError, match="orientation"):
        server.create_layout(name="L", orientation="diagonal")
    project.layoutManager().addLayout.assert_not_called()

    layout_instance = MagicMock()
    page = MagicMock()
    page.setPageSize.return_value = False
    layout_instance.pageCollection.return_value.page.return_value = page
    monkeypatch.setattr(layout_mod, "QgsPrintLayout", lambda p: layout_instance)

    with pytest.raises(CommandError, match="page_size"):
        server.create_layout(name="L", page_size="B99")
    project.layoutManager().addLayout.assert_not_called()


def test_add_layout_legend_filters_layers_and_rejects_unknown(server, monkeypatch):
    from unittest.mock import MagicMock

    import qgis_listener.handlers.layout as layout_mod
    from qgis_listener.errors import CommandError

    layout = MagicMock()
    legend = MagicMock()
    monkeypatch.setattr(server, "_get_layout", lambda name: layout)
    monkeypatch.setattr(server, "_find_layout_map", lambda _l, mid=None: None)
    monkeypatch.setattr(layout_mod, "QgsLayoutItemLegend", lambda _l: legend, raising=False)

    def fake_layer(lid):
        if lid == "L1":
            return "layer_obj_1"
        raise CommandError(f"Layer not found: {lid}")

    monkeypatch.setattr(server, "_layer", fake_layer)

    with pytest.raises(CommandError, match="Layer not found"):
        server.add_layout_legend(layout_name="L", layer_ids=["nonexistent"])

    res = server.add_layout_legend(layout_name="L", layer_ids=["L1"])
    assert res["ok"] is True
    legend.setAutoUpdateModel.assert_called_once_with(False)
    legend.model().rootGroup().removeAllChildren.assert_called_once_with()
    legend.model().rootGroup().addLayer.assert_called_once_with("layer_obj_1")


def test_add_layout_map_validates_extent_and_scale(server, monkeypatch):
    from unittest.mock import MagicMock

    import qgis_listener.handlers.layout as layout_mod
    from qgis_listener.errors import CommandError

    layout = MagicMock()
    map_item = MagicMock()
    monkeypatch.setattr(server, "_get_layout", lambda name: layout)
    monkeypatch.setattr(layout_mod, "QgsLayoutItemMap", lambda _l: map_item)
    monkeypatch.setattr(layout_mod, "QgsRectangle", lambda *a: ("rect", a), raising=False)

    for bad_extent in ([0, 0, 1], [10, 0, 5, 10], [0, 10, 5, 5]):
        with pytest.raises(CommandError, match="extent"):
            server.add_layout_map(
                layout_name="L", x=0, y=0, width=100, height=100, extent=bad_extent
            )

    for bad_scale in (0, -500):
        with pytest.raises(CommandError, match="scale"):
            server.add_layout_map(layout_name="L", x=0, y=0, width=100, height=100, scale=bad_scale)

    layout.addLayoutItem.assert_not_called()

    res = server.add_layout_map(
        layout_name="L",
        x=0,
        y=0,
        width=100,
        height=100,
        extent=[1.0, 2.0, 3.0, 4.0],
        scale=5000.0,
    )
    assert res == {"ok": True}
    map_item.zoomToExtent.assert_called_once_with(("rect", (1.0, 2.0, 3.0, 4.0)))
    map_item.setScale.assert_called_once_with(5000.0)


def test_non_loopback_server_rejects_commands_once_the_token_is_revoked(
    server, server_module, monkeypatch
):
    # start() demanded a token to bind 0.0.0.0; revoking it afterwards must not
    # silently turn the network endpoint into an unauthenticated execute_code.
    server.host = "0.0.0.0"
    monkeypatch.setattr(server_module, "read_token", lambda: None)

    response = server.execute_command({"type": "ping"})

    assert response["status"] == "error"
    assert "token" in response["message"].lower()


def test_loopback_server_still_accepts_commands_without_a_token(server, server_module, monkeypatch):
    server.host = "localhost"
    monkeypatch.setattr(server_module, "read_token", lambda: None)

    assert server.execute_command({"type": "ping"})["status"] == "success"


def test_address_family_follows_the_host(server_module):
    assert server_module.address_family("::1") == socket.AF_INET6
    assert server_module.address_family("localhost") == socket.AF_INET
    assert server_module.address_family("127.0.0.1") == socket.AF_INET


def test_a_large_frame_is_read_in_one_tick(server, peer, monkeypatch):
    # One 64 KB recv per 25 ms tick made a multi-MB request take seconds.
    monkeypatch.setattr(server, "_in_dispatch", False)
    # 150 KB (> 2 * 64 KB RECV_CHUNK_SIZE) fits Linux socketpair buffers while
    # still proving multiple chunks are drained in a single tick.
    peer.sendall(_frame({"type": "ping", "padding": "x" * 150_000}))
    import time

    time.sleep(0.01)

    server.process_server()

    assert "status" in _read_frame(peer)


# ---------------------------------------------------------------------------
# Event-driven QSocketNotifier I/O tests
# ---------------------------------------------------------------------------


class _FakeSignal:
    def __init__(self):
        self.slots = []

    def connect(self, slot):
        self.slots.append(slot)

    def disconnect(self, slot=None):
        if slot is None:
            self.slots.clear()
        elif slot in self.slots:
            self.slots.remove(slot)

    def emit(self, *args):
        for slot in list(self.slots):
            slot(*args)


class _FakeNotifier:
    """In-memory QSocketNotifier stand-in that tracks lifecycle and state transitions."""

    instances: ClassVar[list] = []
    events: ClassVar[list | None] = None

    def __init__(self, fd, event_type, parent=None):
        assert isinstance(fd, int)
        self.fd = fd
        self.event_type = event_type
        self.parent = parent
        self.enabled = False
        self.deleted = False
        self.activated = _FakeSignal()
        self.enabled_history = []
        self.__class__.instances.append(self)

    def setEnabled(self, enabled):
        self.enabled = bool(enabled)
        self.enabled_history.append(self.enabled)
        if self.__class__.events is not None:
            self.__class__.events.append(("setEnabled", self.fd, self.event_type, self.enabled))

    def isEnabled(self):
        return self.enabled

    def setParent(self, parent):
        self.parent = parent
        if self.__class__.events is not None:
            self.__class__.events.append(("setParent", self.fd, self.event_type, parent))

    def deleteLater(self):
        self.deleted = True
        if self.__class__.events is not None:
            self.__class__.events.append(("deleteLater", self.fd, self.event_type))


class _FakeTimer:
    """In-memory QTimer stand-in tracking active timers and singleShot callbacks."""

    instances: ClassVar[list] = []
    single_shots: ClassVar[list] = []

    def __init__(self):
        self.timeout = _FakeSignal()
        self.interval = None
        self.active = False
        self.__class__.instances.append(self)

    def start(self, interval):
        self.interval = interval
        self.active = True

    def stop(self):
        self.active = False

    @classmethod
    def singleShot(cls, delay, callback):
        cls.single_shots.append((delay, callback))


@pytest.fixture
def fake_qt(server_module, monkeypatch):
    """Install fake QSocketNotifier and QTimer on server_module with clean state."""
    _FakeNotifier.instances = []
    _FakeNotifier.events = None
    _FakeTimer.instances = []
    _FakeTimer.single_shots = []
    monkeypatch.setattr(server_module, "QSocketNotifier", _FakeNotifier)
    monkeypatch.setattr(server_module, "QTimer", _FakeTimer)
    monkeypatch.setattr(server_module, "SOCKET_READ", "READ")
    monkeypatch.setattr(server_module, "SOCKET_WRITE", "WRITE")
    return _FakeNotifier, _FakeTimer


def test_compat_exports_socket_notifier_enums_pyqt6_and_pyqt5(plugin_handlers):
    import qgis_listener.compat as compat

    assert compat.SOCKET_READ is not None
    assert compat.SOCKET_WRITE is not None

    class PyQt6Notifier:
        class Type:
            Read = "qt6-read"
            Write = "qt6-write"

    class PyQt5Notifier:
        Read = "qt5-read"
        Write = "qt5-write"

    assert compat._enum((PyQt6Notifier, "Type.Read"), (PyQt6Notifier, "Read")) == "qt6-read"
    assert compat._enum((PyQt6Notifier, "Type.Write"), (PyQt6Notifier, "Write")) == "qt6-write"
    assert compat._enum((PyQt5Notifier, "Type.Read"), (PyQt5Notifier, "Read")) == "qt5-read"
    assert compat._enum((PyQt5Notifier, "Type.Write"), (PyQt5Notifier, "Write")) == "qt5-write"


def test_start_attaches_listen_notifier_without_polling_timer_and_sets_tcp_nodelay(
    server_module, fake_qt
):
    fake_notifier, fake_timer = fake_qt
    srv = server_module.QgisMCPServer(host="127.0.0.1", port=0)
    assert srv.start() is True
    try:
        port = srv.socket.getsockname()[1]
        assert srv._use_notifiers is True
        assert srv.timer is None
        assert srv._outbound_timer is None
        assert fake_timer.instances == []
        assert srv._listen_notifier is not None
        assert srv._listen_notifier.fd == int(srv.socket.fileno())
        assert srv._listen_notifier.event_type == "READ"
        assert srv._listen_notifier.enabled is True

        client = socket.create_connection(("127.0.0.1", port), timeout=1)
        try:
            srv._listen_notifier.activated.emit(srv._listen_notifier.fd)
            assert len(srv.clients) == 1
            (client_sock,) = srv.clients
            assert client_sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY) != 0
            read_n = srv._read_notifiers[client_sock]
            write_n = srv._write_notifiers[client_sock]
            assert read_n.event_type == "READ" and read_n.enabled is True
            assert write_n.event_type == "WRITE" and write_n.enabled is False
            assert len(fake_notifier.instances) == 3
        finally:
            client.close()
    finally:
        srv.stop()


def test_write_notifier_toggles_only_while_outbound_buffer_is_pending(server_module, fake_qt):
    _, fake_timer = fake_qt
    srv = server_module.QgisMCPServer(host="127.0.0.1", port=0)
    assert srv.start() is True
    try:

        class _PartialSocket:
            def __init__(self):
                self.chunks = []
                self.allow_bytes = 64

            def fileno(self):
                return 4242

            def send(self, data):
                if self.allow_bytes <= 0:
                    raise BlockingIOError
                n = min(len(data), self.allow_bytes)
                self.chunks.append(bytes(data[:n]))
                self.allow_bytes -= n
                return n

            def close(self):
                pass

        sock = _PartialSocket()
        srv.clients[sock] = bytearray()
        srv._attach_client_notifiers(sock)
        write_n = srv._write_notifiers[sock]
        assert write_n.enabled is False

        # Small response fits in 64 bytes -> flushed immediately, Write notifier stays off.
        srv._send_response(sock, {"ok": 1})
        assert sock not in srv.outbound
        assert write_n.enabled is False
        assert srv._outbound_timer is None

        # Next response exceeds remaining send capacity -> queued, Write notifier turns on.
        sock.allow_bytes = 4
        srv._send_response(sock, {"status": "success", "data": "x" * 200})
        assert sock in srv.outbound and srv.outbound[sock].pending is True
        assert write_n.enabled is True
        assert srv._outbound_timer is not None and srv._outbound_timer.active is True

        # Socket becomes writable and drains -> Write notifier turns off and safety timer stops.
        sock.allow_bytes = 10_000
        write_n.activated.emit(write_n.fd)
        assert sock not in srv.outbound
        assert write_n.enabled is False
        assert srv._outbound_timer is None
        assert all(not t.active for t in fake_timer.instances)
    finally:
        srv.stop()


def test_in_dispatch_pauses_inbound_notifiers_while_flushing_outbound(
    server_module, fake_qt, monkeypatch
):
    _, fake_timer = fake_qt
    srv = server_module.QgisMCPServer(host="127.0.0.1", port=0)
    assert srv.start() is True
    try:

        class _PartialSocket:
            def __init__(self):
                self.chunks = []
                self.allow_bytes = 4

            def fileno(self):
                return 4243

            def send(self, data):
                if self.allow_bytes <= 0:
                    raise BlockingIOError
                n = min(len(data), self.allow_bytes)
                self.chunks.append(bytes(data[:n]))
                self.allow_bytes -= n
                return n

            def close(self):
                pass

        port = srv.socket.getsockname()[1]
        c1 = socket.create_connection(("127.0.0.1", port), timeout=1)
        try:
            srv._listen_notifier.activated.emit(srv._listen_notifier.fd)
            (s1,) = srv.clients
            read_n = srv._read_notifiers[s1]
            write_n = srv._write_notifiers[s1]

            pending_sock = _PartialSocket()
            srv.clients[pending_sock] = bytearray()
            srv._attach_client_notifiers(pending_sock)
            pending_read_n = srv._read_notifiers[pending_sock]
            pending_write_n = srv._write_notifiers[pending_sock]
            expected_payload = {"status": "success", "data": "x" * 200}
            srv._send_response(pending_sock, expected_payload)
            assert pending_sock in srv.outbound
            assert pending_write_n.enabled is True

            observed = {}
            dispatch_calls = 0

            def slow_execute(req):
                nonlocal dispatch_calls
                dispatch_calls += 1
                observed["in_dispatch"] = srv._in_dispatch
                observed["listen_enabled"] = srv._listen_notifier.enabled
                observed["read_enabled"] = read_n.enabled
                observed["pending_read_enabled"] = pending_read_n.enabled
                observed["pending_write_enabled"] = pending_write_n.enabled

                # Outbound callbacks must flush queued responses while in dispatch.
                before_write = sum(len(c) for c in pending_sock.chunks)
                pending_sock.allow_bytes = 20
                pending_write_n.activated.emit(pending_write_n.fd)
                after_write = sum(len(c) for c in pending_sock.chunks)
                observed["flushed_via_write_notifier"] = after_write > before_write
                observed["write_still_enabled_after_partial"] = pending_write_n.enabled

                pending_sock.allow_bytes = 20
                srv._on_outbound_safety_tick()
                after_safety = sum(len(c) for c in pending_sock.chunks)
                observed["flushed_via_safety_tick"] = after_safety > after_write

                pending_sock.allow_bytes = 10_000
                srv.process_server()
                observed["drained_via_process_server"] = pending_sock not in srv.outbound
                observed["write_disabled_after_drain"] = pending_write_n.enabled is False

                # Simulate an inbound event arriving while the handler pumps the Qt event loop.
                srv._on_accept_ready(srv._listen_notifier.fd)
                return {"status": "success", "result": {"pong": True}}

            monkeypatch.setattr(srv, "execute_command", slow_execute)
            c1.sendall(_frame({"type": "ping"}))
            readable, _, _ = select.select([s1], [], [], 1.0)
            assert readable == [s1]
            read_n.activated.emit(read_n.fd)

            assert dispatch_calls == 1
            assert observed == {
                "in_dispatch": True,
                "listen_enabled": False,
                "read_enabled": False,
                "pending_read_enabled": False,
                "pending_write_enabled": True,
                "flushed_via_write_notifier": True,
                "write_still_enabled_after_partial": True,
                "flushed_via_safety_tick": True,
                "drained_via_process_server": True,
                "write_disabled_after_drain": True,
            }
            raw_pending = b"".join(pending_sock.chunks)
            frame_len = server_module.HEADER_STRUCT.unpack_from(raw_pending, 0)[0]
            assert json.loads(raw_pending[4 : 4 + frame_len].decode("utf-8")) == expected_payload

            assert srv._in_dispatch is False
            assert srv._listen_notifier.enabled is True
            assert read_n.enabled is True
            assert write_n.enabled is False
            assert len(fake_timer.single_shots) == 1
            delay, cb = fake_timer.single_shots[0]
            assert delay == 0
            cb()
            assert srv._drain_scheduled is False
            assert _read_frame(c1)["result"] == {"pong": True}
        finally:
            c1.close()
    finally:
        srv.stop()


def test_max_clients_rejects_excess_clients_immediately(server_module, fake_qt, monkeypatch):
    srv = server_module.QgisMCPServer(host="127.0.0.1", port=0)
    monkeypatch.setattr(srv, "MAX_CLIENTS", 2)
    assert srv.start() is True
    peers = []
    try:
        port = srv.socket.getsockname()[1]
        for _ in range(2):
            c = socket.create_connection(("127.0.0.1", port), timeout=1)
            peers.append(c)
            srv._listen_notifier.activated.emit(srv._listen_notifier.fd)

        assert len(srv.clients) == 2
        assert srv._listen_notifier.enabled is True

        # Excess client is accepted, sent a framed capacity error, and closed immediately.
        excess = socket.create_connection(("127.0.0.1", port), timeout=1)
        peers.append(excess)
        srv._listen_notifier.activated.emit(srv._listen_notifier.fd)
        assert len(srv.clients) == 2
        assert srv._listen_notifier.enabled is True

        rejection = _read_frame(excess)
        assert rejection["status"] == "error"
        assert "capacity" in rejection["message"].lower()
        assert "2" in rejection["message"]
        excess.settimeout(1.0)
        assert excess.recv(1) == b""

        # Non-blocking send failure on rejection still closes the socket cleanly.
        class _BlockedRejectSocket:
            def __init__(self):
                self.closed = False

            def setblocking(self, flag):
                pass

            def setsockopt(self, *args):
                pass

            def send(self, data):
                raise BlockingIOError

            def close(self):
                self.closed = True

        blocked = _BlockedRejectSocket()
        srv._reject_excess_client(blocked, ("127.0.0.1", 12345))
        assert blocked.closed is True

        # Disconnecting an active client frees a slot for a new connection.
        first_client_sock = next(iter(srv.clients))
        srv._disconnect_client(first_client_sock)
        assert len(srv.clients) == 1
        assert srv._listen_notifier.enabled is True

        c4 = socket.create_connection(("127.0.0.1", port), timeout=1)
        peers.append(c4)
        srv._listen_notifier.activated.emit(srv._listen_notifier.fd)
        assert len(srv.clients) == 2
        assert srv._listen_notifier.enabled is True
    finally:
        for p in peers:
            p.close()
        srv.stop()


def test_fallback_timer_activates_when_qsocketnotifier_unavailable_or_raises(
    server_module, fake_qt, monkeypatch
):
    _, fake_timer = fake_qt

    # Case 1: QSocketNotifier is None
    monkeypatch.setattr(server_module, "QSocketNotifier", None)
    srv1 = server_module.QgisMCPServer(host="127.0.0.1", port=0)
    assert srv1.start() is True
    try:
        assert srv1._use_notifiers is False
        assert srv1._listen_notifier is None
        assert srv1.timer is not None and srv1.timer.active is True
        assert srv1.timer.interval == server_module.POLL_INTERVAL_MS
    finally:
        srv1.stop()

    # Case 2: QSocketNotifier constructor raises
    def broken_notifier(*args, **kwargs):
        raise RuntimeError("not supported on this platform")

    fake_timer.instances = []
    monkeypatch.setattr(server_module, "QSocketNotifier", broken_notifier)
    srv2 = server_module.QgisMCPServer(host="127.0.0.1", port=0)
    assert srv2.start() is True
    try:
        assert srv2._use_notifiers is False
        assert srv2._listen_notifier is None
        assert srv2.timer is not None and srv2.timer.active is True
        assert srv2.timer.interval == server_module.POLL_INTERVAL_MS
    finally:
        srv2.stop()


def test_disconnect_and_stop_detach_notifiers_before_closing_sockets(server_module, fake_qt):
    fake_notifier, _ = fake_qt
    events = []
    fake_notifier.events = events

    class _TrackedSocket:
        def __init__(self, fd):
            self._fd = fd

        def fileno(self):
            return self._fd

        def close(self):
            events.append(("close", self._fd))

    srv = server_module.QgisMCPServer(host="127.0.0.1", port=0)
    assert srv.start() is True
    listen_fd = int(srv.socket.fileno())
    real_listen = srv.socket
    srv.socket = _TrackedSocket(listen_fd)

    client_sock = _TrackedSocket(777)
    srv.clients[client_sock] = bytearray()
    srv._attach_client_notifiers(client_sock)
    events.clear()

    srv._disconnect_client(client_sock)
    close_idx = events.index(("close", 777))
    disable_indices = [
        i for i, e in enumerate(events) if e[0] == "setEnabled" and e[1] == 777 and e[3] is False
    ]
    assert len(disable_indices) == 2
    assert all(i < close_idx for i in disable_indices)
    assert client_sock not in srv._read_notifiers
    assert client_sock not in srv._write_notifiers

    events.clear()
    srv.stop()
    real_listen.close()
    listen_close_idx = events.index(("close", listen_fd))
    listen_disable_idx = next(
        i
        for i, e in enumerate(events)
        if e[0] == "setEnabled" and e[1] == listen_fd and e[3] is False
    )
    assert listen_disable_idx < listen_close_idx
    assert srv._listen_notifier is None
    assert srv._read_notifiers == {}
    assert srv._write_notifiers == {}


def _recv_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("unexpected EOF")
        buf.extend(chunk)
    return bytes(buf)


def _recv_frame_exact(sock):
    (length,) = HEADER_STRUCT.unpack(_recv_exact(sock, 4))
    return json.loads(_recv_exact(sock, length))


class _SelectorHarness:
    """Minimal selectors.DefaultSelector-backed QSocketNotifier harness."""

    def __init__(self):
        self.sel = selectors.DefaultSelector()
        self.by_fd: dict[int, dict[str, object]] = {}

    def sync(self, fd):
        entry = self.by_fd.get(fd, {})
        mask = 0
        if entry.get("READ") and entry["READ"].enabled:
            mask |= selectors.EVENT_READ
        if entry.get("WRITE") and entry["WRITE"].enabled:
            mask |= selectors.EVENT_WRITE
        try:
            self.sel.get_key(fd)
            registered = True
        except KeyError:
            registered = False
        if mask == 0 and registered:
            self.sel.unregister(fd)
        elif mask != 0 and registered:
            self.sel.modify(fd, mask)
        elif mask != 0 and not registered:
            self.sel.register(fd, mask)

    def make_notifier_class(self):
        harness = self

        class _SelectorNotifier:
            def __init__(self, fd, event_type, parent=None):
                self.fd = int(fd)
                self.event_type = event_type
                self.enabled = False
                self.activated = _FakeSignal()
                harness.by_fd.setdefault(self.fd, {})[event_type] = self

            def setEnabled(self, enabled):
                self.enabled = bool(enabled)
                harness.sync(self.fd)

            def setParent(self, parent):
                pass

            def deleteLater(self):
                entry = harness.by_fd.get(self.fd)
                if entry and entry.get(self.event_type) is self:
                    del entry[self.event_type]
                    if not entry:
                        del harness.by_fd[self.fd]

        return _SelectorNotifier

    def pump_until(self, done_event, timeout=5.0):
        deadline = time.perf_counter() + timeout
        while not done_event.is_set() and time.perf_counter() < deadline:
            for key, mask in self.sel.select(timeout=0.05):
                entry = self.by_fd.get(key.fd, {})
                if (mask & selectors.EVENT_WRITE) and "WRITE" in entry and entry["WRITE"].enabled:
                    entry["WRITE"].activated.emit(key.fd)
                if (mask & selectors.EVENT_READ) and "READ" in entry and entry["READ"].enabled:
                    entry["READ"].activated.emit(key.fd)
            while _FakeTimer.single_shots:
                _, cb = _FakeTimer.single_shots.pop(0)
                cb()

    def close(self):
        self.sel.close()


def test_event_driven_loopback_latency_transfer_and_zero_idle_wakeups(server_module, monkeypatch):
    """Loopback regression test: QSocketNotifier outperforms 25 ms polling by >10x with 0 idle wakeups."""
    harness = _SelectorHarness()
    _FakeTimer.instances = []
    _FakeTimer.single_shots = []
    monkeypatch.setattr(server_module, "QSocketNotifier", harness.make_notifier_class())
    monkeypatch.setattr(server_module, "QTimer", _FakeTimer)
    monkeypatch.setattr(server_module, "SOCKET_READ", "READ")
    monkeypatch.setattr(server_module, "SOCKET_WRITE", "WRITE")

    srv = server_module.QgisMCPServer(host="127.0.0.1", port=0)
    big_payload = "A" * (4 * 1024 * 1024)
    monkeypatch.setattr(
        srv,
        "execute_command",
        lambda req: (
            {"status": "success", "result": {"data": big_payload}}
            if req.get("type") == "big"
            else {"status": "success", "result": {"pong": True}}
        ),
    )

    assert srv.start() is True
    try:
        # 1. Idle wakeups check: no active polling timer and selector stays quiet.
        assert srv.timer is None
        assert srv._outbound_timer is None
        assert harness.sel.select(timeout=0.05) == []

        port = srv.socket.getsockname()[1]
        done = threading.Event()
        timings = {}

        def run_client():
            c = socket.create_connection(("127.0.0.1", port), timeout=5)
            c.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            c.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
            try:
                t0 = time.perf_counter()
                for _ in range(20):
                    c.sendall(_frame({"type": "ping"}))
                    assert _recv_frame_exact(c)["result"] == {"pong": True}
                timings["rpc20_ms"] = (time.perf_counter() - t0) * 1000.0

                t1 = time.perf_counter()
                c.sendall(_frame({"type": "big"}))
                assert len(_recv_frame_exact(c)["result"]["data"]) == len(big_payload)
                timings["big4m_ms"] = (time.perf_counter() - t1) * 1000.0
            finally:
                c.close()
                done.set()

        t = threading.Thread(target=run_client, daemon=True)
        t.start()
        harness.pump_until(done, timeout=5.0)
        t.join(timeout=5)
        assert done.is_set(), "client thread timed out"

        # 20 sequential RPCs under 25ms polling takes ~500ms; event-driven must be >10x faster.
        assert timings["rpc20_ms"] < 50.0, f"20 RPCs too slow: {timings['rpc20_ms']:.2f} ms"
        # 4 MiB over 64 KiB buffers under 25ms polling takes ~1353ms; event-driven must be >10x faster.
        assert timings["big4m_ms"] < 130.0, f"4 MiB transfer too slow: {timings['big4m_ms']:.2f} ms"
    finally:
        srv.stop()
        harness.close()


# ---------------------------------------------------------------------------
# _fix_command and _record_client_version client_root hardening tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_root",
    [
        "/tmp/marker_a\\",
        "/tmp/marker_a\\ ",
        "C:\\",
        "C:\\Users\\me\\qgis-mcp\\",
        "/tmp/%MARKER_ENV%/test",
        "C:\\Users\\%USERNAME%\\qgis-mcp",
        "/tmp/!history",
        "/tmp/^caret",
        "/tmp/%MARKER_ENV%/^!test",
        "/tmp/\x1b[31mred",
        "/tmp/nul\x00byte",
        "/tmp/del\x7fchar",
        "/tmp/line1\nline2",
        "/tmp/line1\rline2",
        "/tmp/tab\tchar",
    ],
)
@pytest.mark.parametrize("platform", ["linux", "win32"])
def test_fix_command_rejects_shell_metacharacters_trailing_backslash_and_controls(
    server, server_module, monkeypatch, platform, bad_root
):
    monkeypatch.setattr(server_module.sys, "platform", platform)

    assert server._fix_command("source", bad_root) == ""
    server._record_client_version("0.0.1-bad", kind="source", raw_root=bad_root)
    assert "0.0.1-bad" in server.client_versions
    assert "0.0.1-bad" not in server.client_fixes


def test_fix_command_accepts_clean_posix_and_rejects_interior_backslash_on_posix(
    server, server_module, monkeypatch
):
    monkeypatch.setattr(server_module.sys, "platform", "linux")

    assert server._fix_command("source", "/tmp/checkout") == 'uv --directory "/tmp/checkout" sync'
    assert (
        server._fix_command("source", "/tmp/my checkout")
        == 'uv --directory "/tmp/my checkout" sync'
    )
    # Interior backslashes can still escape inside POSIX double quotes.
    assert server._fix_command("source", r"C:\Users\me\qgis-mcp") == ""
    assert server._fix_command("source", r"/tmp/foo\bar") == ""

    server._record_client_version("0.0.1-posix", kind="source", raw_root="/tmp/checkout")
    assert server.client_fixes["0.0.1-posix"] == 'uv --directory "/tmp/checkout" sync'


def test_fix_command_accepts_clean_windows_paths_on_win32(server, server_module, monkeypatch):
    monkeypatch.setattr(server_module.sys, "platform", "win32")

    assert (
        server._fix_command("source", r"C:\Users\me\qgis-mcp")
        == r'uv --directory "C:\Users\me\qgis-mcp" sync'
    )
    assert (
        server._fix_command("source", r"C:\Program Files\qgis-mcp")
        == r'uv --directory "C:\Program Files\qgis-mcp" sync'
    )
    assert server._fix_command("source", "/tmp/checkout") == 'uv --directory "/tmp/checkout" sync'

    server._record_client_version("0.0.1-win-ok", kind="source", raw_root=r"C:\Users\me\qgis-mcp")
    assert server.client_fixes["0.0.1-win-ok"] == r'uv --directory "C:\Users\me\qgis-mcp" sync'


def test_diagnose_excludes_trailing_backslash_and_cmd_metacharacter_fixes(
    server, peer, monkeypatch
):
    import sys
    from unittest.mock import MagicMock

    import qgis_listener.handlers.system as sys_mod

    monkeypatch.setattr(sys.modules["qgis.PyQt.QtCore"], "QT_VERSION_STR", "6.8.0", raising=False)
    monkeypatch.setattr(sys_mod, "Qgis", MagicMock(**{"version.return_value": "3.40.0"}))
    registry = MagicMock(**{"providers.return_value": []})
    monkeypatch.setattr(
        sys_mod, "QgsApplication", MagicMock(**{"processingRegistry.return_value": registry})
    )
    project = MagicMock(**{"fileName.return_value": "", "mapLayers.return_value": {}})
    monkeypatch.setattr(sys_mod, "QgsProject", MagicMock(**{"instance.return_value": project}))

    envelopes = [
        {
            "type": "ping",
            "client_version": "0.0.1-a",
            "client_install": "source",
            "client_root": "/tmp/marker_a\\",
        },
        {
            "type": "ping",
            "client_version": "0.0.1-b",
            "client_install": "source",
            "client_root": "/tmp/marker_b --injected-flag marker_val",
        },
        {
            "type": "ping",
            "client_version": "0.0.1-c",
            "client_install": "source",
            "client_root": "/tmp/marker_z\\",
        },
        {
            "type": "ping",
            "client_version": "0.0.1-win",
            "client_install": "source",
            "client_root": "/tmp/%MARKER_ENV%/^!test",
        },
    ]
    (srv_sock,) = server.clients
    for env in envelopes:
        peer.sendall(_frame(env))
        select.select([srv_sock], [], [], 1.0)
        server.process_server()
        assert _read_frame(peer)["status"] == "success"

    peer.sendall(_frame({"type": "diagnose"}))
    select.select([srv_sock], [], [], 1.0)
    server.process_server()
    diag = _read_frame(peer)
    assert diag["status"] == "success", diag

    client_versions = next(c for c in diag["result"]["checks"] if c["name"] == "client_versions")
    fixes = client_versions["detail"].get("fixes", {})
    for rejected in ("0.0.1-a", "0.0.1-c", "0.0.1-win"):
        assert rejected not in fixes, (rejected, fixes)
    assert fixes.get("0.0.1-b") == 'uv --directory "/tmp/marker_b --injected-flag marker_val" sync'


@pytest.mark.parametrize(
    "blocked_key",
    [
        "PostgreSQL/connections/example_conn/password",
        "PostgreSQL/connections/example_conn/username",
        "PostgreSQL//connections/demo/Password",
        r"PostgreSQL\connections\demo\password",
        "qgis/connections-wms/demo/password",
        "qgis/connections-wms/demo/username",
        "proxy/proxyPassword",
        "/proxy/proxyPassword",
        "proxy//proxyUser",
        "proxy/user",
        "auth/masterpassword",
        "qgis/auth/db",
        "auth/",
        "qgis/plugins/my_plugin/authcfg",
        "qgis/plugins/my_plugin/api_key",
        "qgis/plugins/my_plugin/apiKey",
        "qgis/plugins/my_plugin/token",
        "qgis/plugins/my_plugin/secret",
        "qgis/plugins/my_plugin/pwd",
        "qgis/plugins/my_plugin/passwd",
        "qgis/plugins/my_plugin/credential",
        "qgis/connections-wms/corp/http-header/authorization",
        "qgis/connections-xyz/tiles/http-header/cookie",
        "qgis/connections-wfs/corp/http-header/proxy-authorization",
        "connections/ows/items/wms/connections/items/corp/http-header/authorization",
        "qgis/connections-wms/corp/http-header/x-custom-auth",
        "qgis/connections-wms/corp/http-headers/x-custom-header",
        "qgis/connections-wms/corp/HTTP-Header/Authorization",
        r"qgis\connections-wms\corp\HTTP-Header\X-Custom-Auth",
        "",
        "   ",
        "///",
        "qgis/bad\x00key",
        123,
    ],
)
def test_sensitive_or_invalid_setting_keys_are_blocked_without_touching_qgs_settings(
    server, server_module, monkeypatch, blocked_key
):
    """Blocked keys fail in get_setting, set_setting, and batch before touching QgsSettings."""
    import qgis_listener.handlers.system as sys_mod

    touched = []

    class RecordingSettings:
        def value(self, key):
            touched.append(("value", key))
            return "LEAKED"

        def contains(self, key):
            touched.append(("contains", key))
            return True

        def setValue(self, key, value):
            touched.append(("setValue", key, value))

    monkeypatch.setattr(sys_mod, "QgsSettings", RecordingSettings)

    get_resp = server._dispatch({"type": "get_setting", "params": {"key": blocked_key}})
    assert get_resp["status"] == "error"

    set_resp = server._dispatch(
        {"type": "set_setting", "params": {"key": blocked_key, "value": "x"}}
    )
    assert set_resp["status"] == "error"

    batch_resp = server._dispatch(
        {
            "type": "batch",
            "params": {"commands": [{"type": "get_setting", "params": {"key": blocked_key}}]},
        }
    )
    assert batch_resp["status"] == "success"
    assert batch_resp["result"][0]["status"] == "error"

    assert touched == [], f"QgsSettings was accessed for blocked key {blocked_key!r}: {touched}"


@pytest.mark.parametrize(
    "benign_key",
    [
        "qgis/sketching/sketching_enabled",
        "locale/userLocale",
        "layout/author_name",
        "qgis/connections-wms/corp/referer",
    ],
)
def test_benign_setting_keys_work_in_get_set_and_batch(server, monkeypatch, benign_key):
    """Normal QGIS preference keys still work across get_setting, set_setting, and batch."""
    import qgis_listener.handlers.system as sys_mod

    store = {benign_key: "true"}

    class MemorySettings:
        def value(self, key):
            return store.get(key)

        def contains(self, key):
            return key in store

        def setValue(self, key, value):
            store[key] = value

    monkeypatch.setattr(sys_mod, "QgsSettings", MemorySettings)

    get_resp = server._dispatch({"type": "get_setting", "params": {"key": benign_key}})
    assert get_resp["status"] == "success"
    assert get_resp["result"] == {"key": benign_key, "value": "true", "exists": True}

    set_resp = server._dispatch(
        {"type": "set_setting", "params": {"key": benign_key, "value": "false"}}
    )
    assert set_resp["status"] == "success"
    assert store[benign_key] == "false"

    batch_resp = server._dispatch(
        {
            "type": "batch",
            "params": {"commands": [{"type": "get_setting", "params": {"key": benign_key}}]},
        }
    )
    assert batch_resp["status"] == "success"
    assert batch_resp["result"][0]["status"] == "success"
    assert batch_resp["result"][0]["result"]["value"] == "false"


def test_setting_key_blocklists_match_between_server_and_plugin():
    """MCP server validation and QGIS plugin handler share identical setting blocklists."""
    import qgis_listener.handlers.system as sys_mod

    import qgis_mcp.validation as val_mod

    assert sys_mod._SENSITIVE_SETTING_SUBSTRINGS == val_mod._SENSITIVE_SETTING_SUBSTRINGS
    assert sys_mod._SENSITIVE_SETTING_SEGMENTS == val_mod._SENSITIVE_SETTING_SEGMENTS
    assert sys_mod._CONNECTION_CREDENTIAL_SEGMENTS == val_mod._CONNECTION_CREDENTIAL_SEGMENTS


def test_read_frames_accepts_exact_max_message_size_and_rejects_one_byte_over(
    server, server_module, peer, monkeypatch
):
    """_read_frames accounts for the 4-byte length prefix, allowing exact MAX_MESSAGE_SIZE."""
    (ours,) = server.clients
    cap = 1024
    monkeypatch.setattr(server_module, "MAX_MESSAGE_SIZE", cap)

    exact_payload = b"a" * cap
    exact_frame = server_module.HEADER_STRUCT.pack(len(exact_payload)) + exact_payload
    assert len(exact_frame) == cap + 4
    frames = list(server._read_frames(ours, exact_frame))
    assert frames == [exact_payload]
    assert bytes(server.clients[ours]) == b""

    # One byte over MAX_MESSAGE_SIZE in a single chunk is rejected.
    oversized_payload = b"b" * (cap + 1)
    oversized_frame = server_module.HEADER_STRUCT.pack(len(oversized_payload)) + oversized_payload
    with pytest.raises(ValueError, match="Buffer exceeded"):
        list(server._read_frames(ours, oversized_frame))

    # Reset buffer and verify header-only chunk declaring MAX_MESSAGE_SIZE + 1 is also rejected.
    server.clients[ours].clear()
    with pytest.raises(ValueError, match="Message too large"):
        list(server._read_frames(ours, server_module.HEADER_STRUCT.pack(cap + 1)))


def test_send_response_returns_structured_error_when_exceeding_max_response_size(
    server, server_module, peer, monkeypatch
):
    """Oversized responses return a structured error instead of framing past MAX_RESPONSE_SIZE."""
    (ours,) = server.clients
    monkeypatch.setattr(server_module, "MAX_RESPONSE_SIZE", 256)

    server._send_response(ours, {"status": "success", "result": {"blob": "X" * 500}})

    reply = _read_frame(peer)
    assert reply["status"] == "error"
    assert "Response too large" in reply["message"]
    assert "max 256 bytes" in reply["message"]
    assert ours in server.clients


@pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity"])
def test_inbound_non_finite_json_tokens_are_rejected_and_socket_stays_usable(server, peer, token):
    raw_bad = f'{{"type": "set_canvas_scale", "params": {{"scale": {token}}}}}'.encode()
    peer.sendall(HEADER_STRUCT.pack(len(raw_bad)) + raw_bad + _frame({"type": "ping"}))

    server.process_server()

    err_reply = _read_frame(peer)
    assert err_reply["status"] == "error"
    assert "Invalid JSON" in err_reply["message"]
    assert token in err_reply["message"]

    ok_reply = _read_frame(peer)
    assert ok_reply == {"status": "success", "result": {"pong": True}}
    assert len(server.clients) == 1


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), "nan", "inf", "-inf"])
def test_layout_and_style_handlers_reject_non_finite_floats_and_strings(server, monkeypatch, bad):
    from unittest.mock import MagicMock

    from qgis_listener.errors import CommandError

    layer = MagicMock()
    layer.id.return_value = "L1"
    symbol = MagicMock()
    renderer = MagicMock()
    renderer.symbol.return_value = symbol
    monkeypatch.setattr(server, "iface", MagicMock())
    monkeypatch.setattr(server, "_get_vector_layer", lambda lid: layer)
    monkeypatch.setattr(server, "_style_single", lambda *a: renderer)

    with pytest.raises(CommandError, match="opacity"):
        server.set_layer_style(layer_id="L1", style_type="single", opacity=bad)
    with pytest.raises(CommandError, match="size"):
        server.set_layer_style(layer_id="L1", style_type="single", size=bad)
    with pytest.raises(CommandError, match="min_value"):
        server._band_range(MagicMock(), 1, bad, 10.0)
    with pytest.raises(CommandError, match="max_value"):
        server._band_range(MagicMock(), 1, 0.0, bad)

    with pytest.raises(CommandError, match="extent"):
        server.add_layout_map("L", 0, 0, 100, 100, extent=[bad, 0, 10, 10])
    with pytest.raises(CommandError, match="scale"):
        server.add_layout_map("L", 0, 0, 100, 100, scale=bad)
    with pytest.raises(CommandError, match="width"):
        server.add_layout_map("L", 0, 0, bad, 100)
    with pytest.raises(CommandError, match="interval_x"):
        server.add_layout_grid("L", interval_x=bad, interval_y=1.0)
    with pytest.raises(CommandError, match="interval_y"):
        server.add_layout_grid("L", interval_x=1.0, interval_y=bad)
    with pytest.raises(CommandError, match="x"):
        server.update_layout_item("L", "item1", x=bad)
    with pytest.raises(CommandError, match="width"):
        server.update_layout_item("L", "item1", width=bad)


def test_layout_grid_rejects_near_zero_interval_in_handler(server):
    from qgis_listener.errors import CommandError

    with pytest.raises(CommandError, match="interval_x"):
        server.add_layout_grid("L", interval_x=1e-12, interval_y=1.0)
    with pytest.raises(CommandError, match="interval_y"):
        server.add_layout_grid("L", interval_x=1.0, interval_y=0.0)


# ---------------------------------------------------------------------------
# Bounded batch execution & per-tick socket frame drain budgets
# ---------------------------------------------------------------------------


def test_batch_enforces_max_commands_and_guards_unhashable_type(server, server_module):
    oversized = [{"type": "ping"} for _ in range(server.MAX_BATCH_COMMANDS + 1)]
    with pytest.raises(server_module.CommandError, match=f"maximum of {server.MAX_BATCH_COMMANDS}"):
        server.batch(oversized)

    # Also returns structured error envelope when invoked through _dispatch (direct socket call)
    resp = server._dispatch({"type": "batch", "params": {"commands": oversized}})
    assert resp["status"] == "error"
    assert str(server.MAX_BATCH_COMMANDS) in resp["message"]

    # Unhashable `type` (e.g. list) returns a slot error instead of raising TypeError
    results = server.batch([{"type": ["ping"]}, {"type": "ping"}])
    assert results[0]["status"] == "error"
    assert "string" in results[0]["message"]
    assert results[1] == {"status": "success", "result": {"pong": True}}


def test_batch_stops_at_time_budget_and_pumps_qt_events(server, server_module, monkeypatch):
    monkeypatch.setattr(server, "BATCH_TIME_BUDGET", 0.15)
    monkeypatch.setattr(server, "_BATCH_PUMP_INTERVAL", 0.05)

    pumps = []
    monkeypatch.setattr(
        server_module,
        "QCoreApplication",
        SimpleNamespace(processEvents=lambda: pumps.append(1)),
    )

    executed = []

    def slow_dispatch(cmd):
        executed.append(cmd["params"]["idx"])
        time.sleep(0.06)
        return {"status": "success", "result": {"idx": cmd["params"]["idx"]}}

    monkeypatch.setattr(server, "_dispatch", slow_dispatch)

    commands = [{"type": "ping", "params": {"idx": i}} for i in range(6)]
    results = server.batch(commands)

    assert len(results) == 6
    assert len(executed) < 6, "batch must stop before running every command past budget"
    assert len(executed) >= 2
    assert len(pumps) >= 1, "batch must pump Qt events during multi-command execution"
    for i in range(len(executed)):
        assert results[i] == {"status": "success", "result": {"idx": i}}
    for i in range(len(executed), 6):
        assert results[i]["status"] == "error"
        assert results[i]["timed_out"] is True
        assert "budget" in results[i]["message"]


def test_pipelined_frames_exceeding_tick_cap_drain_across_ticks_without_loss(
    server, peer, monkeypatch
):
    monkeypatch.setattr(server, "MAX_FRAMES_PER_TICK", 4)
    monkeypatch.setattr(server, "TICK_TIME_BUDGET", 5.0)
    (ours,) = server.clients

    total = 10
    payload = b"".join(_frame({"type": "ping"}) for _ in range(total))
    peer.sendall(payload)

    # Tick 1: dispatches 4 frames and keeps 6 buffered
    server.process_server()
    replies = [_read_frame(peer) for _ in range(4)]
    assert all(r["result"] == {"pong": True} for r in replies)
    assert len(server.clients[ours]) > 0, "remaining frames must stay buffered"

    # Tick 2: drains 4 more from buffer without losing or duplicating frames
    server.process_server()
    replies.extend(_read_frame(peer) for _ in range(4))
    assert len(server.clients[ours]) > 0

    # Tick 3: drains final 2 frames
    server.process_server()
    replies.extend(_read_frame(peer) for _ in range(2))
    assert len(replies) == total
    assert all(r["result"] == {"pong": True} for r in replies)
    assert bytes(server.clients[ours]) == b""


def test_tick_time_budget_defers_remaining_frames_to_next_tick(server, peer, monkeypatch):
    monkeypatch.setattr(server, "MAX_FRAMES_PER_TICK", 16)
    monkeypatch.setattr(server, "TICK_TIME_BUDGET", 0.05)

    seen = []

    def slow_exec(req):
        seen.append(req["params"]["seq"])
        time.sleep(0.03)
        return {"status": "success", "result": {"seq": req["params"]["seq"]}}

    monkeypatch.setattr(server, "execute_command", slow_exec)

    total = 5
    peer.sendall(b"".join(_frame({"type": "ping", "params": {"seq": i}}) for i in range(total)))

    server.process_server()
    assert 1 <= len(seen) < total, "tick time budget must stop early"

    ticks = 1
    while len(seen) < total and ticks < 10:
        server.process_server()
        ticks += 1

    assert seen == list(range(total)), "every buffered frame runs once in order across ticks"
    replies = [_read_frame(peer)["result"]["seq"] for _ in range(total)]
    assert replies == list(range(total))


def test_pipelined_burst_on_one_client_does_not_starve_other_client(server, monkeypatch):
    monkeypatch.setattr(server, "MAX_FRAMES_PER_TICK", 6)
    monkeypatch.setattr(server, "TICK_TIME_BUDGET", 5.0)

    s1, c1 = socket.socketpair()
    s2, c2 = socket.socketpair()
    try:
        for s in (s1, s2):
            s.setblocking(False)
            server.clients[s] = bytearray()
        for c in (c1, c2):
            c.settimeout(1)

        # Client 1 pipelines 10 frames; client 2 sends 2 frames
        c1.sendall(b"".join(_frame({"type": "ping"}) for _ in range(10)))
        c2.sendall(b"".join(_frame({"type": "ping"}) for _ in range(2)))

        # Tick 1: client 2 must receive both of its responses without waiting for client 1's burst
        server.process_server()
        assert _read_frame(c2)["result"] == {"pong": True}
        assert _read_frame(c2)["result"] == {"pong": True}

        # Client 1 received 4 frames in tick 1 (total 6 across both clients)
        c1_replies = [_read_frame(c1) for _ in range(4)]

        # Tick 2: remaining 6 frames for client 1 complete
        server.process_server()
        c1_replies.extend(_read_frame(c1) for _ in range(6))
        assert len(c1_replies) == 10
        assert all(r["result"] == {"pong": True} for r in c1_replies)
    finally:
        for sock in (s1, c1, s2, c2):
            sock.close()


def test_notifier_mode_schedules_deferred_drain_when_tick_budget_hit(
    server_module, fake_qt, monkeypatch
):
    _, fake_timer = fake_qt
    srv = server_module.QgisMCPServer(host="127.0.0.1", port=0)
    monkeypatch.setattr(srv, "MAX_FRAMES_PER_TICK", 2)
    monkeypatch.setattr(srv, "TICK_TIME_BUDGET", 5.0)
    assert srv.start() is True
    try:
        port = srv.socket.getsockname()[1]
        c1 = socket.create_connection(("127.0.0.1", port), timeout=1)
        try:
            srv._listen_notifier.activated.emit(srv._listen_notifier.fd)
            (s1,) = srv.clients
            read_n = srv._read_notifiers[s1]

            c1.sendall(b"".join(_frame({"type": "ping"}) for _ in range(4)))
            readable, _, _ = select.select([s1], [], [], 1.0)
            assert readable == [s1]
            read_n.activated.emit(read_n.fd)

            # First 2 frames dispatched; deferred drain scheduled for the buffered 2
            assert _read_frame(c1)["result"] == {"pong": True}
            assert _read_frame(c1)["result"] == {"pong": True}
            assert len(fake_timer.single_shots) == 1
            delay, cb = fake_timer.single_shots.pop(0)
            assert delay == 0
            cb()

            assert _read_frame(c1)["result"] == {"pong": True}
            assert _read_frame(c1)["result"] == {"pong": True}
            assert bytes(srv.clients[s1]) == b""
        finally:
            c1.close()
    finally:
        srv.stop()


@pytest.mark.parametrize(
    ("cmd_type", "params"),
    [
        ("list_connection_tables", {"provider": "postgres", "connection": "pg"}),
        ("add_layer_from_connection", {"provider": "postgres", "connection": "pg", "table": "t"}),
        (
            "import_layer_to_connection",
            {"layer_id": "l1", "provider": "postgres", "connection": "pg", "table": "t"},
        ),
        ("execute_connection_sql", {"provider": "postgres", "connection": "pg", "sql": "SELECT 1"}),
        ("add_vector_layer", {"path": "/tmp/a.gpkg"}),
        ("add_raster_layer", {"path": "/tmp/a.tif"}),
        ("add_web_layer", {"url": "https://tiles.example.test/{z}/{x}/{y}.png", "service": "xyz"}),
        ("load_project", {"path": "/tmp/p.qgz"}),
        ("restore_checkpoint", {"checkpoint_id": "cp1"}),
    ],
)
def test_dispatch_installs_quiet_credentials_and_restores_on_success_and_error(
    server, server_module, monkeypatch, cmd_type, params
):
    """Every dispatched command runs under _QuietCredentials and restores the GUI instance."""
    import functools

    import qgis_listener.credentials as creds_mod

    seen = []
    orig = getattr(server, cmd_type)

    @functools.wraps(orig)
    def ok_handler(*_args, **_kwargs):
        seen.append(creds_mod.QgsCredentials.instance())
        return {"ok": True}

    monkeypatch.setattr(server, cmd_type, ok_handler)
    server._signatures.pop(cmd_type, None)

    resp = server._dispatch({"type": cmd_type, "params": params})
    assert resp["status"] == "success"
    assert len(seen) == 1
    assert isinstance(seen[0], creds_mod._QuietCredentials)
    assert creds_mod.QgsCredentials.instance() == "gui-dialog"

    @functools.wraps(orig)
    def failing_handler(*_args, **_kwargs):
        seen.append(creds_mod.QgsCredentials.instance())
        raise RuntimeError("boom")

    monkeypatch.setattr(server, cmd_type, failing_handler)
    server._signatures.pop(cmd_type, None)
    err_resp = server._dispatch({"type": cmd_type, "params": params})
    assert err_resp["status"] == "error" and err_resp["internal"] is True
    assert isinstance(seen[1], creds_mod._QuietCredentials)
    assert creds_mod.QgsCredentials.instance() == "gui-dialog"


def test_nested_batch_dispatch_restores_gui_credentials_only_after_outermost_exits(
    server, server_module, monkeypatch
):
    """Nested _dispatch calls inside batch share _QuietCredentials and isolate refusal hints."""
    import qgis_listener.credentials as creds_mod

    seen_instances = []
    call_index = {"n": 0}

    def step_handler(step, **_kwargs):
        active = creds_mod.QgsCredentials.instance()
        seen_instances.append(active)
        call_index["n"] += 1
        if step == "ok":
            return {"step": "ok"}
        if step == "auth_fail":
            active.request("postgres", "", "", "Expired password")
            raise server_module.CommandError("Connection refused")
        raise server_module.CommandError("Table missing")

    monkeypatch.setattr(server, "ping", step_handler)
    server._signatures.pop("ping", None)

    resp = server._dispatch(
        {
            "type": "batch",
            "params": {
                "commands": [
                    {"type": "ping", "params": {"step": "ok"}},
                    {"type": "ping", "params": {"step": "auth_fail"}},
                    {"type": "ping", "params": {"step": "plain_fail"}},
                ]
            },
        }
    )

    assert resp["status"] == "success"
    results = resp["result"]
    assert results[0] == {"status": "success", "result": {"step": "ok"}}
    assert results[1]["status"] == "error"
    assert "credential prompt was suppressed" in results[1]["message"]
    assert results[2]["status"] == "error"
    assert results[2]["message"] == "Table missing"
    assert "prompt was suppressed" not in results[2]["message"]

    # All three nested dispatches ran under the exact same _QuietCredentials instance.
    assert len(seen_instances) == 3
    assert all(isinstance(inst, creds_mod._QuietCredentials) for inst in seen_instances)
    assert seen_instances[0] is seen_instances[1] is seen_instances[2]
    # The original GUI credentials handler is restored once the outermost batch exits.
    assert creds_mod.QgsCredentials.instance() == "gui-dialog"


def test_dispatch_annotates_master_password_and_avoids_duplicate_probe_hint(
    server, server_module, monkeypatch
):
    """Master password refusals are reported cleanly and probe hints are not duplicated."""
    import qgis_listener.credentials as creds_mod

    def master_locked(path, **_kwargs):
        creds_mod.QgsCredentials.instance().requestMasterPassword("")
        raise server_module.CommandError(f"Failed to load project: {path}")

    monkeypatch.setattr(server, "load_project", master_locked)
    server._signatures.pop("load_project", None)

    resp = server._dispatch({"type": "load_project", "params": {"path": "/tmp/p.qgz"}})
    assert resp["status"] == "error"
    assert "internal" not in resp
    assert "master password prompt was suppressed" in resp["message"]
    assert creds_mod.QgsCredentials.instance() == "gui-dialog"

    def double_annotated(**_kwargs):
        with creds_mod.suppress_credentials() as inner:
            creds_mod.QgsCredentials.instance().request("pg", "", "")
            raise server_module.CommandError(inner.annotate_error("Connect failed"))

    monkeypatch.setattr(server, "ping", double_annotated)
    server._signatures.pop("ping", None)

    resp2 = server._dispatch({"type": "ping", "params": {}})
    assert resp2["status"] == "error"
    assert resp2["message"].count("credential prompt was suppressed") == 1
    assert creds_mod.QgsCredentials.instance() == "gui-dialog"


def test_dispatch_returns_non_internal_error_for_provider_connection_exception(
    server, plugin_handlers, monkeypatch
):
    """Provider connection errors in list_connection_tables and add_layer_from_connection are user errors."""
    from unittest.mock import MagicMock

    conn_mod = plugin_handlers.connections
    conn = MagicMock()
    conn.capabilities.return_value = conn_mod.CONN_CAP_SQL_LAYERS
    conn.tables.side_effect = conn_mod.QgsProviderConnectionException("auth expired")
    conn.tableUri.side_effect = conn_mod.QgsProviderConnectionException("auth expired")
    monkeypatch.setattr(server, "_connection", lambda *_: conn)

    resp1 = server._dispatch(
        {"type": "list_connection_tables", "params": {"provider": "postgres", "connection": "pg"}}
    )
    assert resp1["status"] == "error"
    assert "internal" not in resp1
    assert "auth expired" in resp1["message"]

    resp2 = server._dispatch(
        {
            "type": "add_layer_from_connection",
            "params": {"provider": "postgres", "connection": "pg", "table": "roads"},
        }
    )
    assert resp2["status"] == "error"
    assert "internal" not in resp2
    assert "auth expired" in resp2["message"]


@pytest.mark.parametrize("bad_val", [123, None, ["a"], {"a": 1}, True])
def test_base_helpers_guard_types_and_unhashable_keys(server, server_module, bad_val):
    CommandError = server_module.CommandError

    with pytest.raises(CommandError, match="layer_id must be a string"):
        server._layer(bad_val)

    with pytest.raises(CommandError, match="CRS must be a string"):
        server._parse_crs(bad_val)

    with pytest.raises(CommandError, match="expression must be a string"):
        server._check_filter_expression(object(), bad_val)

    with pytest.raises(CommandError, match="Unknown mode"):
        server._pick({"a": 1}, bad_val, "mode")


@pytest.mark.parametrize(
    "bad_fields",
    [
        "not-a-list",
        123,
        ["not-a-dict"],
        [{"name": "only_name"}],
        [{"type": "string"}],
        [{"name": 123, "type": "string"}],
        [{"name": "col", "type": 123}],
    ],
)
def test_create_memory_layer_rejects_malformed_fields_without_adding_layer(
    server, plugin_handlers, monkeypatch, bad_fields
):
    from unittest.mock import MagicMock

    project = MagicMock()
    qgs_project = MagicMock(**{"instance.return_value": project})
    monkeypatch.setattr(plugin_handlers.layers, "QgsProject", qgs_project)

    resp = server._dispatch(
        {
            "type": "create_memory_layer",
            "params": {"name": "tmp", "geometry_type": "Point", "fields": bad_fields},
        }
    )
    assert resp["status"] == "error"
    assert "internal" not in resp
    project.addMapLayer.assert_not_called()


def test_create_memory_layer_validates_crs_via_parse_crs(server, plugin_handlers, monkeypatch):
    from unittest.mock import MagicMock

    bad_crs = MagicMock()
    bad_crs.isValid.return_value = False
    monkeypatch.setattr(plugin_handlers.base, "QgsCoordinateReferenceSystem", lambda _c: bad_crs)

    resp1 = server._dispatch(
        {
            "type": "create_memory_layer",
            "params": {"name": "tmp", "geometry_type": "Point", "crs": "EPSG:999999"},
        }
    )
    assert resp1["status"] == "error"
    assert "internal" not in resp1
    assert "Invalid CRS" in resp1["message"]

    resp2 = server._dispatch(
        {
            "type": "create_memory_layer",
            "params": {"name": "tmp", "geometry_type": "Point", "crs": 4326},
        }
    )
    assert resp2["status"] == "error"
    assert "internal" not in resp2
    assert "CRS must be a string" in resp2["message"]


@pytest.mark.parametrize(
    "cmd,params",
    [
        ("find_layer", {"name_pattern": 123}),
        ("add_web_layer", {"url": "https://example.com/{z}/{x}/{y}.png", "service": 123}),
        ("get_message_log", {"level": 123}),
        ("get_message_log", {"level": ["warning"]}),
    ],
)
def test_dispatch_returns_non_internal_error_for_malformed_string_args(server, cmd, params):
    resp = server._dispatch({"type": cmd, "params": params})
    assert resp["status"] == "error"
    assert "internal" not in resp


def test_get_message_log_allows_none_level(server):
    resp = server._dispatch({"type": "get_message_log", "params": {"level": None}})
    assert resp["status"] == "success"
    assert resp["result"]["count"] == 0


@pytest.mark.parametrize(
    ("cmd_type", "path", "provider"),
    [
        ("add_raster_layer", "/vsis3?bucket=marker-bucket&key=probe.tif", "gdal"),
        ("add_raster_layer", "/vsigs?bucket=marker&key=a.tif", "gdal"),
        ("add_raster_layer", "/vsizip//vsis3?bucket=marker&key=a.zip/dem.tif", "gdal"),
        ("add_raster_layer", "/vsicurl_streaming?url=https://example.invalid/a.tif", "gdal"),
        ("add_raster_layer", "%2Fvsis3%3Fbucket=marker-bucket&key=probe.tif", "gdal"),
        ("add_raster_layer", "&#47;vsis3&#63;bucket=marker&amp;key=a.tif", "gdal"),
        ("add_vector_layer", "file://marker.invalid/share/probe.csv", "delimitedtext"),
        ("add_vector_layer", "FILE://marker.invalid/share/probe.csv", "delimitedtext"),
        ("add_vector_layer", "file:////marker.invalid/share/probe.csv", "delimitedtext"),
        ("add_vector_layer", "file:%2F%2Fmarker.invalid/share/probe.csv", "delimitedtext"),
        ("add_vector_layer", r"file:\\marker.invalid\share\probe.csv", "delimitedtext"),
        ("add_vector_layer", r"\/marker.invalid\share\probe.gpkg", "ogr"),
        ("add_vector_layer", r"/\marker.invalid/share/probe.gpkg", "ogr"),
        ("add_vector_layer", "%5C%2Fmarker.invalid%5Cshare%5Cprobe.gpkg", "ogr"),
        ("add_vector_layer", "postgresql:host=marker.invalid dbname=probe", "ogr"),
        ("add_raster_layer", "wmts:url=https://example.invalid/wmts", "gdal"),
        ("add_vector_layer", "odbc:DSN=marker", "ogr"),
        ("add_vector_layer", "ogcapi:https://example.invalid/ogc", "ogr"),
        ("add_raster_layer", "xyz:https://example.invalid/{z}/{x}/{y}.png", "gdal"),
        ("add_vector_layer", "mongodb:mongodb://marker.invalid/db", "ogr"),
        ("add_vector_layer", "mongodbv3:mongodb://marker.invalid/db", "ogr"),
        ("add_raster_layer", "dods:https://example.invalid/dods", "gdal"),
        ("add_vector_layer", "postgresql%3Ahost=marker.invalid dbname=probe", "ogr"),
    ],
)
def test_execute_command_rejects_remote_vsi_uri_unc_and_driver_bypasses(
    server, plugin_handlers, monkeypatch, cmd_type, path, provider
):
    from unittest.mock import MagicMock

    vector_ctor = MagicMock()
    raster_ctor = MagicMock()
    monkeypatch.setattr(plugin_handlers.layers, "QgsVectorLayer", vector_ctor)
    monkeypatch.setattr(plugin_handlers.layers, "QgsRasterLayer", raster_ctor)

    resp = server.execute_command(
        {"type": cmd_type, "params": {"path": path, "provider": provider}}
    )
    assert resp["status"] == "error", f"Bypassed: {path}"
    vector_ctor.assert_not_called()
    raster_ctor.assert_not_called()


@pytest.mark.parametrize(
    ("cmd_type", "path", "provider"),
    [
        ("add_vector_layer", r"C:\data\roads.gpkg", "ogr"),
        ("add_vector_layer", "C:/data/roads.gpkg", "ogr"),
        ("add_vector_layer", "/tmp/roads.gpkg", "ogr"),
        ("add_vector_layer", "file:///tmp/roads.csv", "delimitedtext"),
        ("add_vector_layer", "file://localhost/tmp/roads.csv", "delimitedtext"),
        ("add_vector_layer", "file://LOCALHOST/tmp/roads.csv", "delimitedtext"),
        ("add_vector_layer", "Point?crs=epsg:4326", "memory"),
        ("add_vector_layer", "GPKG:/path/to/file.gpkg:layer_name", "ogr"),
        ("add_raster_layer", 'NETCDF:"/path/file.nc":band', "gdal"),
    ],
)
def test_execute_command_accepts_valid_local_layer_sources(
    server, plugin_handlers, monkeypatch, cmd_type, path, provider
):
    from unittest.mock import MagicMock

    layer = MagicMock()
    layer.isValid.return_value = True
    layer.id.return_value = "L1"
    layer.name.return_value = "data"
    layer.featureCount.return_value = 1
    layer.width.return_value = 10
    layer.height.return_value = 10
    layer.crs.return_value.authid.return_value = "EPSG:4326"
    layer.crs.return_value.isValid.return_value = True
    layer.isSpatial.return_value = True

    monkeypatch.setattr(plugin_handlers.layers, "QgsVectorLayer", MagicMock(return_value=layer))
    monkeypatch.setattr(plugin_handlers.layers, "QgsRasterLayer", MagicMock(return_value=layer))

    resp = server.execute_command(
        {"type": cmd_type, "params": {"path": path, "provider": provider}}
    )
    assert resp["status"] == "success", f"Rejected valid path: {path} -> {resp}"
