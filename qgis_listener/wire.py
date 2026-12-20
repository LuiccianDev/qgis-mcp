"""Stdlib-only wire helpers for the plugin's socket server.

Deliberately free of ``qgis`` imports so the framing logic can be unit-tested
outside QGIS - the plugin-side mirror of ``qgis_mcp.protocol`` on the client
side. Must stay importable on Python 3.9 (QGIS 3.28 ships it).
"""

from __future__ import annotations

import errno
import html
import re
import struct
from collections import deque
from urllib.parse import unquote

HEADER_STRUCT = struct.Struct(">I")  # 4-byte big-endian uint32 length prefix
RECV_CHUNK_SIZE = 65536
MAX_MESSAGE_SIZE = 10 * 1024 * 1024  # 10 MB - inbound frame/buffer limit

# Bounded batch execution & per-tick socket drain budgets (mirrors qgis_mcp.protocol).
MAX_BATCH_COMMANDS = 100
BATCH_TIME_BUDGET = 55.0
MAX_FRAMES_PER_TICK = 16
TICK_TIME_BUDGET = 0.05

# Cap on bytes queued for one client that has stopped reading. Renders and
# screenshots are base64 and can legitimately reach several MB, so this sits
# well above a single large response but still bounds a stalled peer.
# Per client: MAX_CLIENTS (10) stalled peers would hold 640 MB in the worst
# case, which is why the connection count is capped too.
MAX_OUTBOUND_BYTES = 64 * 1024 * 1024  # 64 MB
MAX_RESPONSE_SIZE = MAX_OUTBOUND_BYTES  # 64 MB - shared outbound/inbound response limit

# Commands refused inside a `batch`. Mirrors qgis_mcp.protocol's frozenset of
# the same name; tests assert the two stay identical. Enforced here (plugin
# side) as well as in the MCP server so a direct socket client cannot slip a
# destructive command past the confirmation flow by wrapping it in a batch.
# `batch` itself is listed: nesting is refused, so no depth to bound.
BATCH_BLOCKED_COMMANDS = frozenset(
    {
        "batch",
        "execute_code",
        "remove_layer",
        "delete_features",
        "delete_field",
        "remove_layout",
        "remove_layout_item",
        "restore_checkpoint",
        "load_project",
        "create_new_project",
        "save_project",
        "export_layer",
        "export_session",
        "set_setting",
        "reload_plugin",
        "rollback_edits",
        "add_layer_from_connection",
        "create_postgresql_connection",
        "execute_connection_sql",
        "import_layer_to_connection",
        "run_model",
        "create_processing_model",
    }
)

# High-risk Processing algorithm classifier (mirrors qgis_mcp.protocol).
HIGH_RISK_ALGORITHM_SUBSTRINGS = frozenset(
    {
        "executesql",
        "executeandloadsql",
        "importintopostgis",
        "importintospatialite",
        "exporttopostgresql",
        "db.execute",
        "db.select",
    }
)
HIGH_RISK_ALGORITHMS = frozenset({"native:filedownloader"})
SAFE_PROVIDER_PREFIXES = frozenset({"native:", "qgis:", "3d:"})
PROCESSING_BATCH_INSPECTED_COMMANDS = frozenset(
    {
        "execute_processing",
        "start_processing_job",
        "execute_processing_batch",
    }
)

_MAX_UNQUOTE_PASSES = 5
_AUTHCFG_RE = re.compile(r"(?:^|[^a-z0-9_])authcfg\s*=", re.IGNORECASE)
_URI_SCHEME_RE = re.compile(r"(?:^|[^a-z0-9+.-])([a-z][a-z0-9+.-]*)://", re.IGNORECASE)
_REMOTE_VSI_RE = re.compile(
    r"/vsi(?:curl|s3|gs|az|adls|oss|swift|hdfs|webhdfs)(?:_streaming)?(?:/|\?|$)",
    re.IGNORECASE,
)
_REMOTE_DRIVER_PREFIX_RE = re.compile(
    r"^\s*(?:pg|postgres|postgresql|wfs|wms|wcs|oci|mysql|mssql|oapif|esrijson|eeda|ngw|stacit|stacta|http|https|ftp)\s*:",
    re.IGNORECASE,
)


def _iter_unquoted(value: str):
    """Yield *value* and up to ``_MAX_UNQUOTE_PASSES`` percent/entity-decoded forms."""
    current = value
    yield current
    for _ in range(_MAX_UNQUOTE_PASSES):
        decoded = html.unescape(unquote(current))
        if decoded == current:
            break
        current = decoded
        yield current


def _unsafe_parameter_string_reason(value: str) -> str | None:
    """Return a reason string if *value* embeds remote VSI, UNC, URI, XML, or authcfg."""
    if "\x00" in value:
        return "parameter contains null byte"
    for candidate in _iter_unquoted(value):
        stripped = candidate.strip()
        if _AUTHCFG_RE.search(candidate):
            return "parameter must not inject authcfg provider parameters"
        if stripped.startswith("<"):
            return "inline XML definitions are not allowed"
        if stripped.startswith(("\\\\", "//")):
            return "UNC or network share paths are not allowed"
        for scheme in _URI_SCHEME_RE.findall(candidate):
            if scheme.lower() != "file":
                return f"remote URI scheme '{scheme}://' is not allowed"
        if _REMOTE_VSI_RE.search(candidate):
            return "remote VSI virtual filesystem paths are not allowed"
        if _REMOTE_DRIVER_PREFIX_RE.match(candidate):
            return "remote GDAL/OGR driver prefixes are not allowed"
    return None


def find_unsafe_processing_parameter(parameters: object, allowed_values=()) -> str | None:
    """Recursively inspect nested strings in *parameters* and return the first violation reason."""
    if parameters is None:
        return None
    stack = [parameters]
    seen = set()
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            if item in allowed_values:
                continue
            reason = _unsafe_parameter_string_reason(item)
            if reason is not None:
                return reason
        elif isinstance(item, dict):
            obj_id = id(item)
            if obj_id in seen:
                continue
            seen.add(obj_id)
            stack.extend(item.values())
        elif isinstance(item, (list, tuple)):
            obj_id = id(item)
            if obj_id in seen:
                continue
            seen.add(obj_id)
            stack.extend(item)
    return None


def has_high_risk_parameters(parameters: object) -> bool:
    """Return True if *parameters* contains any remote VSI, UNC, URI, XML, or authcfg string."""
    return find_unsafe_processing_parameter(parameters) is not None


def is_high_risk_algorithm(algorithm: object, parameters: object = None) -> bool:
    """Return True if *algorithm* or *parameters* is high-risk or from an unlisted provider."""
    if not isinstance(algorithm, str):
        return False
    normalized = algorithm.strip().lower()
    if not normalized:
        return False
    if normalized in HIGH_RISK_ALGORITHMS:
        return True
    if any(sub in normalized for sub in HIGH_RISK_ALGORITHM_SUBSTRINGS):
        return True
    if not any(normalized.startswith(prefix) for prefix in SAFE_PROVIDER_PREFIXES):
        return True
    return has_high_risk_parameters(parameters)


def is_high_risk_processing_command(cmd_type: object, params: object) -> bool:
    """Return True if a batch entry invokes a high-risk Processing algorithm."""
    if cmd_type not in PROCESSING_BATCH_INSPECTED_COMMANDS:
        return False
    if not isinstance(params, dict):
        return False
    algorithm = params.get("algorithm")
    if cmd_type == "execute_processing_batch":
        params_list = params.get("parameters_list")
        if isinstance(params_list, list) and params_list:
            return any(is_high_risk_algorithm(algorithm, item) for item in params_list)
        return is_high_risk_algorithm(algorithm, None)
    return is_high_risk_algorithm(algorithm, params.get("parameters"))


# Commands left out of the session journal that export_session replays: the
# read-only ones (a test pins them to the MCP tools' readOnlyHint), plus the
# bookkeeping that makes no sense in a replay. `batch` is out because each
# command in it is journaled on its own; start_processing_job is journaled
# when the job finishes, as the execute_processing call a replay can wait on.
UNRECORDED_COMMANDS = frozenset(
    {
        # read-only
        "diagnose",
        "evaluate_expression",
        "find_layer",
        "get_3d_screenshot",
        "get_active_layer",
        "get_algorithm_help",
        "get_bookmarks",
        "get_canvas_extent",
        "get_canvas_scale",
        "get_canvas_screenshot",
        "get_edit_status",
        "get_field_statistics",
        "get_layer_crs",
        "get_layer_extent",
        "get_layer_features",
        "get_layer_labeling",
        "get_layer_tree",
        "get_layers",
        "get_layout_info",
        "get_map_themes",
        "get_message_log",
        "get_plugin_info",
        "get_processing_job",
        "get_processing_providers",
        "get_project_info",
        "get_project_variables",
        "get_qgis_info",
        "get_raster_info",
        "get_selection",
        "get_setting",
        "get_unique_values",
        "identify_features",
        "list_checkpoints",
        "list_connection_tables",
        "list_connections",
        "list_layouts",
        "list_plugins",
        "list_processing_algorithms",
        "list_processing_models",
        "ping",
        "sample_raster_values",
        "transform_coordinates",
        "validate_expression",
        # bookkeeping
        "batch",
        "cancel_processing_job",
        "create_checkpoint",
        "export_session",
        "restore_checkpoint",
        "start_processing_job",
    }
)

# Errnos meaning "socket buffer full, try again later" rather than a real error.
_WOULD_BLOCK = frozenset({errno.EAGAIN, errno.EWOULDBLOCK})


class OutboundOverflow(Exception):
    """Raised when a client's unsent backlog exceeds ``MAX_OUTBOUND_BYTES``."""


def frame(payload: bytes) -> bytes:
    """Return *payload* prefixed with its 4-byte big-endian length header."""
    return HEADER_STRUCT.pack(len(payload)) + payload


def zip_strict(*iterables):
    """``zip(*iterables, strict=True)`` that also works on Python 3.9.

    The ``strict`` keyword landed in 3.10, and QGIS bundles 3.9 well past the
    plugin's 3.28 minimum. Calling it there raises "zip() takes no keyword
    arguments" at call time - an error CI never sees, because the test suite
    runs on a newer interpreter.

    Inputs are materialised so length can be compared up front; every call
    site here passes short, already-realised sequences.
    """
    columns = [list(it) for it in iterables]
    if len({len(c) for c in columns}) > 1:
        raise ValueError(
            "zip_strict() argument lengths differ: " + ", ".join(str(len(c)) for c in columns)
        )
    return zip(*columns)


class OutboundBuffer:
    """Bytes queued for one non-blocking client socket.

    ``socket.sendall`` cannot be used on a non-blocking socket: when the kernel
    send buffer fills mid-payload it raises ``BlockingIOError`` having already
    written an unknown prefix, leaving a half-written frame on the wire and a
    permanently desynced peer. This queues the remainder instead and drains it
    on later event-loop ticks.
    """

    def __init__(self, max_bytes: int = MAX_OUTBOUND_BYTES + HEADER_STRUCT.size) -> None:
        self._chunks: deque[memoryview] = deque()
        self._queued = 0
        self._max_bytes = max_bytes

    def __len__(self) -> int:
        return self._queued

    @property
    def pending(self) -> bool:
        """True when bytes are still waiting to be written."""
        return self._queued > 0

    def append(self, data: bytes) -> None:
        """Queue *data* without copying, raising :class:`OutboundOverflow` past the cap."""
        size = len(data)
        if self._queued + size > self._max_bytes:
            raise OutboundOverflow(
                f"outbound backlog would exceed {self._max_bytes} bytes "
                f"({self._queued} queued, {size} more) - client is not reading"
            )
        if size:
            self._chunks.append(memoryview(data))
            self._queued += size

    def append_frame(self, payload: bytes) -> None:
        """Queue a 4-byte length header and *payload* without copying *payload*."""
        payload_len = len(payload)
        total = HEADER_STRUCT.size + payload_len
        if self._queued + total > self._max_bytes:
            raise OutboundOverflow(
                f"outbound backlog would exceed {self._max_bytes} bytes "
                f"({self._queued} queued, {total} more) - client is not reading"
            )
        self._chunks.append(memoryview(HEADER_STRUCT.pack(payload_len)))
        if payload_len:
            self._chunks.append(memoryview(payload))
        self._queued += total

    def flush(self, sock) -> bool:
        """Write as much as the socket accepts. True when fully drained.

        Partial writes and would-block conditions leave the remainder queued
        for the next call. Real socket errors propagate.
        """
        while self._chunks:
            chunk = self._chunks[0]
            try:
                sent = sock.send(chunk)
            except BlockingIOError:
                sent = 0
            except OSError as exc:
                if exc.errno not in _WOULD_BLOCK:
                    raise
                sent = 0
            if sent <= 0:
                return False
            if sent >= len(chunk):
                self._queued -= len(chunk)
                self._chunks.popleft()
            else:
                self._queued -= sent
                self._chunks[0] = chunk[sent:]
        return True
