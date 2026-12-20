"""Wire-protocol constants and auth shared by client and server.

Stdlib-only - the client must stay importable in environments without the
``mcp`` package (e.g. gis_utils' qgis_bridge connecting from a plain
conda env).
"""

import html
import importlib.metadata
import pathlib
import re
import struct
from urllib.parse import unquote

from .token_store import TokenFileError, read_token  # noqa: F401 - re-exported for callers

# ---------------------------------------------------------------------------
# Protocol constants - single source of truth for defaults across all modules
# ---------------------------------------------------------------------------

DEFAULT_HOST = "localhost"
DEFAULT_PORT = 9878
TIMEOUT_DEFAULT = 30  # seconds - most tool commands
TIMEOUT_LONG = 60  # seconds - execute_processing, render_map, execute_code, batch
RECV_CHUNK_SIZE = 65536  # bytes per recv/recv_into call
MAX_MESSAGE_SIZE = 10 * 1024 * 1024  # 10 MB - plugin-side inbound request limit
MAX_RESPONSE_SIZE = 64 * 1024 * 1024  # 64 MB - shared outbound/inbound response limit
HEADER_STRUCT = struct.Struct(">I")  # 4-byte big-endian uint32 length prefix

# Bounded batch execution & per-tick socket drain budgets (mirrored in qgis_listener/wire.py).
MAX_BATCH_COMMANDS = 100  # max commands per batch call
BATCH_TIME_BUDGET = (
    55.0  # seconds - below TIMEOUT_LONG (60s) so plugin returns partial results first
)
MAX_FRAMES_PER_TICK = 16  # max framed requests dispatched per event-loop tick across clients
TICK_TIME_BUDGET = 0.05  # seconds (50ms) - wall-clock budget per tick before yielding to Qt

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

# High-risk Processing algorithm classifier (mirrored in qgis_listener/wire.py).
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


def _iter_unquoted(value):
    """Yield *value* and up to ``_MAX_UNQUOTE_PASSES`` percent/entity-decoded forms."""
    current = value
    yield current
    for _ in range(_MAX_UNQUOTE_PASSES):
        decoded = html.unescape(unquote(current))
        if decoded == current:
            break
        current = decoded
        yield current


def _unsafe_parameter_string_reason(value):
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


def find_unsafe_processing_parameter(parameters, allowed_values=()):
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


def has_high_risk_parameters(parameters):
    """Return True if *parameters* contains any remote VSI, UNC, URI, XML, or authcfg string."""
    return find_unsafe_processing_parameter(parameters) is not None


def is_high_risk_algorithm(algorithm, parameters=None):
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


def is_high_risk_processing_command(cmd_type, params):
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


# Commands safe to retry after a post-send disconnect. Pinned by tests to the
# MCP tools' ``readOnlyHint=True`` annotations and to the read-only subset of
# ``qgis_listener/wire.py``'s ``UNRECORDED_COMMANDS``.
RETRYABLE_READ_ONLY_COMMANDS = frozenset(
    {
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
    }
)


class CommandTimeout(ConnectionError):
    """The command reached QGIS but the client gave up waiting for its response.

    A ``ConnectionError`` so every existing reconnect path still fires, but its
    own type because the two halves mean different things to a caller: failing
    to reach QGIS leaves nothing behind, while abandoning a response leaves the
    command running in QGIS. Retrying the second kind runs it twice.
    """


class ProtocolError(Exception):
    """Base class for non-retryable wire/protocol errors in the socket client.

    Deliberately does not inherit from ``ConnectionError`` or ``OSError`` so
    transport retry loops never re-execute commands on serialization bugs,
    oversized payloads, or corrupt framing.

    ``reset_connection`` is ``True`` when the error occurred after bytes were
    exchanged on the stream and unread/corrupt data may remain, signaling that
    the socket must be closed and invalidated.
    """

    def __init__(self, message, *, reset_connection=False):
        super().__init__(message)
        self.reset_connection = reset_connection


class SerializationError(ProtocolError):
    """Local JSON serialization failed before any bytes were written to the socket."""

    def __init__(self, message):
        super().__init__(message, reset_connection=False)


class PayloadTooLargeError(ProtocolError):
    """A request exceeded ``MAX_MESSAGE_SIZE`` or a response exceeded ``MAX_RESPONSE_SIZE``."""


class FramingError(ProtocolError):
    """Inbound response bytes could not be decoded as a valid framed JSON message."""

    def __init__(self, message):
        super().__init__(message, reset_connection=True)


class PostSendConnectionError(ConnectionError):
    """The socket disconnected or failed framing after request bytes were sent.

    A ``ConnectionError`` so existing reconnect/invalidation paths still fire,
    but distinct from pre-send connect/write failures because QGIS may have
    already received and executed the command. Callers may only retry this for
    allowlisted read-only commands.
    """


def get_auth_token():
    """Return the shared-secret socket token, or ``None`` when auth is disabled.

    Read from the shared token file the plugin's Configurator writes, falling
    back to the ``QGIS_MCP_TOKEN`` environment variable, which takes precedence
    when set. When neither is present authentication is off and behaviour is
    unchanged - the plugin accepts any command (the historical default). When a
    token exists, the client attaches it to every command and the plugin rejects
    commands that don't present a matching one.

    Resolved per command, not at import: the plugin reads the file on every
    command too, so rotating or revoking the token takes effect on the next
    call without restarting either half.
    """
    return read_token()


# Cap what goes on the wire and in front of a QGIS user: the plugin treats this
# as untrusted input, and no real version string is anywhere near this long.
MAX_VERSION_LENGTH = 32

_client_version = None


def get_client_version():
    """The qgis-mcp version this MCP server reports to the plugin.

    Read from the installed distribution metadata, which is what
    ``enrich_diagnose`` compares against the plugin's ``metadata.txt``. Running
    from a source checkout therefore reports the version recorded when the
    checkout was last installed, not what the working tree currently says - a
    stale record is a real mismatch, and the ``fix`` in the diagnose output says
    how to re-record it.

    Resolved once: it cannot change while the process lives, and this is on the
    path of every single command.
    """
    global _client_version
    if _client_version is None:
        for dist_name in ("luiccian-qgis-mcp", "qgis-mcp"):
            try:
                _client_version = importlib.metadata.version(dist_name)
                break
            except importlib.metadata.PackageNotFoundError:
                continue
        else:
            _client_version = "unknown"
    return _client_version[:MAX_VERSION_LENGTH]


# How this MCP server was launched. Announced to the plugin so it can name the
# command that updates *this* install: `uv cache clean` and `uv sync` are not
# interchangeable, and only this side can tell the two apart.
INSTALL_UVX = "uvx"
INSTALL_SOURCE = "source"

# The checkout path travels with INSTALL_SOURCE and ends up in the QGIS log and
# the configurator, so it is capped like the version string.
MAX_PATH_LENGTH = 160

_install_info = None


def get_install_info():
    """``(kind, root)``: how this MCP server was installed, and from where.

    ``root`` is the checkout path for ``INSTALL_SOURCE`` and ``None`` for
    ``INSTALL_UVX``. A source checkout has a pyproject.toml two levels above
    this module; a uvx install lives in an ephemeral environment that does not.

    Only the *kind* crosses the socket, never a ready-made command string: the
    plugin shows the command to the user as something to run, so it builds it
    from its own literals rather than trusting text from a peer.

    Lives here rather than in ``helpers`` because the client sends this on every
    command and must stay importable without ``mcp``. Resolved once: it cannot
    change while the process lives.
    """
    global _install_info
    if _install_info is None:
        repo_root = pathlib.Path(__file__).resolve().parents[2]
        if (repo_root / "pyproject.toml").is_file():
            _install_info = (INSTALL_SOURCE, str(repo_root)[:MAX_PATH_LENGTH])
        else:
            _install_info = (INSTALL_UVX, None)
    return _install_info


def get_update_command():
    """The command that updates *this* MCP server install, for local reporting.

    Used by ``enrich_diagnose``, which runs on this side of the socket, so the
    string is safe to build here. The plugin has its own copy of these templates
    for the same reason in reverse.
    """
    kind, root = get_install_info()
    if kind == INSTALL_SOURCE:
        # Deliberately no `git pull`: the mismatch is a stale *recorded* version
        # in the venv, not out-of-date source, and touching someone's working
        # tree is not this tool's business. `uv sync` re-records it.
        return f'uv --directory "{root}" sync'
    # uvx caches the built package per source URL, and the configured URL points
    # at a branch archive, so nothing re-downloads until the cache is dropped.
    return "uv cache clean luiccian-qgis-mcp"
