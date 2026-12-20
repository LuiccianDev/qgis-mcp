"""Unit tests for the plugin-side wire helpers (no QGIS required).

Covers the non-blocking outbound path: on a non-blocking socket a large
response cannot be written with sendall(), and a partial write that is not
re-queued desyncs the client's length-prefixed framing permanently.
"""

import importlib.util
import os
import socket
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from qgis_mcp.client import QgisMCPClient
from qgis_mcp.protocol import BATCH_BLOCKED_COMMANDS as CLIENT_BLOCKED


def _load_wire():
    """Import wire.py by path.

    ``qgis_listener/__init__.py`` imports the plugin (and therefore ``qgis``),
    so the package cannot be imported outside QGIS. Loading the module file
    directly is what keeps these helpers unit-testable - and asserts they stay
    free of QGIS imports.
    """
    path = os.path.join(os.path.dirname(__file__), "..", "qgis_listener", "wire.py")
    spec = importlib.util.spec_from_file_location("qgis_listener_wire", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


wire = _load_wire()

HEADER_STRUCT = wire.HEADER_STRUCT
BATCH_BLOCKED_COMMANDS = wire.BATCH_BLOCKED_COMMANDS
OutboundBuffer = wire.OutboundBuffer
OutboundOverflow = wire.OutboundOverflow
frame = wire.frame


class FakeSocket:
    """Non-blocking socket accepting a bounded number of bytes per send()."""

    def __init__(self, chunk=None, capacity=None, error=None):
        self.chunk = chunk  # max bytes accepted per send() call
        self.capacity = capacity  # total bytes before raising BlockingIOError
        self.error = error  # exception to raise on send()
        self.sent = bytearray()

    def send(self, view):
        if self.error is not None:
            raise self.error
        n = len(view)
        if self.chunk is not None:
            n = min(n, self.chunk)
        if self.capacity is not None:
            room = self.capacity - len(self.sent)
            if room <= 0:
                raise BlockingIOError("send buffer full")
            n = min(n, room)
        self.sent.extend(bytes(view[:n]))
        return n


def test_frame_prefixes_length():
    assert frame(b"abc") == HEADER_STRUCT.pack(3) + b"abc"


def test_flush_drains_when_socket_accepts_everything():
    buf = OutboundBuffer()
    sock = FakeSocket()
    buf.append(frame(b"hello"))
    assert buf.flush(sock) is True
    assert buf.pending is False
    assert bytes(sock.sent) == frame(b"hello")


def test_partial_writes_are_requeued_and_resumed():
    """The core regression: a 1 MB payload written 1 KB at a time must arrive intact."""
    payload = frame(b"x" * (1024 * 1024))
    buf = OutboundBuffer()
    buf.append(payload)
    sock = FakeSocket(chunk=1024)

    assert buf.flush(sock) is True
    assert bytes(sock.sent) == payload


def test_would_block_leaves_remainder_queued_then_resumes():
    """A full kernel buffer must not lose bytes - the frame resumes exactly where it stopped."""
    payload = frame(b"y" * 5000)
    buf = OutboundBuffer()
    buf.append(payload)

    sock = FakeSocket(capacity=2000)
    assert buf.flush(sock) is False, "should report not-drained when the socket blocks"
    assert buf.pending is True
    assert len(sock.sent) == 2000

    # Peer drains; the rest must complete the frame without duplication or loss.
    sock.capacity = None
    assert buf.flush(sock) is True
    assert bytes(sock.sent) == payload


def test_appends_after_a_partial_send_resume_from_the_read_offset():
    """Bytes queued while a frame is half-written must land after it, exactly once."""
    buf = OutboundBuffer()
    buf.append(frame(b"one"))
    sock = FakeSocket(capacity=5)
    assert buf.flush(sock) is False
    assert len(buf) == len(frame(b"one")) - 5, "len() reports what is still unsent"

    buf.append(frame(b"two"))
    sock.capacity = None
    assert buf.flush(sock) is True
    assert bytes(sock.sent) == frame(b"one") + frame(b"two")
    assert buf.pending is False


def test_compaction_does_not_lose_the_unsent_remainder():
    """Completed chunks are popped immediately without losing the unsent remainder."""
    buf = OutboundBuffer()
    first = b"a" * 50
    second = b"b" * 50
    buf.append_frame(first)
    buf.append_frame(second)
    expected = frame(first) + frame(second)
    # Send past the entire first frame (4 + 50 bytes) and into the second frame.
    sock = FakeSocket(capacity=len(expected) - 10)

    assert buf.flush(sock) is False
    assert len(buf) == 10
    assert len(buf._chunks) == 1, "completed header and payload chunks are released immediately"

    sock.capacity = None
    assert buf.flush(sock) is True
    assert len(buf._chunks) == 0
    assert bytes(sock.sent) == expected


def test_append_frame_queues_header_and_payload_without_copying():
    """append_frame enqueues header + payload memoryviews without copying payload bytes."""
    payload = b"hello zero-copy world"
    buf = OutboundBuffer()
    buf.append_frame(payload)

    assert len(buf) == HEADER_STRUCT.size + len(payload)
    assert len(buf._chunks) == 2
    assert buf._chunks[1].obj is payload

    sock = FakeSocket()
    assert buf.flush(sock) is True
    assert buf.pending is False
    assert bytes(sock.sent) == frame(payload)

    # Empty payload queues only the 4-byte zero-length header.
    buf.append_frame(b"")
    assert len(buf) == HEADER_STRUCT.size
    assert len(buf._chunks) == 1
    sock_empty = FakeSocket()
    assert buf.flush(sock_empty) is True
    assert bytes(sock_empty.sent) == HEADER_STRUCT.pack(0)


def test_append_frame_enforces_overflow_on_combined_length():
    """Overflow cap applies to header + payload combined with an inclusive boundary."""
    buf = OutboundBuffer(max_bytes=HEADER_STRUCT.size + 10)
    buf.append_frame(b"x" * 10)
    assert len(buf) == HEADER_STRUCT.size + 10

    buf_over = OutboundBuffer(max_bytes=HEADER_STRUCT.size + 10)
    with pytest.raises(OutboundOverflow):
        buf_over.append_frame(b"x" * 11)
    assert len(buf_over) == 0
    assert buf_over.pending is False


def test_append_frame_partial_writes_split_4_byte_header():
    """Partial writes splitting the 4-byte length prefix resume cleanly across all stalls."""
    import errno

    payload = b"header-boundary-payload"
    expected = frame(payload)
    buf = OutboundBuffer()
    buf.append_frame(payload)

    # Send 1 byte of the 4-byte header, then hit BlockingIOError.
    sock = FakeSocket(capacity=1)
    assert buf.flush(sock) is False
    assert len(buf) == len(expected) - 1

    # Send 2 more bytes of the header (3 of 4 total).
    sock.capacity = 3
    assert buf.flush(sock) is False
    assert len(buf) == len(expected) - 3

    # Transient EAGAIN leaves remaining bytes intact.
    sock.error = OSError(errno.EAGAIN, "temporarily unavailable")
    assert buf.flush(sock) is False
    assert len(buf) == len(expected) - 3
    sock.error = None

    # Zero-byte send treated as would-block.
    sock.chunk = 0
    assert buf.flush(sock) is False
    assert len(buf) == len(expected) - 3
    sock.chunk = None

    # Cross the header -> payload boundary (last header byte + 2 payload bytes).
    sock.capacity = 6
    assert buf.flush(sock) is False
    assert len(buf) == len(expected) - 6

    # Drain the rest.
    sock.capacity = None
    assert buf.flush(sock) is True
    assert buf.pending is False
    assert bytes(sock.sent) == expected


def test_overflow_counts_only_unsent_bytes():
    buf = OutboundBuffer(max_bytes=100)
    buf.append(b"z" * 100)
    buf.flush(FakeSocket())  # drained, so the cap is free again
    buf.append(b"z" * 100)
    assert len(buf) == 100


def test_zero_return_is_treated_as_would_block():
    buf = OutboundBuffer()
    buf.append(b"data")
    sock = FakeSocket(chunk=0)
    assert buf.flush(sock) is False
    assert buf.pending is True


def test_eagain_oserror_is_treated_as_would_block():
    import errno

    buf = OutboundBuffer()
    buf.append(b"data")
    sock = FakeSocket(error=OSError(errno.EAGAIN, "temporarily unavailable"))
    assert buf.flush(sock) is False
    assert buf.pending is True


def test_real_socket_error_propagates():
    import errno

    buf = OutboundBuffer()
    buf.append(b"data")
    sock = FakeSocket(error=OSError(errno.EPIPE, "broken pipe"))
    with pytest.raises(OSError):
        buf.flush(sock)


def test_multiple_frames_queue_in_order():
    buf = OutboundBuffer()
    buf.append(frame(b"one"))
    buf.append(frame(b"two"))
    sock = FakeSocket(chunk=3)
    assert buf.flush(sock) is True
    assert bytes(sock.sent) == frame(b"one") + frame(b"two")


def test_overflow_raises_when_client_stops_reading():
    buf = OutboundBuffer(max_bytes=100)
    buf.append(b"z" * 90)
    with pytest.raises(OutboundOverflow):
        buf.append(b"z" * 20)


def test_overflow_boundary_is_inclusive():
    buf = OutboundBuffer(max_bytes=100)
    buf.append(b"z" * 100)  # exactly at cap is allowed
    assert len(buf) == 100


def test_plugin_and_client_batch_blocklists_match():
    """Both sides must refuse the same commands, or the guard is only advisory."""
    assert BATCH_BLOCKED_COMMANDS == CLIENT_BLOCKED
    assert {
        "create_postgresql_connection",
        "run_model",
        "create_processing_model",
    } <= BATCH_BLOCKED_COMMANDS


def test_plugin_and_client_payload_caps_match():
    """Both sides must agree on inbound request and outbound response size caps."""
    import qgis_mcp.protocol as client_protocol

    assert wire.MAX_MESSAGE_SIZE == client_protocol.MAX_MESSAGE_SIZE == 10 * 1024 * 1024
    assert wire.MAX_RESPONSE_SIZE == client_protocol.MAX_RESPONSE_SIZE == 64 * 1024 * 1024
    assert wire.MAX_RESPONSE_SIZE == wire.MAX_OUTBOUND_BYTES
    assert QgisMCPClient._MAX_RESPONSE_SIZE == client_protocol.MAX_RESPONSE_SIZE


def test_plugin_and_client_batch_and_tick_budgets_match():
    """Shared batch limits and per-tick drain budgets must stay synchronized."""
    import qgis_mcp.protocol as client_protocol

    assert wire.MAX_BATCH_COMMANDS == client_protocol.MAX_BATCH_COMMANDS
    assert wire.BATCH_TIME_BUDGET == client_protocol.BATCH_TIME_BUDGET
    assert wire.MAX_FRAMES_PER_TICK == client_protocol.MAX_FRAMES_PER_TICK
    assert wire.TICK_TIME_BUDGET == client_protocol.TICK_TIME_BUDGET
    assert 0 < wire.BATCH_TIME_BUDGET < client_protocol.TIMEOUT_LONG
    assert wire.MAX_BATCH_COMMANDS >= 20
    assert wire.MAX_FRAMES_PER_TICK >= 1
    assert wire.TICK_TIME_BUDGET > 0


def test_plugin_and_client_high_risk_algorithm_classifiers_match():
    """Both sides must classify the exact same algorithms and batch entries as high-risk."""
    import qgis_mcp.protocol as client_protocol

    assert wire.HIGH_RISK_ALGORITHM_SUBSTRINGS == client_protocol.HIGH_RISK_ALGORITHM_SUBSTRINGS
    assert wire.HIGH_RISK_ALGORITHMS == client_protocol.HIGH_RISK_ALGORITHMS
    assert wire.SAFE_PROVIDER_PREFIXES == client_protocol.SAFE_PROVIDER_PREFIXES
    assert (
        wire.PROCESSING_BATCH_INSPECTED_COMMANDS
        == client_protocol.PROCESSING_BATCH_INSPECTED_COMMANDS
    )

    cases = [
        # SQL & database import algorithms (including casing/whitespace variants)
        ("native:postgisexecutesql", {"DATABASE": "db", "SQL": "SELECT 1"}, True),
        ("  NATIVE:PostGISExecuteSQL  ", {"DATABASE": "db", "SQL": "SELECT 1"}, True),
        ("native:postgisexecuteandloadsql", {"DATABASE": "db", "SQL": "SELECT 1"}, True),
        ("native:spatialiteexecutesql", {"DATABASE": "db", "SQL": "SELECT 1"}, True),
        ("gdal:executesql", {"OUTPUT": "memory:"}, True),
        ("native:importintopostgis", {"DATABASE": "db"}, True),
        ("qgis:importintospatialite", {"DATABASE": "db"}, True),
        ("native:exporttopostgresql", {"DATABASE": "db"}, True),
        # Network downloader
        ("native:filedownloader", {"URL": "http://127.0.0.1/x", "OUTPUT": "/tmp/x"}, True),
        ("NATIVE:FILEDOWNLOADER", None, True),
        # External script, model, CLI/SQL, and unlisted third-party providers
        ("script:custom_shell", {}, True),
        ("model:my_model", {}, True),
        ("grass7:db.execute", {}, True),
        ("grass:db.execute", {}, True),
        ("grass7:db.select", {}, True),
        ("custom:db.execute", {}, True),
        ("saga:rastercalculator", {}, True),
        ("sagang:rastercalculator", {}, True),
        ("otb:BandMath", {}, True),
        ("pdal:info", {}, True),
        ("r:custom_script", {}, True),
        ("wbt:Buffer", {}, True),
        ("whitebox:Buffer", {}, True),
        ("lastools:lasinfo", {}, True),
        ("unknownplugin:tool", {}, True),
        # GDAL is always high-risk regardless of OUTPUT (CLI subprocess, EXTRA flags, /vsicurl/)
        ("gdal:translate", {"INPUT": "r", "OUTPUT": "/tmp/out.tif"}, True),
        ("gdal:translate", {"INPUT": "r", "OUTPUT": "TEMPORARY_OUTPUT"}, True),
        ("gdal:translate", {"INPUT": "r"}, True),
        ("gdal:translate", None, True),
        ("gdal:translate", {"INPUT": "r", "OUTPUT": "memory:"}, True),
        ("gdal:translate", {"INPUT": "r", "OUTPUT": "MEMORY:temp_layer"}, True),
        (
            "gdal:translate",
            {
                "INPUT": "/vsicurl/http://192.0.2.1/probe.tif",
                "EXTRA": "--config GDAL_HTTP_USERAGENT probe",
                "OUTPUT": "memory:",
            },
            True,
        ),
        # Safe-provider algorithms with high-risk parameters (VSI, UNC, URI, driver, XML, authcfg)
        (
            "native:savefeatures",
            {"INPUT": "/vsicurl/http://127.0.0.1:9/canary.geojson", "OUTPUT": "/tmp/out.gpkg"},
            True,
        ),
        (
            "native:savefeatures",
            {"INPUT": "lyr", "OUTPUT": "\\\\127.0.0.1\\share\\canary.gpkg"},
            True,
        ),
        (
            "native:savefeatures",
            {"INPUT": "//127.0.0.1/share/canary.gpkg", "OUTPUT": "TEMPORARY_OUTPUT"},
            True,
        ),
        (
            "native:savefeatures",
            {"INPUT": "http://127.0.0.1:9/canary.geojson", "OUTPUT": "TEMPORARY_OUTPUT"},
            True,
        ),
        (
            "native:savefeatures",
            {"INPUT": "pg:host=127.0.0.1 dbname=gis", "OUTPUT": "TEMPORARY_OUTPUT"},
            True,
        ),
        (
            "native:savefeatures",
            {"INPUT": "dbname=gis authcfg=abc123", "OUTPUT": "TEMPORARY_OUTPUT"},
            True,
        ),
        (
            "native:savefeatures",
            {"INPUT": "<VRTDataset rasterXSize='1' rasterYSize='1'></VRTDataset>"},
            True,
        ),
        # Nested and encoded parameter values
        (
            "native:mergevectorlayers",
            {"LAYERS": ["lyr1", {"path": "%2Fvsicurl%2Fhttp%3A%2F%2F127.0.0.1%2Fa.geojson"}]},
            True,
        ),
        (
            "native:buffer",
            {"INPUT": ("lyr1", "&#47;vsicurl&#47;https&#58;//example.invalid/a.tif")},
            True,
        ),
        # Benign spatial algorithms on allowlisted providers
        ("native:buffer", {"INPUT": "lyr", "DISTANCE": 10, "OUTPUT": "/tmp/buf.gpkg"}, False),
        ("native:clip", {"INPUT": "lyr", "OVERLAY": "ov", "OUTPUT": "TEMPORARY_OUTPUT"}, False),
        ("qgis:exportaddgeometrycolumns", {"INPUT": "lyr", "OUTPUT": "memory:"}, False),
        ("3d:tessellate", {"INPUT": "lyr", "OUTPUT": "TEMPORARY_OUTPUT"}, False),
        ("", None, False),
        (None, None, False),
    ]
    for alg, params, expected in cases:
        assert wire.is_high_risk_algorithm(alg, params) is expected, (alg, params)
        assert client_protocol.is_high_risk_algorithm(alg, params) is expected, (alg, params)

    batch_cases = [
        (
            "execute_processing",
            {"algorithm": "native:postgisexecutesql", "parameters": {"SQL": "SELECT 1"}},
            True,
        ),
        (
            "start_processing_job",
            {"algorithm": "native:filedownloader", "parameters": {"URL": "http://127.0.0.1/a"}},
            True,
        ),
        (
            "execute_processing_batch",
            {
                "algorithm": "gdal:translate",
                "parameters_list": [{"OUTPUT": "memory:"}, {"OUTPUT": "/tmp/disk.tif"}],
            },
            True,
        ),
        (
            "execute_processing_batch",
            {"algorithm": "gdal:translate", "parameters_list": [{"OUTPUT": "memory:"}]},
            True,
        ),
        (
            "execute_processing",
            {"algorithm": "grass7:db.execute", "parameters": {"sql": "SELECT 1"}},
            True,
        ),
        (
            "execute_processing",
            {"algorithm": "pdal:info", "parameters": {}},
            True,
        ),
        (
            "execute_processing",
            {"algorithm": "r:custom_script", "parameters": {}},
            True,
        ),
        (
            "execute_processing",
            {
                "algorithm": "native:savefeatures",
                "parameters": {
                    "INPUT": "/vsicurl/http://127.0.0.1:9/canary.geojson",
                    "OUTPUT": "\\\\127.0.0.1\\share\\canary.gpkg",
                },
            },
            True,
        ),
        (
            "execute_processing_batch",
            {
                "algorithm": "native:buffer",
                "parameters_list": [
                    {"INPUT": "lyr", "OUTPUT": "memory:"},
                    {"INPUT": "lyr", "OUTPUT": "\\\\127.0.0.1\\share\\out.gpkg"},
                ],
            },
            True,
        ),
        (
            "execute_processing",
            {"algorithm": "native:buffer", "parameters": {"INPUT": "a", "OUTPUT": "memory:"}},
            False,
        ),
        ("ping", {"algorithm": "native:postgisexecutesql"}, False),
    ]
    for cmd_type, params, expected in batch_cases:
        assert wire.is_high_risk_processing_command(cmd_type, params) is expected
        assert client_protocol.is_high_risk_processing_command(cmd_type, params) is expected


# ---------------------------------------------------------------------------
# End-to-end: the real client against a server loop mirroring the plugin's
# ---------------------------------------------------------------------------


def _serve_once(listener, payload_sizes, ready):
    """Mimic the plugin's non-blocking accept/read/dispatch/write loop.

    Mirrors QgisMCPServer.process_server: non-blocking sockets throughout,
    responses queued through OutboundBuffer and drained across iterations. It is
    a stand-in, not the subject: these two tests check the real client's framing
    against a server that writes the way the plugin does. test_plugin_server.py
    is what drives the real QgisMCPServer.process_server.
    """
    import json
    import select

    clients = {}
    outbound = {}
    ready.set()
    replies_left = len(payload_sizes)
    sizes = list(payload_sizes)
    deadline = time.monotonic() + 30

    while time.monotonic() < deadline:
        # Drain pending writes first, exactly as _flush_outbound does.
        for sock in list(outbound):
            buf = outbound[sock]
            if buf.flush(sock):
                outbound.pop(sock, None)

        readable, _, _ = select.select([listener, *clients], [], [], 0.01)
        for sock in readable:
            if sock is listener:
                conn, _ = listener.accept()
                conn.setblocking(False)
                clients[conn] = b""
                continue
            try:
                data = sock.recv(RECV_CHUNK)
            except BlockingIOError:
                continue
            if not data:
                clients.pop(sock, None)
                continue
            buf = clients[sock] + data
            while len(buf) >= 4:
                msg_len = HEADER_STRUCT.unpack(buf[:4])[0]
                if len(buf) < 4 + msg_len:
                    break
                json.loads(buf[4 : 4 + msg_len].decode("utf-8"))
                buf = buf[4 + msg_len :]
                body = json.dumps(
                    {"status": "success", "result": {"blob": "A" * sizes.pop(0)}}
                ).encode("utf-8")
                out = outbound.setdefault(sock, OutboundBuffer())
                out.append(frame(body))
                out.flush(sock)
                replies_left -= 1
            clients[sock] = buf

        if replies_left == 0 and not any(b.pending for b in outbound.values()):
            break

    for sock in clients:
        sock.close()


RECV_CHUNK = 65536


def test_large_response_survives_non_blocking_socket():
    """An 8 MB response must arrive intact through a non-blocking server socket.

    This is the regression the fix exists for: ``sendall`` on a non-blocking
    socket raises BlockingIOError partway through a payload this size, leaving a
    truncated frame and a client whose framing never recovers.
    """
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(5)
    listener.setblocking(False)
    port = listener.getsockname()[1]

    blob_size = 8 * 1024 * 1024
    ready = threading.Event()
    thread = threading.Thread(target=_serve_once, args=(listener, [blob_size], ready), daemon=True)
    thread.start()
    ready.wait(5)

    client = QgisMCPClient(host="127.0.0.1", port=port)
    try:
        assert client.connect(), "client failed to connect"
        response = client.send_command("ping", timeout=30)
        assert response["status"] == "success"
        assert len(response["result"]["blob"]) == blob_size
    finally:
        client.disconnect()
        thread.join(timeout=5)
        listener.close()


def test_framing_stays_aligned_across_successive_large_responses():
    """Consecutive big frames must not bleed into each other.

    A partial write that is dropped rather than re-queued desyncs every
    subsequent message, so the second response is the one that exposes it.
    """
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(5)
    listener.setblocking(False)
    port = listener.getsockname()[1]

    sizes = [3 * 1024 * 1024, 2 * 1024 * 1024, 1024]
    ready = threading.Event()
    thread = threading.Thread(target=_serve_once, args=(listener, sizes, ready), daemon=True)
    thread.start()
    ready.wait(5)

    client = QgisMCPClient(host="127.0.0.1", port=port)
    try:
        assert client.connect()
        for expected in sizes:
            response = client.send_command("ping", timeout=30)
            assert response["status"] == "success"
            assert len(response["result"]["blob"]) == expected
    finally:
        client.disconnect()
        thread.join(timeout=5)
        listener.close()


def test_zip_strict_matches_builtin_behaviour():
    assert list(wire.zip_strict([1, 2], "ab")) == [(1, "a"), (2, "b")]


def test_zip_strict_rejects_length_mismatch():
    """Mirrors zip(strict=True): silently truncating is the bug it prevents."""
    with pytest.raises(ValueError):
        list(wire.zip_strict([1, 2, 3], "ab"))
