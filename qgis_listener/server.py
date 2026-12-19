"""The socket server that carries commands into QGIS.

Owns the listening socket, the length-prefixed framing, the optional shared-secret
auth gate and command dispatch. The commands themselves are the mixins in
:mod:`qgis_listener.handlers`; nothing in this module knows what any of them do.

Non-blocking sockets driven by Qt ``QSocketNotifier`` readiness events inside
QGIS's own event loop (falling back to a ``QTimer`` if notifiers are
unavailable): no thread touches the PyQGIS API, which is not thread-safe.
"""

import contextlib
import inspect
import itertools
import json
import math
import re
import secrets
import shutil
import socket
import sys
import time
import traceback
from collections import deque
from typing import ClassVar

from qgis.core import QgsApplication, QgsMessageLog, QgsProject
from qgis.PyQt import QtCore as _QtCore
from qgis.PyQt.QtCore import QCoreApplication, QObject, QTimer

from .compat import MSG_CRITICAL, MSG_INFO, MSG_WARNING, SOCKET_READ, SOCKET_WRITE
from .constants import (
    ADDR_IN_USE,
    DEFAULT_HOST,
    DEFAULT_PORT,
    LOG_TAG,
    MAX_PATH_LENGTH,
    MAX_VERSION_LENGTH,
    plugin_version,
)
from .credentials import suppress_credentials
from .errors import CommandError
from .handlers import (
    CanvasHandlers,
    ConnectionHandlers,
    FeatureHandlers,
    HandlerBase,
    LayerHandlers,
    LayoutHandlers,
    ProcessingHandlers,
    ProjectHandlers,
    SessionHandlers,
    StyleHandlers,
    SystemHandlers,
)
from .registry import COMMANDS, command
from .token_store import TokenFileError, read_token
from .wire import (
    BATCH_BLOCKED_COMMANDS,
    BATCH_TIME_BUDGET,
    HEADER_STRUCT,
    MAX_BATCH_COMMANDS,
    MAX_FRAMES_PER_TICK,
    MAX_MESSAGE_SIZE,
    MAX_RESPONSE_SIZE,
    RECV_CHUNK_SIZE,
    TICK_TIME_BUDGET,
    UNRECORDED_COMMANDS,
    OutboundBuffer,
    OutboundOverflow,
    frame,
    is_high_risk_processing_command,
)

QSocketNotifier = getattr(_QtCore, "QSocketNotifier", None)
POLL_INTERVAL_MS = 25

# Returned by execute_command on a rejected token, and matched in
# process_server, which is where the client socket is in scope to count
# failures against it.
AUTH_FAILED_MESSAGE = "Authentication failed: missing or invalid token"


def _reject_non_finite_json(token):
    """Reject non-standard JSON constants (NaN, Infinity, -Infinity) on inbound requests."""
    raise ValueError(f"Non-finite JSON constant is not allowed: {token}")


def _json_safe(value):
    """Replace non-finite floats with None so responses stay valid JSON.

    ``json.dumps`` emits bare ``NaN``/``Infinity`` tokens, which are not valid
    JSON and are rejected by strict parsers. Empty layers (extent of a layer
    with no features) and raster stats with no data both produce them.

    Uses copy-on-write traversal so clean ``dict``/``list``/``tuple`` subtrees
    are reused without cloning.
    """
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        out = None
        for k, v in value.items():
            safe_v = _json_safe(v)
            if out is not None:
                out[k] = safe_v
            elif safe_v is not v:
                out = dict(value)
                out[k] = safe_v
        return value if out is None else out
    if isinstance(value, (list, tuple)):
        out = None
        for i, v in enumerate(value):
            safe_v = _json_safe(v)
            if out is not None:
                out[i] = safe_v
            elif safe_v is not v:
                out = list(value)
                out[i] = safe_v
        return value if out is None else out
    return value


def address_family(host):
    """AF_INET6 for an IPv6 literal such as "::1", AF_INET otherwise."""
    return socket.AF_INET6 if ":" in str(host) else socket.AF_INET


class QgisMCPServer(
    SystemHandlers,
    ProjectHandlers,
    LayerHandlers,
    FeatureHandlers,
    StyleHandlers,
    CanvasHandlers,
    ProcessingHandlers,
    LayoutHandlers,
    ConnectionHandlers,
    SessionHandlers,
    HandlerBase,
    QObject,
):
    """Socket server: accepts commands, dispatches them, frames the replies.

    The handler mixins contribute the commands; ``base`` (``HandlerBase``) is
    last so the domain mixins can override nothing of QObject's by accident.
    """

    LOG_TAG: ClassVar[str] = LOG_TAG

    MAX_CLIENTS: ClassVar[int] = 10

    # Cap accepted/rejected sockets per tick so a flood at MAX_CLIENTS cannot
    # starve the Qt event loop.
    MAX_ACCEPTS_PER_TICK: ClassVar[int] = 16

    # A client that keeps announcing new version strings must not grow this set
    # without bound, nor produce a warning per string.
    MAX_TRACKED_VERSIONS: ClassVar[int] = 10

    # Consecutive rejected tokens tolerated on one connection before it is
    # dropped, so a guessing peer has to pay for a new connection each time.
    MAX_AUTH_FAILURES: ClassVar[int] = 5

    # Commands kept for export_session; the oldest are dropped past either limit.
    MAX_JOURNAL: ClassVar[int] = 1000
    MAX_JOURNAL_BYTES: ClassVar[int] = 32 * 1024 * 1024  # 32 MiB

    # Bounded batch execution & per-tick socket drain budgets.
    MAX_BATCH_COMMANDS: ClassVar[int] = MAX_BATCH_COMMANDS
    BATCH_TIME_BUDGET: ClassVar[float] = BATCH_TIME_BUDGET
    MAX_FRAMES_PER_TICK: ClassVar[int] = MAX_FRAMES_PER_TICK
    TICK_TIME_BUDGET: ClassVar[float] = TICK_TIME_BUDGET
    _BATCH_PUMP_INTERVAL: ClassVar[float] = 0.05  # seconds, matches _ResponsiveFeedback

    def __init__(
        self,
        host=DEFAULT_HOST,
        port=DEFAULT_PORT,
        iface=None,
        on_clients_changed=None,
    ):
        super().__init__()
        self.host = host
        self.port = port
        self.iface = iface
        self.on_clients_changed = on_clients_changed
        # Versions announced by connected MCP servers this session. Reported by
        # `diagnose`, by the configurator dialog, and by one log line per new
        # version - never by the message bar, which is reserved for things the
        # user just did.
        self.client_versions = set()
        # version -> the update command that client announced for itself. Only
        # the client knows whether it was launched by uvx or from a checkout, so
        # this is the only way the plugin can name the right command.
        self.client_fixes = {}
        # cmd_type -> (inspect.Signature, accepted names), filled on first use
        self._signatures = {}
        self.running = False
        self._stopped = False
        self.socket = None
        # Per client: the bytes received so far that do not yet form a whole
        # frame. A bytearray so _read_frames can extend it in place.
        self.clients: dict[socket.socket, bytearray] = {}
        # Unsent response bytes per client. Sockets are non-blocking, so a large
        # response may not fit the kernel buffer in one call; the remainder is
        # queued here and drained when the socket becomes writable.
        self.outbound: dict[socket.socket, OutboundBuffer] = {}
        # Consecutive auth failures per client, reset by any accepted command.
        self._auth_failures: dict[socket.socket, int] = {}
        self.timer = None
        self._outbound_timer = None
        self._use_notifiers = False
        self._listen_notifier = None
        self._read_notifiers: dict[socket.socket, object] = {}
        self._write_notifiers: dict[socket.socket, object] = {}
        self._deferred_io = False
        self._drain_scheduled = False
        self._message_log = deque(maxlen=1000)
        self.start_error = None  # why start() failed, for the UI to report
        # Guards against re-entrant dispatch. Long handlers (render_map, and
        # processing via its feedback hook) pump the Qt event loop so the GUI
        # stays responsive, which can re-fire socket callbacks or timers. Without
        # the guard a second client's command could execute *inside* the first
        # one's handler, interleaving edit sessions and project state.
        self._in_dispatch = False
        # Background processing jobs by id (ProcessingHandlers).
        self._jobs = {}
        self._job_ids = itertools.count(1)
        # Every command that changed something, for export_session (_record).
        self._journal = deque()
        self._journal_bytes = 0
        self._journal_seq = itertools.count(1)
        self._journal_truncated = False
        # Project snapshots by id (SessionHandlers), written under one temp dir.
        self._checkpoints = {}
        self._checkpoint_ids = itertools.count(1)
        self._checkpoint_dir = None
        # Timed-out render jobs kept alive until their finished signal fires.
        self._cancelled_renders = set()

    def _notify_clients_changed(self):
        """Report the active client count to the UI (badge on the toolbar icon)."""
        if self.on_clients_changed:
            with contextlib.suppress(Exception):
                self.on_clients_changed(len(self.clients))

    # The update command per install kind, built here rather than accepted from
    # the peer: it is shown to the user as something to run, and a client is not
    # trusted to author that text. The client announces only which kind it is.
    _FIX_COMMANDS: ClassVar[dict] = {
        "uvx": "uv cache clean luiccian-qgis-mcp",
        "source": 'uv --directory "{root}" sync',
    }
    # A path is all that is ever interpolated, so anything that could end the
    # quoting, expand variables/history, or chain a second command disqualifies it.
    _PATH_REJECTED: ClassVar[frozenset] = frozenset("\"'`$;&|<>%!^\n\r")

    @staticmethod
    def _clean_announced(raw, limit):
        """Trim a peer-supplied string to one safe, bounded line, or ''.

        Everything announced by a client is shown to the user, so it is treated
        as untrusted: newlines would let a peer forge extra lines in a message
        bar, and an unbounded string would fill it.
        """
        if not isinstance(raw, str):
            return ""
        return " ".join(raw.split())[:limit]

    def _fix_command(self, kind, raw_root):
        """The update command for an announced install kind, or ''.

        Unknown kind, or a checkout path carrying anything shell-significant,
        yields no command at all: the UI then falls back to pointing at the
        configurator, which is worse advice than an exact command but is never
        attacker-authored.
        """
        template = self._FIX_COMMANDS.get(kind)
        if template is None:
            return ""
        if "{root}" not in template:
            return template
        if not isinstance(raw_root, str) or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_root):
            return ""
        root = self._clean_announced(raw_root, MAX_PATH_LENGTH)
        if not root or self._PATH_REJECTED & set(root) or root.endswith("\\"):
            return ""
        if sys.platform != "win32" and "\\" in root:
            return ""
        return template.format(root=root)

    def _record_client_version(self, raw, kind=None, raw_root=None):
        """Note the version an MCP server announced, and how to update it.

        Only ever called on an authenticated command: an unauthenticated peer
        must not be able to put strings in front of the user or grow this set.
        """
        version = self._clean_announced(raw, MAX_VERSION_LENGTH)
        if not version or version in self.client_versions:
            return
        if len(self.client_versions) >= self.MAX_TRACKED_VERSIONS:
            return
        self.client_versions.add(version)
        fix = self._fix_command(kind, raw_root)
        if fix:
            self.client_fixes[version] = fix

        # Once per new version, and to the log only - never the message bar.
        # Drift is otherwise invisible unless someone runs `diagnose` or opens
        # the configurator, but it is advisory, and a banner over the canvas for
        # something the user did not do is out of proportion to that.
        mine = plugin_version()
        if version == mine:
            QgsMessageLog.logMessage(f"MCP server {version} connected", self.LOG_TAG, MSG_INFO)
            return
        message = (
            f"MCP server {version} connected, but this plugin is {mine}. "
            "Not fatal: tools added since the older half was built will be "
            "missing or refused."
        )
        if fix:
            message += f" To match them, run: {fix} (then restart your MCP client)."
        QgsMessageLog.logMessage(message, self.LOG_TAG, MSG_WARNING)

    # "" is deliberately absent: binding it means INADDR_ANY, every interface.
    _LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

    def _check_start_auth(self):
        """Verify token readability and non-loopback auth policy before binding.

        Returns ``(ok, has_token)``; on failure sets ``self.start_error`` and logs.
        """
        is_loopback = str(self.host).lower() in self._LOOPBACK_HOSTS
        try:
            has_token = bool(read_token())
        except TokenFileError as e:
            self.start_error = str(e)
            QgsMessageLog.logMessage(self.start_error, self.LOG_TAG, MSG_CRITICAL)
            return False, False
        if not is_loopback and not has_token:
            self.start_error = (
                f"Refusing to bind {self.host}: a non-loopback address exposes "
                "arbitrary code execution to the network. Set a token with "
                "QGIS_MCP_TOKEN (in QGIS and in the MCP server), or generate one "
                "in the plugin's Configurator, to enable this, or bind localhost."
            )
            QgsMessageLog.logMessage(self.start_error, self.LOG_TAG, MSG_CRITICAL)
            return False, False
        return True, has_token

    def start(self):
        """Start the server"""
        self.running = True
        self._stopped = False
        self.start_error = None

        # Refuse to expose an unauthenticated execute_code endpoint beyond this
        # machine. On loopback the token is advisory (a same-user process can
        # read the environment anyway), but a non-loopback bind puts arbitrary
        # PyQGIS execution on the network, where anyone who can route to the
        # port gets it. That is not a default anyone should be able to reach by
        # accident, so it requires an explicit token.
        auth_ok, has_token = self._check_start_auth()
        if not auth_ok:
            self.running = False
            return False

        self.socket = socket.socket(address_family(self.host), socket.SOCK_STREAM)
        # SO_REUSEADDR does not mean the same thing on both platforms. On Windows
        # it lets a second socket bind a port another socket already holds, so two
        # QGIS windows on one user profile (which share the saved port in
        # QgsSettings) would BOTH report "server started" on 9878 and one of them
        # would silently swallow every connection - the wrong window answering with
        # no error anywhere. SO_EXCLUSIVEADDRUSE is the Windows way to ask for what
        # SO_REUSEADDR already gives us on Unix, and it still allows an immediate
        # rebind after stop, which is why SO_REUSEADDR was here to begin with.
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):  # Windows only
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)

        try:
            self.socket.bind((self.host, self.port))
            self.socket.listen(5)
            self.socket.setblocking(False)
            self._start_io()

            msg_log = QgsApplication.messageLog()
            # QGIS 4.x routes messages through messageReceivedWithFormat only;
            # messageReceived no longer fires.  Fall back for 3.x.
            if hasattr(msg_log, "messageReceivedWithFormat"):
                msg_log.messageReceivedWithFormat.connect(self._capture_message)
            else:
                msg_log.messageReceived.connect(self._capture_message)
            QgsMessageLog.logMessage(
                f"Luiccian QGIS MCP server started on {self.host}:{self.port}",
                self.LOG_TAG,
                MSG_INFO,
            )
            auth_on = has_token
            QgsMessageLog.logMessage(
                f"Token authentication {'ENABLED' if auth_on else 'disabled (open)'}",
                self.LOG_TAG,
                MSG_INFO if auth_on else MSG_WARNING,
            )
            return True
        except Exception as e:
            self.start_error = str(e)
            if isinstance(e, OSError) and e.errno in ADDR_IN_USE:
                self.start_error = (
                    f"Port {self.port} is already in use - another QGIS window or program "
                    "is on it. Pick a different port in the dropdown next to the MCP "
                    "toolbar button, or launch QGIS with QGIS_MCP_PORT set."
                )
            QgsMessageLog.logMessage(f"Failed to start server: {e!s}", self.LOG_TAG, MSG_CRITICAL)
            self.stop()
            return False

    def stop(self):
        """Stop the server"""
        self.running = False
        self._stopped = True

        jobs = getattr(self, "_jobs", None)
        if jobs:
            for job_id, job in list(jobs.items()):
                lease = job.pop("_cred_lease", None)
                if lease is not None:
                    lease.release()
                if job.get("state") == "running":
                    job["stopped"] = True
                    with contextlib.suppress(Exception):
                        job["task"].cancel()
                else:
                    jobs.pop(job_id, None)

        with contextlib.suppress(Exception):
            msg_log = QgsApplication.messageLog()
            if hasattr(msg_log, "messageReceivedWithFormat"):
                msg_log.messageReceivedWithFormat.disconnect(self._capture_message)
            else:
                msg_log.messageReceived.disconnect(self._capture_message)

        self._stop_io()

        if self.socket:
            self.socket.close()
        for client_sock in list(self.clients):
            with contextlib.suppress(Exception):
                client_sock.close()
        self.clients.clear()
        self.outbound.clear()
        self._auth_failures.clear()
        self._notify_clients_changed()
        if self._checkpoint_dir:
            shutil.rmtree(self._checkpoint_dir, ignore_errors=True)
            self._checkpoint_dir = None
            self._checkpoints.clear()

        self.socket = None
        QgsMessageLog.logMessage("Luiccian QGIS MCP server stopped", self.LOG_TAG, MSG_INFO)

    def _create_notifier(self, sock, event_type, callback, enabled=True):
        """Construct and wire a QSocketNotifier for *sock*, or raise."""
        if QSocketNotifier is None or event_type is None:
            raise RuntimeError("QSocketNotifier unavailable")
        fd = int(sock.fileno())
        if fd < 0:
            raise OSError("Cannot attach notifier to closed socket")
        notifier = QSocketNotifier(fd, event_type, self)
        try:
            notifier.setEnabled(enabled)
            notifier.activated.connect(callback)
        except Exception:
            self._detach_notifier(notifier)
            raise
        return notifier

    @staticmethod
    def _detach_notifier(notifier):
        """Disable and detach a QSocketNotifier before its socket is closed."""
        if notifier is None:
            return
        with contextlib.suppress(Exception):
            notifier.setEnabled(False)
        with contextlib.suppress(Exception):
            notifier.activated.disconnect()
        with contextlib.suppress(Exception):
            notifier.setParent(None)
        with contextlib.suppress(Exception):
            notifier.deleteLater()

    def _start_poll_timer(self):
        """Start the fallback polling timer when QSocketNotifier is unavailable."""
        if self.timer is None:
            self.timer = QTimer()
            self.timer.timeout.connect(self.process_server)
            self.timer.start(POLL_INTERVAL_MS)

    def _start_io(self):
        """Attach the listening socket notifier, falling back to a QTimer."""
        try:
            self._listen_notifier = self._create_notifier(
                self.socket, SOCKET_READ, self._on_accept_ready, enabled=True
            )
            self._use_notifiers = True
        except Exception:
            self._listen_notifier = None
            self._use_notifiers = False
            self._start_poll_timer()

    def _stop_io(self):
        """Stop timers and detach every notifier before closing any socket."""
        if self.timer is not None:
            self.timer.stop()
            self.timer = None
        if self._outbound_timer is not None:
            self._outbound_timer.stop()
            self._outbound_timer = None
        self._use_notifiers = False
        self._deferred_io = False
        self._drain_scheduled = False

        if self._listen_notifier is not None:
            self._detach_notifier(self._listen_notifier)
            self._listen_notifier = None
        for client_sock in list(set(self._read_notifiers) | set(self._write_notifiers)):
            self._detach_client_notifiers(client_sock)

    def _enable_poll_fallback(self):
        """Tear down active notifiers and switch to the fallback polling timer."""
        if self._outbound_timer is not None:
            self._outbound_timer.stop()
            self._outbound_timer = None
        self._use_notifiers = False
        if self._listen_notifier is not None:
            self._detach_notifier(self._listen_notifier)
            self._listen_notifier = None
        for client_sock in list(set(self._read_notifiers) | set(self._write_notifiers)):
            self._detach_client_notifiers(client_sock)
        if self.running:
            self._start_poll_timer()

    def _attach_client_notifiers(self, client_sock):
        """Attach Read (enabled) and Write (disabled) notifiers for a client."""
        read_n = None
        write_n = None
        try:
            read_n = self._create_notifier(
                client_sock,
                SOCKET_READ,
                lambda _fd=None, s=client_sock: self._on_client_readable(s),
                enabled=not self._in_dispatch,
            )
            write_n = self._create_notifier(
                client_sock,
                SOCKET_WRITE,
                lambda _fd=None, s=client_sock: self._on_client_writable(s),
                enabled=False,
            )
        except Exception:
            self._detach_notifier(read_n)
            self._detach_notifier(write_n)
            self._enable_poll_fallback()
            return
        self._read_notifiers[client_sock] = read_n
        self._write_notifiers[client_sock] = write_n

    def _detach_client_notifiers(self, client_sock):
        """Disable and remove both notifiers for *client_sock*."""
        self._detach_notifier(self._read_notifiers.pop(client_sock, None))
        self._detach_notifier(self._write_notifiers.pop(client_sock, None))

    def _set_write_notifier(self, client_sock, enabled):
        """Enable or disable a client's Write notifier."""
        notifier = self._write_notifiers.get(client_sock)
        if notifier is not None:
            notifier.setEnabled(bool(enabled))

    def _pause_notifiers(self):
        """Disable inbound notifiers while a handler is executing.

        Write notifiers stay active so queued outbound responses continue
        draining while a long handler pumps the Qt event loop.
        """
        if self._listen_notifier is not None:
            self._listen_notifier.setEnabled(False)
        for notifier in self._read_notifiers.values():
            notifier.setEnabled(False)

    def _resume_notifiers(self):
        """Re-enable notifiers according to current outbound state."""
        if not self.running:
            return
        if self._listen_notifier is not None:
            self._listen_notifier.setEnabled(True)
        for notifier in self._read_notifiers.values():
            notifier.setEnabled(True)
        for client_sock, notifier in self._write_notifiers.items():
            buf = self.outbound.get(client_sock)
            notifier.setEnabled(bool(buf is not None and buf.pending))

    def _schedule_deferred_drain(self):
        """Schedule a zero-delay drain on the Qt event loop if not already queued."""
        if self._drain_scheduled or not self.running:
            return
        self._drain_scheduled = True
        try:
            QTimer.singleShot(0, self._run_deferred_drain)
        except Exception:
            self._drain_scheduled = False

    def _run_deferred_drain(self):
        """Execute a deferred drain scheduled when I/O arrived during dispatch."""
        self._drain_scheduled = False
        self.process_server()

    def _sync_outbound_timer(self):
        """Keep a short safety timer running only while outbound bytes are queued."""
        if not self._use_notifiers or not self.running or not self.outbound:
            if self._outbound_timer is not None:
                self._outbound_timer.stop()
                self._outbound_timer = None
            return
        if self._outbound_timer is None:
            timer = QTimer()
            timer.timeout.connect(self._on_outbound_safety_tick)
            timer.start(POLL_INTERVAL_MS)
            self._outbound_timer = timer

    def _on_outbound_safety_tick(self):
        """Safety flush for platforms (Windows) where Write events are edge-triggered."""
        if not self.running:
            self._sync_outbound_timer()
            return
        self._flush_outbound()

    def _disconnect_client(self, client_sock, message="Client disconnected", level=MSG_INFO):
        """Close and remove a client socket."""
        self._detach_client_notifiers(client_sock)
        with contextlib.suppress(Exception):
            client_sock.close()
        self.clients.pop(client_sock, None)
        self.outbound.pop(client_sock, None)
        self._auth_failures.pop(client_sock, None)
        self._sync_outbound_timer()
        if self._listen_notifier is not None and self.running and not self._in_dispatch:
            self._listen_notifier.setEnabled(True)
        QgsMessageLog.logMessage(f"{message} ({len(self.clients)} active)", self.LOG_TAG, level)
        self._notify_clients_changed()

    def _send_response(self, client_sock, response):
        """Queue a length-prefixed JSON response and write what the socket takes.

        Never uses ``sendall``: these sockets are non-blocking, so a response
        larger than the kernel send buffer (base64 renders and screenshots
        routinely are) would raise ``BlockingIOError`` having already written a
        partial frame. The caller's framing would then be desynced for every
        subsequent message. Anything not accepted now stays queued and is
        flushed by :meth:`_flush_outbound` when the socket becomes writable.
        """
        try:
            try:
                payload = json.dumps(response, allow_nan=False, separators=(",", ":"))
            except ValueError as exc:
                if "Circular reference" in str(exc):
                    raise
                payload = json.dumps(_json_safe(response), allow_nan=False, separators=(",", ":"))
        except (TypeError, ValueError, RecursionError) as e:
            # A handler returned something json cannot encode. This runs outside
            # _dispatch's try, so letting it propagate would drop the connection
            # instead of answering. The fallback dict is always encodable.
            QgsMessageLog.logMessage(
                f"Response is not JSON serializable: {e!s}", self.LOG_TAG, MSG_CRITICAL
            )
            payload = json.dumps(
                {
                    "status": "error",
                    "message": f"Response is not JSON serializable: {e!s}",
                    "internal": True,
                },
                separators=(",", ":"),
            )
        resp_bytes = payload.encode("utf-8")
        if len(resp_bytes) > MAX_RESPONSE_SIZE:
            QgsMessageLog.logMessage(
                f"Response too large: {len(resp_bytes)} bytes (max {MAX_RESPONSE_SIZE})",
                self.LOG_TAG,
                MSG_WARNING,
            )
            payload = json.dumps(
                {
                    "status": "error",
                    "message": (
                        f"Response too large: {len(resp_bytes)} bytes "
                        f"(max {MAX_RESPONSE_SIZE} bytes)"
                    ),
                },
                separators=(",", ":"),
            )
            resp_bytes = payload.encode("utf-8")
        buf = self.outbound.setdefault(client_sock, OutboundBuffer())
        buf.append_frame(resp_bytes)
        if buf.flush(client_sock):
            # Fully written - drop the entry so the common case leaves nothing
            # pending and keeps the Write notifier disabled.
            self.outbound.pop(client_sock, None)
            self._set_write_notifier(client_sock, False)
        elif buf.pending:
            self._set_write_notifier(client_sock, True)
        self._sync_outbound_timer()

    def _flush_client_outbound(self, client_sock):
        """Drain queued outbound bytes for a single client socket."""
        buf = self.outbound.get(client_sock)
        if buf is None:
            self._set_write_notifier(client_sock, False)
            self._sync_outbound_timer()
            return
        try:
            if buf.flush(client_sock):
                self.outbound.pop(client_sock, None)
                self._set_write_notifier(client_sock, False)
                self._sync_outbound_timer()
        except Exception as e:
            self._disconnect_client(client_sock, f"Error writing to client: {e!s}", MSG_WARNING)

    def _flush_outbound(self):
        """Drain queued responses for every client with pending bytes."""
        for client_sock in list(self.outbound):
            self._flush_client_outbound(client_sock)

    def _read_frames(self, client_sock, data=b""):
        """Yield each complete message payload in this client's buffer.

        When *data* is empty, drains frames already buffered from an earlier
        tick without reading from the socket. Consumes through an offset and
        trims once, rather than reslicing the buffer per message: a 10 MB
        request arriving in 64 KB chunks would otherwise copy everything
        received so far on every chunk.
        """
        buf = self.clients[client_sock]
        if data:
            buf.extend(data)
        if len(buf) > MAX_MESSAGE_SIZE + HEADER_STRUCT.size:
            raise ValueError("Buffer exceeded 10 MB limit")
        start = 0
        try:
            while len(buf) - start >= HEADER_STRUCT.size:
                msg_len = HEADER_STRUCT.unpack_from(buf, start)[0]
                if msg_len > MAX_MESSAGE_SIZE:
                    raise ValueError(f"Message too large: {msg_len} bytes")
                body = start + HEADER_STRUCT.size
                msg_end = body + msg_len
                if len(buf) < msg_end:
                    break  # Incomplete message
                frame_bytes = bytes(buf[body:msg_end])
                # Advance before yielding so breaking out early (tick budget or
                # auth lockout) trims the yielded frame and never replays it.
                start = msg_end
                yield frame_bytes
        finally:
            del buf[:start]

    def _handle_request(self, client_sock, msg_bytes):
        """Dispatch one framed request and queue its response.

        Returns False when the client was disconnected and its remaining
        frames must not be processed.
        """
        try:
            request = json.loads(
                msg_bytes.decode("utf-8"),
                parse_constant=_reject_non_finite_json,
            )
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as e:
            QgsMessageLog.logMessage(f"Malformed request: {e!s}", self.LOG_TAG, MSG_WARNING)
            self._send_response(client_sock, {"status": "error", "message": f"Invalid JSON: {e!s}"})
            return True

        self._in_dispatch = True
        self._pause_notifiers()
        try:
            response = self.execute_command(request)
        finally:
            self._in_dispatch = False
            self._resume_notifiers()
            if self._deferred_io and self.running:
                self._deferred_io = False
                self._schedule_deferred_drain()

        if not self.running or client_sock not in self.clients:
            return False

        if response.get("message") == AUTH_FAILED_MESSAGE:
            failures = self._auth_failures.get(client_sock, 0) + 1
            self._auth_failures[client_sock] = failures
            if failures >= self.MAX_AUTH_FAILURES:
                self._disconnect_client(
                    client_sock, "Too many authentication failures", MSG_WARNING
                )
                return False
        else:
            self._auth_failures.pop(client_sock, None)
        self._send_response(client_sock, response)
        return True

    def _reject_excess_client(self, client_sock, address):
        """Send a best-effort capacity error frame and close an excess socket."""
        payload = frame(
            json.dumps(
                {
                    "status": "error",
                    "message": f"Server at maximum client capacity ({self.MAX_CLIENTS})",
                }
            ).encode("utf-8")
        )
        try:
            with contextlib.suppress(OSError):
                client_sock.setblocking(False)
                with contextlib.suppress(OSError):
                    client_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                client_sock.send(payload)
        finally:
            with contextlib.suppress(Exception):
                client_sock.close()
        QgsMessageLog.logMessage(
            f"Rejected client {address}: max clients ({self.MAX_CLIENTS}) reached",
            self.LOG_TAG,
            MSG_WARNING,
        )

    def _accept_clients(self):
        """Accept pending client connections, rejecting excess clients at MAX_CLIENTS."""
        if not self.socket:
            return
        for _ in range(self.MAX_ACCEPTS_PER_TICK):
            try:
                client_sock, address = self.socket.accept()
            except BlockingIOError:
                break
            except Exception as e:
                QgsMessageLog.logMessage(
                    f"Error accepting connection: {e!s}", self.LOG_TAG, MSG_WARNING
                )
                break
            if len(self.clients) >= self.MAX_CLIENTS:
                self._reject_excess_client(client_sock, address)
                continue
            client_sock.setblocking(False)
            with contextlib.suppress(OSError):
                client_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.clients[client_sock] = bytearray()
            if self._use_notifiers:
                self._attach_client_notifiers(client_sock)
            QgsMessageLog.logMessage(
                f"Connected to client: {address} ({len(self.clients)} active)",
                self.LOG_TAG,
                MSG_INFO,
            )
            self._notify_clients_changed()

    def _service_client_read(self, client_sock, max_frames=None, deadline=None):
        """Drain inbound frames from *client_sock* and handle socket errors.

        Returns ``(frames_dispatched, budget_hit)``.
        """
        try:
            return self._drain_client(client_sock, max_frames=max_frames, deadline=deadline)
        except BlockingIOError:
            return 0, False
        except OutboundOverflow as e:
            # The peer stopped reading while we kept producing. Nothing
            # can be delivered, so drop it rather than grow without bound.
            self._disconnect_client(client_sock, f"Client not reading: {e!s}", MSG_WARNING)
            return 0, False
        except Exception as e:
            self._disconnect_client(client_sock, f"Error with client: {e!s}", MSG_WARNING)
            return 0, False

    def _on_accept_ready(self, _fd=None):
        """QSocketNotifier Read callback for the listening socket."""
        if not self.running:
            return
        if self._in_dispatch:
            self._deferred_io = True
            return
        self._accept_clients()

    def _on_client_readable(self, client_sock, _fd=None):
        """QSocketNotifier Read callback for a connected client socket."""
        if not self.running or client_sock not in self.clients:
            return
        if self._in_dispatch:
            self._deferred_io = True
            return
        _, budget_hit = self._service_client_read(client_sock)
        if budget_hit and self._use_notifiers and self.running:
            self._schedule_deferred_drain()

    def _on_client_writable(self, client_sock, _fd=None):
        """QSocketNotifier Write callback for a connected client socket."""
        if not self.running or client_sock not in self.clients:
            return
        self._flush_client_outbound(client_sock)

    def _drain_clients_fairly(self):
        """Service connected clients round-robin within per-tick frame and time budgets.

        Returns True when work remains because MAX_FRAMES_PER_TICK or
        TICK_TIME_BUDGET was reached.
        """
        tick_deadline = time.monotonic() + self.TICK_TIME_BUDGET
        frames_dispatched = 0
        pending_clients = list(self.clients)
        while pending_clients and self.running:
            next_round = []
            for client_sock in pending_clients:
                if not self.running:
                    return False
                if client_sock not in self.clients:
                    continue
                if frames_dispatched >= self.MAX_FRAMES_PER_TICK or (
                    frames_dispatched > 0 and time.monotonic() >= tick_deadline
                ):
                    return True
                dispatched, has_more = self._service_client_read(
                    client_sock, max_frames=1, deadline=tick_deadline
                )
                frames_dispatched += dispatched
                if has_more and client_sock in self.clients:
                    next_round.append(client_sock)
            pending_clients = next_round
        return False

    def process_server(self):
        """Process server operations (called by fallback timer, deferred drain, or tests)."""
        if not self.running:
            return

        # A handler is on the stack and is pumping the event loop to keep the
        # GUI alive. Flush already-queued outbound responses, then defer inbound
        # work so a second command never executes inside the first.
        if self._in_dispatch:
            self._flush_outbound()
            self._deferred_io = True
            return

        try:
            # Drain any backlog first so a client that was mid-response gets the
            # rest of its frame before we take on more work.
            self._flush_outbound()
            self._accept_clients()

            budget_hit = self._drain_clients_fairly()
            if budget_hit and self._use_notifiers and self.running:
                self._schedule_deferred_drain()

        except Exception as e:
            QgsMessageLog.logMessage(f"Server error: {e!s}", self.LOG_TAG, MSG_CRITICAL)

    # Chunks read per client per tick: enough to take a multi-MB frame in one
    # tick, bounded so one chatty client cannot starve the event loop.
    MAX_READS_PER_TICK = 256

    def _dispatch_frames(self, client_sock, data, dispatched, max_frames, deadline):
        """Dispatch complete frames from *client_sock*'s buffer up to the tick budget.

        Returns ``(dispatched, stop_reason)`` where *stop_reason* is ``None``
        when all buffered frames were consumed, ``"budget"`` when *max_frames*
        or *deadline* was reached, or ``"disconnected"`` when the client closed.
        """
        for msg_bytes in self._read_frames(client_sock, data):
            if not self._handle_request(client_sock, msg_bytes):
                return dispatched, "disconnected"
            dispatched += 1
            if client_sock not in self.clients:
                return dispatched, "disconnected"
            if dispatched >= max_frames or time.monotonic() >= deadline:
                return dispatched, "budget"
        return dispatched, None

    def _drain_client(self, client_sock, max_frames=None, deadline=None):
        """Drain buffered frames first, then read up to MAX_READS_PER_TICK chunks.

        Returns ``(frames_dispatched, budget_hit)`` where *budget_hit* is True
        when draining stopped due to *max_frames*, *deadline*, or chunk cap
        rather than exhausting available data.
        """
        if max_frames is None:
            max_frames = self.MAX_FRAMES_PER_TICK
        if deadline is None:
            deadline = time.monotonic() + self.TICK_TIME_BUDGET
        dispatched = 0

        # Drain already-buffered frames before reading new chunks from the socket.
        if self.clients.get(client_sock):
            dispatched, stop = self._dispatch_frames(
                client_sock, b"", dispatched, max_frames, deadline
            )
            if stop is not None:
                return dispatched, stop == "budget"

        for _ in range(self.MAX_READS_PER_TICK):
            if dispatched > 0 and time.monotonic() >= deadline:
                return dispatched, True
            try:
                data = client_sock.recv(RECV_CHUNK_SIZE)
            except BlockingIOError:
                return dispatched, False
            if not data:
                self._disconnect_client(client_sock)
                return dispatched, False
            dispatched, stop = self._dispatch_frames(
                client_sock, data, dispatched, max_frames, deadline
            )
            if stop is not None:
                return dispatched, stop == "budget"
        return dispatched, True

    def execute_command(self, command):
        """Execute a command.

        Optional shared-secret auth gate: when QGIS_MCP_TOKEN is set in the
        plugin's environment, every command must carry a matching token or it
        is rejected before any handler runs. When unset, behaviour is unchanged
        (open) for backward compatibility. Dispatch itself lives in _dispatch
        so internal callers (e.g. batch) reuse it without re-authenticating.
        """
        # This runs on untrusted socket input before auth - never trust shape.
        if not isinstance(command, dict):
            return {"status": "error", "message": "Invalid command: expected an object"}

        try:
            expected_token = read_token() or ""
        except TokenFileError as e:
            QgsMessageLog.logMessage(str(e), self.LOG_TAG, MSG_WARNING)
            return {"status": "error", "message": str(e)}
        if not expected_token and str(self.host).lower() not in self._LOOPBACK_HOSTS:
            # start() only binds beyond loopback while a token exists; one revoked
            # since then must close the endpoint, not open execute_code to the network.
            QgsMessageLog.logMessage(
                "Rejected command: non-loopback server has no token", self.LOG_TAG, MSG_WARNING
            )
            return {
                "status": "error",
                "message": "Authentication token required: this server is bound beyond "
                "loopback and its token was revoked. Generate a token or restart on localhost.",
            }
        if expected_token:
            provided_token = str(command.get("token") or "")
            # Compare as bytes: secrets.compare_digest rejects non-ASCII str.
            if not secrets.compare_digest(
                provided_token.encode("utf-8"), expected_token.encode("utf-8")
            ):
                QgsMessageLog.logMessage(
                    "Rejected command with missing/invalid token", self.LOG_TAG, MSG_WARNING
                )
                return {
                    "status": "error",
                    "message": AUTH_FAILED_MESSAGE,
                }

        # Authenticated from here on, so the announced version can be trusted
        # enough to show the user. Absent on MCP servers older than 0.10.
        self._record_client_version(
            command.get("client_version"),
            command.get("client_install"),
            command.get("client_root"),
        )
        return self._dispatch(command)

    def _signature(self, cmd_type, handler):
        """Cached (signature, accepted names) of a handler, for validation.

        ``accepted`` is the handler's named parameters, or None when it has no
        ``**kwargs`` - ``bind()`` already rejects unknown names in that case.

        Cached because `batch` can dispatch many commands in one message and
        inspect.signature() is not free.
        """
        entry = self._signatures.get(cmd_type)
        if entry is None:
            signature = inspect.signature(handler)
            kinds = [p.kind for p in signature.parameters.values()]
            accepted = None
            if inspect.Parameter.VAR_KEYWORD in kinds:
                accepted = frozenset(
                    name
                    for name, p in signature.parameters.items()
                    if p.kind not in (p.VAR_KEYWORD, p.VAR_POSITIONAL)
                )
            entry = (signature, accepted)
            self._signatures[cmd_type] = entry
        return entry

    def _validate_handler_params(self, cmd_type, handler, params):
        """Return an error response dict if *params* do not bind cleanly, else None."""
        # Wrong parameters are the caller's mistake, not a plugin defect, so
        # check them against the signature before calling. Without this the
        # TypeError raised by the call itself lands in the generic handler
        # and dumps a CRITICAL traceback in the user's QGIS log for a missing arg.
        signature, accepted = self._signature(cmd_type, handler)
        try:
            signature.bind(**params)
        except TypeError as exc:
            message = f"{cmd_type}: {exc}"
            QgsMessageLog.logMessage(f"Bad parameters: {message}", self.LOG_TAG, MSG_WARNING)
            return {"status": "error", "message": message}

        # Almost every handler ends in **kwargs, so bind() accepts a misspelled
        # name and runs with the default. Name unknown keys explicitly instead.
        if accepted is not None:
            unknown = sorted(set(params) - accepted)
            if unknown:
                message = (
                    f"{cmd_type}: unexpected parameter(s) {', '.join(unknown)}. "
                    f"Accepted: {', '.join(sorted(accepted)) or 'none'}"
                )
                QgsMessageLog.logMessage(f"Bad parameters: {message}", self.LOG_TAG, MSG_WARNING)
                return {"status": "error", "message": message}
        return None

    def _dispatch(self, command):
        """Dispatch an already-authenticated command to its handler."""
        try:
            cmd_type = command.get("type")
            params = command.get("params", {})

            # Untrusted socket input: `type` may be any JSON value, so check it
            # is a string before the set lookup (an unhashable one would raise)
            # and only then resolve it. Membership in COMMANDS is what keeps
            # getattr from reaching non-handler attributes like `stop`.
            if not isinstance(cmd_type, str) or cmd_type not in COMMANDS:
                QgsMessageLog.logMessage(f"Unknown command: {cmd_type}", self.LOG_TAG, MSG_WARNING)
                return {"status": "error", "message": f"Unknown command type: {cmd_type}"}
            if not isinstance(params, dict):
                return {"status": "error", "message": "Invalid params: expected an object"}
            handler = getattr(self, cmd_type)
            bad_params = self._validate_handler_params(cmd_type, handler, params)
            if bad_params is not None:
                return bad_params

            record = cmd_type not in UNRECORDED_COMMANDS
            if record:
                layers_before = set(QgsProject.instance().mapLayers())
                mark = self._journal[-1]["seq"] if self._journal else 0

            with suppress_credentials() as creds:
                try:
                    QgsMessageLog.logMessage(f"Executing: {cmd_type}", self.LOG_TAG, MSG_INFO)
                    result = handler(**params)
                    # execute_code reports a script that raised as a success.
                    if record and not (
                        isinstance(result, dict) and result.get("executed") is False
                    ):
                        # A background job that finished while this handler pumped
                        # the event loop journaled its own layers; they are not ours.
                        for entry in reversed(self._journal):
                            if entry["seq"] <= mark:
                                break
                            layers_before.update(lid for lid, _ in entry["creates"])
                        self._record(cmd_type, params, self._layers_added_since(layers_before))
                    return {"status": "success", "result": result}
                except CommandError as e:
                    # Expected failure the caller can act on - message only, no
                    # traceback: it would bury real defects in log noise.
                    message = creds.annotate_error(str(e))
                    QgsMessageLog.logMessage(
                        f"Error in {cmd_type}: {message}", self.LOG_TAG, MSG_WARNING
                    )
                    return {"status": "error", "message": message}
                except Exception as e:
                    # Anything else is a plugin defect (TypeError from a signature
                    # mismatch, AttributeError from a renamed PyQGIS method, ...).
                    # The message alone is useless for those, so log the traceback
                    # and flag the response so a client can tell them apart.
                    QgsMessageLog.logMessage(
                        f"Unhandled error in {cmd_type}: {e!r}\n{traceback.format_exc()}",
                        self.LOG_TAG,
                        MSG_CRITICAL,
                    )
                    return {"status": "error", "message": str(e), "internal": True}

        except Exception as e:
            QgsMessageLog.logMessage(
                f"Error executing command: {e!r}\n{traceback.format_exc()}",
                self.LOG_TAG,
                MSG_CRITICAL,
            )
            return {"status": "error", "message": str(e), "internal": True}

    _SENSITIVE_SETTING_KEY_RE = re.compile(
        r"password|passwd|pwd|secret|token|apikey|api_key|auth|credential",
        re.IGNORECASE,
    )

    @classmethod
    def _sanitize_journal_value(cls, value):
        """Recursively redact URI credentials inside journaled parameter values."""
        if isinstance(value, str):
            return cls._redact_uri(value)
        if isinstance(value, dict):
            return {k: cls._sanitize_journal_value(v) for k, v in value.items()}
        if isinstance(value, list):
            return [cls._sanitize_journal_value(v) for v in value]
        if isinstance(value, tuple):
            return tuple(cls._sanitize_journal_value(v) for v in value)
        return value

    @classmethod
    def _sanitize_journal_params(cls, cmd_type, params):
        """Scrub credentials from *params* before storing them in the journal."""
        sanitized = cls._sanitize_journal_value(params)
        if cmd_type == "set_setting" and isinstance(sanitized, dict):
            key = sanitized.get("key")
            if (
                isinstance(key, str)
                and "value" in sanitized
                and cls._SENSITIVE_SETTING_KEY_RE.search(key)
            ):
                sanitized["value"] = "***"
        return sanitized

    @staticmethod
    def _estimate_journal_bytes(value):
        """Approximate retained memory size in bytes for a journal payload."""
        total = 0
        stack = [value]
        while stack:
            item = stack.pop()
            item_type = type(item)
            if item_type is str:
                total += 49 + len(item)
            elif item_type is dict:
                total += 232 + 24 * len(item)
                stack.extend(item.keys())
                stack.extend(item.values())
            elif item_type is list or item_type is tuple:
                total += 56 + 8 * len(item)
                stack.extend(item)
            elif item_type is int or item_type is float:
                total += 28
            elif item is None or item_type is bool:
                total += 16
            else:
                total += sys.getsizeof(item)
        return total

    def _record(self, cmd_type, params, creates=()):
        """Journal a command that succeeded, for export_session to replay.

        *creates* is the ``(layer id, name)`` of each layer it added: ids are
        generated anew on every run, so the replay maps them onto the ones it
        gets by name.
        """
        sanitized = self._sanitize_journal_params(cmd_type, params)
        creates_list = list(creates)
        entry_bytes = self._estimate_journal_bytes((cmd_type, sanitized, creates_list))
        seq = next(self._journal_seq)

        if self.MAX_JOURNAL <= 0 or entry_bytes > self.MAX_JOURNAL_BYTES:
            self._journal.clear()
            self._journal_bytes = 0
            self._journal_truncated = True
            return

        while self._journal and (
            len(self._journal) >= self.MAX_JOURNAL
            or self._journal_bytes + entry_bytes > self.MAX_JOURNAL_BYTES
        ):
            evicted = self._journal.popleft()
            self._journal_bytes = max(0, self._journal_bytes - evicted.get("bytes", 0))
            self._journal_truncated = True

        self._journal.append(
            {
                "seq": seq,
                "command": cmd_type,
                "params": sanitized,
                "creates": creates_list,
                "bytes": entry_bytes,
            }
        )
        self._journal_bytes += entry_bytes

    @staticmethod
    def _layers_added_since(before):
        project = QgsProject.instance()
        return [
            (lid, layer.name()) for lid, layer in project.mapLayers().items() if lid not in before
        ]

    def _execute_batch_entry(self, cmd):
        """Validate and dispatch a single entry inside ``batch``."""
        if not isinstance(cmd, dict):
            return {"status": "error", "message": "Batch entry must be an object"}
        cmd_type = cmd.get("type")
        if not isinstance(cmd_type, str):
            return {
                "status": "error",
                "message": f"Batch entry 'type' must be a string, got {type(cmd_type).__name__}",
            }
        if cmd_type in BATCH_BLOCKED_COMMANDS:
            QgsMessageLog.logMessage(
                f"Refused {cmd_type!r} inside batch", self.LOG_TAG, MSG_WARNING
            )
            return {
                "status": "error",
                "message": (
                    f"Command {cmd_type!r} is not allowed in batch - "
                    "call it individually so confirmation can be requested"
                ),
            }
        cmd_params = cmd.get("params", {})
        if is_high_risk_processing_command(cmd_type, cmd_params):
            alg = cmd_params.get("algorithm", "") if isinstance(cmd_params, dict) else ""
            QgsMessageLog.logMessage(
                f"Refused high-risk algorithm {alg!r} in {cmd_type!r} inside batch",
                self.LOG_TAG,
                MSG_WARNING,
            )
            return {
                "status": "error",
                "message": (
                    f"High-risk processing algorithm {alg!r} in {cmd_type!r} is not "
                    "allowed in batch - call it individually so confirmation can be requested"
                ),
            }
        return self._dispatch({"type": cmd_type, "params": cmd_params})

    @command
    def batch(self, commands, **kwargs):
        """Execute multiple commands in sequence, return array of results.

        Destructive commands are refused here, not only in the MCP server: the
        socket is reachable by any local process, so a guard that lives solely
        on the client side is advisory. Rejecting one command does not abort the
        batch - the refusal is reported in that command's slot.

        Bounded by ``MAX_BATCH_COMMANDS`` and ``BATCH_TIME_BUDGET``; pumps Qt's
        event loop every 50 ms (while ``_in_dispatch`` blocks re-entrant
        dispatch) so live QGIS stays responsive.
        """
        if not isinstance(commands, list):
            raise CommandError("commands must be a list")
        if len(commands) > self.MAX_BATCH_COMMANDS:
            raise CommandError(
                f"Batch exceeds maximum of {self.MAX_BATCH_COMMANDS} commands (got {len(commands)})"
            )
        budget = self.BATCH_TIME_BUDGET
        started = time.monotonic()
        deadline = started + budget
        last_pump = started
        results = []
        for idx, cmd in enumerate(commands):
            now = time.monotonic()
            if now >= deadline:
                for _ in range(len(commands) - idx):
                    results.append(
                        {
                            "status": "error",
                            "timed_out": True,
                            "message": (
                                f"Batch time budget ({budget:g}s) exceeded; command was not executed"
                            ),
                        }
                    )
                break
            if now - last_pump >= self._BATCH_PUMP_INTERVAL:
                last_pump = now
                QCoreApplication.processEvents()
            results.append(self._execute_batch_entry(cmd))
        return results
