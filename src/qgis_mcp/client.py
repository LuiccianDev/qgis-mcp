#!/usr/bin/env python3
"""
QGIS MCP Client - Simple client to connect to the QGIS MCP server.

Uses length-prefixed framing: each message is preceded by a 4-byte
big-endian unsigned int indicating the JSON payload size in bytes.
"""

import contextlib
import json
import logging
import math
import select
import socket

from qgis_mcp.protocol import (
    DEFAULT_HOST,
    DEFAULT_PORT,
    HEADER_STRUCT,
    MAX_MESSAGE_SIZE,
    MAX_RESPONSE_SIZE,
    TIMEOUT_DEFAULT,
    CommandTimeout,
    FramingError,
    PayloadTooLargeError,
    PostSendConnectionError,
    ProtocolError,
    SerializationError,
    get_auth_token,
    get_client_version,
    get_install_info,
)

logger = logging.getLogger("QgisMCPClient")

# Cap the TCP handshake. Without it connect() inherits the OS default, so a host
# that routes but has nothing listening (easy to configure now that instances
# carry their own host) stalls ~21s per attempt - times the retry schedule, that
# is minutes for one tool call. A local refusal is immediate either way.
_CONNECT_TIMEOUT = 3.0

# Sentinel distinguishing "caller omitted auth_token" from "caller resolved None".
_TOKEN_UNSET = object()


class QgisMCPClient:
    def __init__(self, host=DEFAULT_HOST, port=DEFAULT_PORT):
        self.host = host
        self.port = port
        self.socket = None
        self._current_timeout = None  # Track timeout to skip redundant syscalls
        # Why the last connect() failed. Callers need the distinction: a refusal
        # means nothing is listening and retrying cannot help, while a timeout
        # may just be a slow host.
        self.last_error = None

    def connect(self, timeout=_CONNECT_TIMEOUT):
        try:
            # create_connection resolves both IPv4 and IPv6 ("::1"), like _probe_instance.
            self.socket = socket.create_connection((self.host, self.port), timeout=timeout)
            # Disable Nagle's algorithm: send small packets immediately instead
            # of waiting up to 40ms to coalesce. Our request payloads are small
            # (typically <1KB) and we always want them sent without delay.
            self.socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.socket.settimeout(None)  # back to blocking; send_command sets its own
            self._current_timeout = None
            self.last_error = None
            return True
        except Exception as exc:
            # Not logger.exception: a probe of a closed instance is routine, and a
            # full traceback per retry per instance buries the actual failure.
            logger.warning("Could not connect to %s:%s (%s)", self.host, self.port, exc)
            self.last_error = exc
            if self.socket is not None:
                with contextlib.suppress(OSError):
                    self.socket.close()
                self.socket = None
            return False

    def disconnect(self):
        sock = self.socket
        self.socket = None
        self._current_timeout = None
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(OSError):
                sock.close()

    def is_alive(self) -> bool:
        """Return True if the pooled socket is open and idle (no EOF, error, or residual data).

        Uses a cross-platform zero-timeout ``select.select`` probe (works on
        Linux, macOS, and Windows without POSIX-only flags such as
        ``MSG_DONTWAIT``). An idle client socket should never be readable:
        readability indicates either peer EOF (``CLOSE_WAIT``), a reset, or
        unexpected residual bytes on the wire.
        """
        sock = self.socket
        if sock is None:
            return False
        try:
            if sock.fileno() < 0:
                return False
            readable, _, errored = select.select([sock], [], [sock], 0)
            if readable or errored:
                return False
            return sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) == 0
        except (OSError, ValueError):
            return False

    # Aligned with the plugin's MAX_RESPONSE_SIZE / MAX_OUTBOUND_BYTES (64 MB).
    _MAX_RESPONSE_SIZE = MAX_RESPONSE_SIZE

    def _recv_exact(self, n):
        """Read exactly n bytes from the socket into a pre-allocated bytearray.

        Returns the ``bytearray`` directly (zero-copy) and passes the full
        remaining buffer slice ``n - pos`` to ``recv_into()`` to avoid
        extra copies and redundant syscalls on large payloads.
        """
        if n > self._MAX_RESPONSE_SIZE:
            raise PayloadTooLargeError(
                f"Response too large: {n} bytes (max {self._MAX_RESPONSE_SIZE} bytes)",
                reset_connection=True,
            )
        sock = self.socket
        if sock is None:
            raise ConnectionError("Not connected to server")
        buf = bytearray(n)
        with memoryview(buf) as view:
            pos = 0
            while pos < n:
                nbytes = sock.recv_into(view[pos:], n - pos)
                if nbytes == 0:
                    raise ConnectionError("Connection closed")
                pos += nbytes
        return buf

    def _set_timeout(self, timeout):
        """Set socket timeout only when the value actually changes."""
        if self._current_timeout != timeout:
            self.socket.settimeout(timeout)
            self._current_timeout = timeout

    def _build_command_envelope(self, command_type, params=None, auth_token=_TOKEN_UNSET):
        """Build the wire payload with client version metadata and optional auth token."""
        # The plugin reads `client_version` to warn on version drift between the
        # uvx cache and QGIS, and `client_install` to display the right update cmd.
        install_kind, install_root = get_install_info()
        command = {
            "type": command_type,
            "params": params or {},
            "client_version": get_client_version(),
            "client_install": install_kind,
        }
        if install_root:
            command["client_root"] = install_root

        # Read per command so token rotations take effect on the next call,
        # unless the caller already resolved it for this attempt.
        token = get_auth_token() if auth_token is _TOKEN_UNSET else auth_token
        if token:
            command["token"] = token
        return command

    @staticmethod
    def _encode_command(command):
        """Serialize *command* to UTF-8 JSON bytes and enforce ``MAX_MESSAGE_SIZE``."""
        try:
            data = json.dumps(command, allow_nan=False).encode("utf-8")
        except (TypeError, ValueError, RecursionError) as err:
            raise SerializationError(
                f"Command {command.get('type')!r} is not JSON serializable: {err}"
            ) from err
        if len(data) > MAX_MESSAGE_SIZE:
            raise PayloadTooLargeError(
                f"Request too large: {len(data)} bytes (max {MAX_MESSAGE_SIZE} bytes)",
                reset_connection=False,
            )
        return data

    @staticmethod
    def _send_scatter(sock, header, data):
        """Write header and payload via scatter-gather sendmsg without copying data."""
        header_len = len(header)
        total = header_len + len(data)
        sent = 0
        with memoryview(header) as hdr_view, memoryview(data) as data_view:
            while sent < total:
                if sent < header_len:
                    buffers = (hdr_view[sent:], data_view)
                else:
                    buffers = (data_view[sent - header_len :],)
                nbytes = sock.sendmsg(buffers)
                if nbytes <= 0:
                    raise ConnectionError("Connection closed during send")
                sent += nbytes

    def _send_frame(self, command, timeout):
        """Serialize and write a single length-prefixed JSON command frame."""
        data = self._encode_command(command)
        header = HEADER_STRUCT.pack(len(data))
        # Arm the timeout before sends as well as reads so a stalled send raises TimeoutError.
        self._set_timeout(timeout)
        sock = self.socket
        if isinstance(sock, socket.socket) and hasattr(sock, "sendmsg"):
            self._send_scatter(sock, header, data)
        else:
            sock.sendall(header + data)

    def _recv_frame(self):
        """Read and decode a single length-prefixed JSON response frame."""
        resp_header = self._recv_exact(HEADER_STRUCT.size)
        resp_len = HEADER_STRUCT.unpack(resp_header)[0]
        resp_data = self._recv_exact(resp_len)

        try:
            return json.loads(resp_data)
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as err:
            raise FramingError(
                f"Invalid JSON response from {self.host}:{self.port}: {err}"
            ) from err

    def _send_and_recv_frame(self, command, timeout):
        """Serialize, frame-send, and frame-read a single JSON command exchange."""
        self._send_frame(command, timeout)
        try:
            return self._recv_frame()
        except (TimeoutError, ProtocolError):
            raise
        except ValueError as err:
            raise PostSendConnectionError(
                f"Protocol framing error from {self.host}:{self.port}, connection reset. "
                "Whatever answered there does not speak the QGIS MCP protocol; another "
                "program may hold the port. Give the QGIS plugin its own port (the "
                "dropdown next to its toolbar button) and set QGIS_MCP_PORT to match."
            ) from err
        except Exception as err:
            raise PostSendConnectionError(
                f"Connection lost after sending command to {self.host}:{self.port} ({err}). "
                "QGIS may have already executed the command; verify project state."
            ) from err

    def send_command(
        self, command_type, params=None, timeout=TIMEOUT_DEFAULT, auth_token=_TOKEN_UNSET
    ):
        """Send a command over the connected socket and return the parsed JSON response."""
        if not self.socket:
            raise ConnectionError("Not connected to server")
        if timeout is not None and (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ValueError(f"timeout must be positive and finite, got {timeout!r}")

        command = self._build_command_envelope(command_type, params, auth_token=auth_token)
        try:
            return self._send_and_recv_frame(command, timeout)
        except ValueError:
            raise
        except TimeoutError as err:
            # Frame state is unrecoverable: close so the cache reconnects on the next call.
            logger.warning("Socket operation timed out after %ds", timeout)
            self.disconnect()
            raise CommandTimeout(f"Socket operation timed out after {timeout}s") from err
        except ProtocolError as err:
            if err.reset_connection:
                self.disconnect()
            raise
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, ConnectionError):
            self.disconnect()
            raise  # Preserves pre-send ConnectionError vs PostSendConnectionError for callers
        except Exception as e:
            logger.exception("Error sending command")
            self.disconnect()
            raise ConnectionError(f"Send command failed: {e}") from e


def print_json(data):
    print(json.dumps(data, indent=2))


def main():
    client = QgisMCPClient()
    if not client.connect():
        logger.error("Could not connect to QGIS MCP server")
        return

    try:
        logger.info("Checking connection...")
        response = client.send_command("ping")
        if response and response.get("status") == "success":
            logger.info("Connected successfully")
        else:
            logger.error("Connection error")
            return

        print("\nQGIS Info:")
        print_json(client.send_command("get_qgis_info"))

        print("\nProject Info:")
        print_json(client.send_command("get_project_info"))

    except Exception:
        logger.exception("Error running commands")


if __name__ == "__main__":
    main()
