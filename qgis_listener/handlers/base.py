"""Lookups and conversions shared by every handler group.

Mixed into ``QgisMCPServer`` last, so the domain mixins can rely on these
without importing each other.
"""

import html
import ipaddress
import math
import os
import re
import socket
import threading
import time
from urllib.parse import unquote, urlsplit

from qgis.core import (
    QgsCoordinateReferenceSystem,
    QgsExpression,
    QgsExpressionContext,
    QgsExpressionContextUtils,
    QgsExpressionNodeFunction,
    QgsFeedback,
    QgsProject,
)
from qgis.PyQt.QtCore import QCoreApplication, QTimer, QVariant
from qgis.PyQt.QtWidgets import QApplication

from ..compat import LAYER_RASTER, LAYER_VECTOR
from ..constants import allow_local_urls
from ..errors import CommandError, LayerNotFound, WrongLayerType
from ..limits import (
    DEFAULT_LOOP_TIMEOUT,
    EVENT_PUMP_INTERVAL,
    MAX_TIMEOUT,
    validate_finite_float,
)

# Built-in QGIS expression functions that expose process environment secrets,
# perform dynamic expression evaluation, or probe the local filesystem.
_BLOCKED_EXPRESSION_FUNCTIONS = frozenset(
    {
        "env",
        "eval",
        "eval_template",
        "file_exists",
        "file_size",
        "is_file",
        "is_directory",
        "file_is_readable",
        "file_is_writable",
    }
)

# Child accessors of each QgsExpressionNode kind; PyQGIS has no findNodes().
_EXPRESSION_SINGLE_CHILDREN = (
    "opLeft",
    "opRight",
    "operand",
    "node",
    "lowerBound",
    "higherBound",
    "container",
    "index",
    "elseExp",
)


class CooperativeDeadline:
    """Track a monotonic deadline and pump Qt events at a bounded interval.

    Safe inside a dispatched command because ``QgisMCPServer._in_dispatch``
    prevents ``QCoreApplication.processEvents()`` from running a nested command.
    """

    def __init__(
        self,
        operation,
        timeout=DEFAULT_LOOP_TIMEOUT,
        pump_interval=EVENT_PUMP_INTERVAL,
        start=None,
    ):
        self.operation = operation
        self.timeout = validate_finite_float(
            timeout, label="timeout", min_value=0.0, max_value=MAX_TIMEOUT, strict_min=True
        )
        self._pump_interval = validate_finite_float(
            pump_interval,
            label="pump_interval",
            min_value=0.0,
            max_value=MAX_TIMEOUT,
            strict_min=True,
        )
        t0 = time.monotonic() if start is None else start
        self._deadline = t0 + self.timeout
        self._last_pump = t0

    def check(self):
        """Raise ``CommandError`` past the deadline; pump Qt events periodically."""
        now = time.monotonic()
        if now >= self._deadline:
            raise CommandError(f"{self.operation} timed out after {self.timeout:g}s")
        if now - self._last_pump >= self._pump_interval:
            self._last_pump = now
            QCoreApplication.processEvents()


class _ResponsiveMixin:
    """Shared monotonic deadline and throttled Qt event-pumping logic.

    Synchronous QGIS operations called from the server's callback block Qt's
    event loop for their whole duration, freezing the QGIS window under the
    user's cursor. Pumping ``QCoreApplication.processEvents()`` at most every
    ``_PUMP_INTERVAL`` seconds during progress ticks keeps the UI responsive
    and gives the operation a clean cancellation point before the client socket
    times out.

    Re-entrancy is safe: ``processEvents`` re-fires the server timer, but
    ``_in_dispatch`` makes ``process_server`` return immediately, so no nested
    command runs inside this one.
    """

    # Pump at most this often; processEvents() on every progress tick of a fast
    # operation costs more than the responsiveness it buys.
    _PUMP_INTERVAL = 0.05  # seconds

    def _init_budget(self, budget_seconds):
        validated = validate_finite_float(
            budget_seconds,
            label="timeout",
            min_value=0.0,
            max_value=MAX_TIMEOUT,
            strict_min=True,
        )
        self.budget = validated
        self._deadline = time.monotonic() + validated
        self._last_pump = 0.0
        self.timed_out = False

    def _tick(self):
        now = time.monotonic()
        if now >= self._deadline:
            self.timed_out = True
            self.cancel()
            return
        if now - self._last_pump >= self._PUMP_INTERVAL:
            self._last_pump = now
            QCoreApplication.processEvents()

    def remaining(self, now=None):
        """Seconds remaining before the monotonic deadline (may be <= 0)."""
        current = time.monotonic() if now is None else now
        return self._deadline - current

    def setProgress(self, progress):
        self._tick()
        super().setProgress(progress)


class ResponsiveFeedback(_ResponsiveMixin, QgsFeedback):
    """``QgsFeedback`` that keeps the Qt GUI alive and enforces a deadline."""

    def __init__(self, budget_seconds):
        super().__init__()
        self._init_budget(budget_seconds)


class HandlerBase:
    """Layer lookup and value conversion used by every other mixin."""

    _URI_SECRET_RE = re.compile(
        r"(?:\b|(?<=%26)|(?<=%3f))"
        r"("
        r"(?:[a-z0-9_-]*(?:sslpassword|password|passwd|pwd|secret|token|apikey|api_key|api-key))"
        r"|(?:(?:[a-z0-9_-]*[_-])?pass)"
        r")"
        r"(=|%3d)"
        r"('(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"|(?:(?!%26)[^\s&#'\"])*)",
        re.IGNORECASE,
    )
    _URI_AUTH_HEADER_RE = re.compile(
        r"(?:\b|(?<=%26)|(?<=%3f))"
        r"(http-header(?::|%3a)[a-z0-9_-]*(?:auth|cookie|token|secret|key)[a-z0-9_-]*)"
        r"(=|%3d)"
        r"('(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"|(?:(?:Bearer|Basic)\s+)?(?:(?!%26)[^\s&#'\"])*)",
        re.IGNORECASE,
    )
    _URI_USERINFO_RE = re.compile(r"(://[^/\s:@]*:)([^/\s?#]+)(@)")

    @staticmethod
    def _make_deadline(operation, timeout=DEFAULT_LOOP_TIMEOUT, start=None):
        """Create a cooperative main-thread deadline for *operation*."""
        return CooperativeDeadline(operation, timeout=timeout, start=start)

    @classmethod
    def _redact_uri(cls, uri):
        if uri is None:
            return ""
        text = uri if isinstance(uri, str) else str(uri)
        redacted = cls._URI_AUTH_HEADER_RE.sub(r"\1\2***", text)
        redacted = cls._URI_SECRET_RE.sub(r"\1\2***", redacted)
        return cls._URI_USERINFO_RE.sub(r"\1***\3", redacted)

    @staticmethod
    def _check_safe_filename(value, label="name"):
        """Reject path separators, drive prefixes, NUL bytes, and '.'/'..' segments."""
        if (
            not isinstance(value, str)
            or not value.strip()
            or value in (".", "..")
            or any(c in value for c in ("/", "\\", ":", "\x00"))
            or os.path.isabs(value)
        ):
            raise CommandError(
                f"{label} must be a single file name without path separators or '..'"
            )

    @staticmethod
    def _check_ip_address(ip, allow_local, label="Web layer URL"):
        """Reject link-local, multicast, reserved, unspecified, and (by default) local IPs."""
        candidates = [ip]
        mapped = getattr(ip, "ipv4_mapped", None)
        if mapped is not None:
            candidates.append(mapped)
        for addr in candidates:
            if (
                addr.is_link_local
                or addr.is_multicast
                or addr.is_unspecified
                or (addr.is_reserved and not addr.is_loopback)
            ):
                raise CommandError(f"{label} target address is not allowed: {ip}")
            if not allow_local and (addr.is_loopback or addr.is_private):
                raise CommandError(
                    f"{label} target address is not allowed: {ip} "
                    "(set QGIS_MCP_ALLOW_LOCAL_URLS=1 to allow local/private hosts)"
                )

    _DNS_TIMEOUT = 3.0
    _DNS_TOTAL_BUDGET = 5.0
    _DNS_PUMP_INTERVAL = 0.05
    _DNS_MAX_WORKERS = 4
    _DNS_MAX_DISTINCT_HOSTS = 4
    _dns_slots = threading.BoundedSemaphore(_DNS_MAX_WORKERS)

    @staticmethod
    def _parse_http_url(value, label="Web layer URL"):
        """Validate http/https URL syntax and return ``(hostname, port, ip_or_none)``."""
        if (
            not isinstance(value, str)
            or not value.strip()
            or any(c in value for c in ("\r", "\n", "\x00"))
        ):
            raise CommandError(f"Invalid {label}")
        parsed = urlsplit(value)
        scheme = parsed.scheme.lower()
        if scheme not in ("http", "https") or not parsed.netloc:
            raise CommandError(f"{label} must use http:// or https://")
        if parsed.username is not None or parsed.password is not None:
            raise CommandError(f"{label} must not contain embedded credentials")
        hostname = parsed.hostname
        if not hostname:
            raise CommandError(f"{label} must include a valid hostname")
        try:
            port = parsed.port or (443 if scheme == "https" else 80)
        except ValueError as exc:
            raise CommandError(f"Invalid port in {label}") from exc

        bare_host = hostname.split("%", 1)[0]
        try:
            ip = ipaddress.ip_address(bare_host)
        except ValueError:
            ip = None
        return hostname, port, ip

    @classmethod
    def _resolve_host_bounded(cls, hostname, port, label="Web layer URL", timeout=None):
        """Resolve *hostname* on a bounded daemon thread while pumping Qt events.

        OS ``getaddrinfo(3)`` ignores ``socket.setdefaulttimeout()`` and cannot be
        cancelled from Python. Running it on a capped pool of daemon threads and
        pumping ``QCoreApplication.processEvents()`` keeps the QGIS GUI responsive
        and bounds lingering threads on hung lookups; ``QgisMCPServer._in_dispatch``
        and paused socket notifiers prevent nested MCP commands during pumping.
        """
        effective_timeout = cls._DNS_TIMEOUT if timeout is None else timeout
        if effective_timeout <= 0:
            raise CommandError(f"DNS lookup timed out for host in {label}: {hostname}")

        slots = cls._dns_slots
        if not slots.acquire(blocking=False):
            raise CommandError(
                f"Too many pending DNS lookups while validating {label}; try again later"
            )

        done = threading.Event()
        result = {}

        def _worker():
            try:
                result["infos"] = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
            except Exception as exc:
                result["error"] = exc
            finally:
                done.set()
                slots.release()

        thread = threading.Thread(target=_worker, name="qgis-mcp-dns", daemon=True)
        try:
            thread.start()
        except BaseException:
            slots.release()
            raise

        deadline = time.monotonic() + effective_timeout
        while not done.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CommandError(f"DNS lookup timed out for host in {label}: {hostname}")
            wait_slice = min(cls._DNS_PUMP_INTERVAL, remaining)
            if done.wait(wait_slice):
                break
            QCoreApplication.processEvents()

        err = result.get("error")
        if err is not None:
            if isinstance(err, OSError):
                raise CommandError(f"Could not resolve host in {label}: {hostname}") from err
            raise CommandError(f"DNS lookup failed for host in {label}: {hostname}") from err
        infos = result.get("infos")
        if not infos:
            raise CommandError(f"Could not resolve host in {label}: {hostname}")
        return infos

    @classmethod
    def _validate_http_url(
        cls,
        value,
        label="Web layer URL",
        *,
        deadline=None,
        resolved_hosts=None,
    ):
        """Validate an http/https URL and reject embedded credentials and disallowed IP targets."""
        hostname, port, ip = cls._parse_http_url(value, label)
        allow_local = allow_local_urls()
        if ip is not None:
            cls._check_ip_address(ip, allow_local, label)
            return

        key = (hostname.lower(), port)
        if resolved_hosts is not None and key in resolved_hosts:
            return

        timeout = cls._DNS_TIMEOUT
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CommandError(f"DNS validation budget exceeded for {label}")
            timeout = min(timeout, remaining)

        infos = cls._resolve_host_bounded(hostname, port, label=label, timeout=timeout)
        for info in infos:
            resolved_host = info[4][0].split("%", 1)[0]
            cls._check_ip_address(ipaddress.ip_address(resolved_host), allow_local, label)
        if resolved_hosts is not None:
            resolved_hosts.add(key)

    @classmethod
    def _validate_host(cls, host, port, label="PostgreSQL host"):
        """Validate a network host (or libpq comma-separated host list) against SSRF targets."""
        if not isinstance(host, str) or not host.strip():
            raise CommandError(f"Invalid {label}")
        parts = [part.strip() for part in host.split(",")]
        if any(not part for part in parts):
            raise CommandError(f"Invalid {label}: {host}")

        allow_local = allow_local_urls()
        resolved_hosts = set()
        deadline = time.monotonic() + cls._DNS_TOTAL_BUDGET
        for raw_part in parts:
            if raw_part.startswith("[") or raw_part.endswith("]"):
                if not (raw_part.startswith("[") and raw_part.endswith("]")):
                    raise CommandError(f"Invalid {label}: {host}")
                candidate = raw_part[1:-1]
            else:
                candidate = raw_part
            if not candidate:
                raise CommandError(f"Invalid {label}: {host}")

            bare_host = candidate.split("%", 1)[0]
            try:
                ip = ipaddress.ip_address(bare_host)
            except ValueError:
                ip = None

            if ip is not None:
                cls._check_ip_address(ip, allow_local, label)
                continue

            key = (candidate.lower(), port)
            if key in resolved_hosts:
                continue
            if len(resolved_hosts) >= cls._DNS_MAX_DISTINCT_HOSTS:
                raise CommandError(
                    f"Too many distinct hostnames to resolve in {label} "
                    f"(max {cls._DNS_MAX_DISTINCT_HOSTS})"
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CommandError(f"DNS validation budget exceeded for {label}")
            timeout = min(cls._DNS_TIMEOUT, remaining)
            infos = cls._resolve_host_bounded(candidate, port, label=label, timeout=timeout)
            for info in infos:
                resolved_host = info[4][0].split("%", 1)[0]
                cls._check_ip_address(ipaddress.ip_address(resolved_host), allow_local, label)
            resolved_hosts.add(key)

    _MAX_UNQUOTE_PASSES = 5
    _CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f]")
    _AUTHCFG_RE = re.compile(r"(?:^|[^a-z0-9_])authcfg\s*=", re.IGNORECASE)
    _LOCAL_URI_SCHEME_RE = re.compile(r"(?:^|[^a-z0-9+.-])([a-z][a-z0-9+.-]*)://", re.IGNORECASE)
    _REMOTE_VSI_RE = re.compile(
        r"/vsi(?:curl|s3|gs|az|adls|oss|swift|hdfs|webhdfs)(?:_streaming)?(?:/|\?|$)",
        re.IGNORECASE,
    )
    _REMOTE_DRIVER_PREFIX_RE = re.compile(
        r"^\s*(?:pg|postgresql|wfs|wms|wmts|wcs|ogcapi|oapif|xyz|oci|mysql|mssql|mssqlspatial|"
        r"odbc|mongodb|mongodbv3|dods|elastic|couchdb|cloudant|carto|cartodb|amigocloud|"
        r"plscenes|sosi|esrijson|eeda|ngw|stacit|stacta|http|https|ftp|ftps|sftp)\s*:",
        re.IGNORECASE,
    )

    @classmethod
    def _iter_unquoted_path(cls, value):
        """Yield *value* and up to ``_MAX_UNQUOTE_PASSES`` percent/entity-decoded forms."""
        current = value
        yield current
        for _ in range(cls._MAX_UNQUOTE_PASSES):
            decoded = html.unescape(unquote(current))
            if decoded == current:
                break
            current = decoded
            yield current

    @classmethod
    def _validate_local_file_path(
        cls,
        path,
        label="File path",
        *,
        check_vsi=True,
        check_authcfg=False,
        check_inline_xml=False,
        check_remote_drivers=False,
    ):
        """Require a local filesystem path, rejecting control chars, UNC, URIs, and optional traps."""
        if not isinstance(path, str) or not path.strip():
            raise CommandError(f"Invalid {label.lower()}")
        if cls._CONTROL_CHAR_RE.search(path):
            raise CommandError(f"{label} must not contain control characters")
        for candidate in cls._iter_unquoted_path(path):
            if cls._CONTROL_CHAR_RE.search(candidate):
                raise CommandError(f"{label} must not contain control characters")
            if check_authcfg and cls._AUTHCFG_RE.search(candidate):
                raise CommandError(f"{label} must not inject authcfg provider parameters")
            stripped = candidate.strip()
            if check_inline_xml and stripped.startswith("<"):
                raise CommandError(f"Inline XML is not allowed for {label.lower()}")
            normalized = stripped.replace("\\", "/")
            if normalized.startswith("//"):
                raise CommandError(
                    f"{label} must be a local file path, not a UNC or network share path"
                )
            if check_vsi and (
                normalized.lower().startswith("/vsi") or cls._REMOTE_VSI_RE.search(normalized)
            ):
                raise CommandError(
                    f"{label} must be a local file path, not a GDAL /vsi* virtual path"
                )
            if check_remote_drivers and cls._REMOTE_DRIVER_PREFIX_RE.match(candidate):
                raise CommandError(f"Remote driver prefixes are not allowed for {label.lower()}")
            parsed = urlsplit(normalized)
            # Single-letter schemes without netloc are Windows drive prefixes (e.g. C:\map.pdf).
            if (
                len(parsed.scheme) > 1
                or (not parsed.scheme and parsed.netloc)
                or any(len(scheme) > 1 for scheme in cls._LOCAL_URI_SCHEME_RE.findall(candidate))
            ):
                raise CommandError(f"{label} must be a local file path, not a remote URL or URI")
        return path.strip()

    @classmethod
    def _validate_local_output_path(cls, path, label="Output path"):
        """Strict local-only output path guard for file-writing handlers."""
        return cls._validate_local_file_path(
            path,
            label=label,
            check_vsi=True,
            check_authcfg=True,
            check_inline_xml=True,
            check_remote_drivers=True,
        )

    @classmethod
    def _validate_local_picture_path(cls, path):
        """Require a local filesystem path for layout pictures, rejecting URLs and UNC paths."""
        cls._validate_local_file_path(path, label="Layout picture path")

    @classmethod
    def _read_project(cls, path):
        """``QgsProject.read(path)``, never blocked on the unavailable-layers dialog.

        When a layer's source is missing, QGIS opens its modal "Handle
        Unavailable Layers" dialog inside read() and waits there for someone to
        close it: over the socket, until the client gives up. The dialog is
        dismissed as soon as it opens, which keeps those layers in the project
        as unavailable (its "Keep Unavailable Layers"), and returns their names
        so the caller can report them.
        """
        timer = QTimer()
        timer.timeout.connect(cls._dismiss_unavailable_layers_dialog)
        timer.start(50)  # fires in the dialog's own event loop
        try:
            project = QgsProject.instance()
            if not project.read(path):
                return False, []
        finally:
            timer.stop()
        return True, [lyr.name() for lyr in project.mapLayers().values() if not lyr.isValid()]

    @staticmethod
    def _dismiss_unavailable_layers_dialog():
        dialog = QApplication.activeModalWidget()
        if dialog is not None and dialog.metaObject().className() == "QgsHandleBadLayers":
            dialog.reject()

    @staticmethod
    def _require_str(value, label):
        """Ensure *value* is a ``str``, or raise :class:`CommandError`."""
        if not isinstance(value, str):
            raise CommandError(f"{label} must be a string, got {type(value).__name__}")
        return value

    @staticmethod
    def _require_dict(value, label):
        """Ensure *value* is a ``dict``, or raise :class:`CommandError`."""
        if not isinstance(value, dict):
            raise CommandError(f"{label} must be a dict, got {type(value).__name__}")
        return value

    @staticmethod
    def _require_int_list(value, label="fids"):
        """Ensure *value* is a list of non-bool integers, or raise :class:`CommandError`."""
        if not isinstance(value, list):
            raise CommandError(f"{label} must be a list of integers, got {type(value).__name__}")
        for item in value:
            if isinstance(item, bool) or not isinstance(item, int):
                raise CommandError(f"{label} must contain only integers, got {type(item).__name__}")
        return value

    @staticmethod
    def _parse_int(value, label="value"):
        """Parse *value* as a non-bool integer, or raise :class:`CommandError`."""
        if isinstance(value, (bool, float)):
            raise CommandError(f"{label} must be an integer, got {value!r}")
        try:
            return int(value)
        except (TypeError, ValueError) as exc:
            raise CommandError(f"{label} must be an integer, got {value!r}") from exc

    @classmethod
    def _layer(cls, layer_id):
        """The project layer with *layer_id*, or raise :class:`LayerNotFound`.

        Every handler that takes a ``layer_id`` needs exactly this lookup, and
        it used to be open-coded in a dozen of them: a ``mapLayers()``
        membership test, a raise, and a ``mapLayer()`` call, with the wording of
        the error drifting between sites.
        """
        cls._require_str(layer_id, "layer_id")
        layer = QgsProject.instance().mapLayer(layer_id)
        if layer is None:
            raise LayerNotFound(layer_id)
        return layer

    @classmethod
    def _get_vector_layer(cls, layer_id):
        """The layer with *layer_id*, or raise unless it is a vector layer."""
        layer = cls._layer(layer_id)
        if layer.type() != LAYER_VECTOR:
            raise WrongLayerType(f"Not a vector layer: {layer_id}")
        return layer

    @classmethod
    def _get_raster_layer(cls, layer_id):
        """The layer with *layer_id*, or raise unless it is a raster layer."""
        layer = cls._layer(layer_id)
        if layer.type() != LAYER_RASTER:
            raise WrongLayerType(f"Not a raster layer: {layer_id}")
        return layer

    @classmethod
    def _parse_crs(cls, crs, label="CRS"):
        """The CRS *crs* names, or raise - an invalid one would transform nothing."""
        cls._require_str(crs, label)
        parsed = QgsCoordinateReferenceSystem(crs)
        if not parsed.isValid():
            raise CommandError(f"Invalid {label}: {crs}")
        return parsed

    def _canvas(self):
        """The active ``QgsMapCanvas``, or raise :class:`CommandError` if unavailable."""
        iface = getattr(self, "iface", None)
        canvas = iface.mapCanvas() if iface is not None else None
        if canvas is None:
            raise CommandError("Map canvas is not available")
        return canvas

    _MAX_TIMEOUT = MAX_TIMEOUT

    @staticmethod
    def _parse_finite_float(
        value,
        label="value",
        min_value=None,
        max_value=None,
        strict_min=False,
        strict_max=False,
    ):
        """Parse *value* as a finite float within optional bounds, or raise CommandError."""
        return validate_finite_float(
            value,
            label=label,
            min_value=min_value,
            max_value=max_value,
            strict_min=strict_min,
            strict_max=strict_max,
        )

    @classmethod
    def _parse_timeout(cls, timeout, default, max_timeout=None, label="timeout"):
        """Validate an optional execution timeout as a finite positive bounded budget."""
        if timeout is None:
            return float(default)
        cap = cls._MAX_TIMEOUT if max_timeout is None else max_timeout
        return cls._parse_finite_float(
            timeout,
            label=label,
            min_value=0.0,
            max_value=cap,
            strict_min=True,
        )

    @classmethod
    def _parse_extent(
        cls,
        xmin,
        ymin,
        xmax,
        ymax,
        allow_antimeridian=False,
        allow_degenerate=False,
        label="extent",
    ):
        """Validate finite extent bounds and ordering, or raise CommandError."""
        x0 = cls._parse_finite_float(xmin, label=f"{label} xmin")
        y0 = cls._parse_finite_float(ymin, label=f"{label} ymin")
        x1 = cls._parse_finite_float(xmax, label=f"{label} xmax")
        y1 = cls._parse_finite_float(ymax, label=f"{label} ymax")
        if allow_degenerate:
            if y0 > y1:
                raise CommandError(f"{label} must satisfy ymin <= ymax")
            if not allow_antimeridian and x0 > x1:
                raise CommandError(f"{label} must satisfy xmin <= xmax and ymin <= ymax")
        else:
            if y0 >= y1:
                raise CommandError(f"{label} must satisfy ymin < ymax")
            if not allow_antimeridian and x0 >= x1:
                raise CommandError(f"{label} must satisfy xmin < xmax and ymin < ymax")
        return x0, y0, x1, y1

    @staticmethod
    def _finite_float(value, label="value"):
        """Parse *value* as a finite float, rejecting booleans and non-finite numbers."""
        if isinstance(value, bool):
            raise CommandError(f"Invalid {label}: expected a number, got bool")
        try:
            num = float(value)
        except (TypeError, ValueError) as exc:
            raise CommandError(f"Invalid {label}: {value!r}") from exc
        if not math.isfinite(num):
            raise CommandError(f"Invalid {label}: must be finite, got {value!r}")
        return num

    @staticmethod
    def _parse_xy(pt, label="point"):
        """Extract finite ``(x, y)`` floats from ``[x, y]`` or ``{'x': x, 'y': y}``."""
        try:
            if isinstance(pt, dict):
                x, y = float(pt["x"]), float(pt["y"])
            elif isinstance(pt, (list, tuple)) and len(pt) == 2:
                x, y = float(pt[0]), float(pt[1])
            else:
                raise TypeError("expected [x, y] or {'x': x, 'y': y}")
        except (KeyError, TypeError, ValueError) as exc:
            raise CommandError(f"Invalid {label}: {pt!r}") from exc
        if not (math.isfinite(x) and math.isfinite(y)):
            raise CommandError(f"Invalid {label}: coordinates must be finite, got {pt!r}")
        return x, y

    @staticmethod
    def _check_item_keys(item, allowed, required=(), label="Item"):
        """Ensure *item* is a dict with only *allowed* keys and all *required* keys."""
        if not isinstance(item, dict):
            raise CommandError(f"{label}: expected an object, got {type(item).__name__}")
        unknown = sorted(set(item) - set(allowed))
        if unknown:
            expected = " and/or ".join(f"'{k}'" for k in allowed)
            raise CommandError(f"{label}: unknown key(s) {unknown} - expected {expected}")
        for req in required:
            if req not in item:
                raise CommandError(f"{label}: missing '{req}'")

    @staticmethod
    def _load_error(layer):
        """Why *layer* is invalid, as a message suffix ("" when QGIS says nothing).

        GDAL puts the reason on the layer, the virtual provider on its provider
        ("Referenced table x in query not found!"); OGR on neither.
        """
        reasons = [layer.error().summary()]
        provider = layer.dataProvider()
        if provider is not None:
            reasons.append(provider.error().summary())
        reasons = [str(r).strip() for r in dict.fromkeys(reasons) if r and str(r).strip()]
        return f": {'; '.join(reasons)}" if reasons else ""

    @staticmethod
    def _provider_error(provider):
        """A data provider's recorded errors, as a message suffix.

        The list accumulates across calls, so callers clear it before the write
        whose failure this describes.
        """
        errors = [str(e) for e in provider.errors()] if provider.hasErrors() else []
        return f": {'; '.join(errors)}" if errors else ""

    @staticmethod
    def _field_index(layer, field_name, style_type=None):
        """Index of *field_name* on *layer*, or raise :class:`CommandError`."""
        if not field_name:
            msg = f"field is required for {style_type} style" if style_type else "field is required"
            raise CommandError(msg)
        idx = layer.fields().indexOf(field_name)
        if idx < 0:
            raise CommandError(f"Field not found: {field_name}")
        return idx

    @staticmethod
    def _extent_dict(extent):
        """Serialize a ``QgsRectangle`` to ``{xmin, ymin, xmax, ymax}``."""
        return {
            "xmin": extent.xMinimum(),
            "ymin": extent.yMinimum(),
            "xmax": extent.xMaximum(),
            "ymax": extent.yMaximum(),
        }

    @classmethod
    def _provider_mutate(cls, layer, mutate_fn, error_prefix, update_fields=False):
        """Clear provider errors, run ``mutate_fn(dp)``, and raise on falsy return."""
        dp = layer.dataProvider()
        dp.clearErrors()
        result = mutate_fn(dp)
        ok = result[0] if isinstance(result, tuple) else bool(result)
        if not ok:
            raise CommandError(f"{error_prefix}{cls._provider_error(dp)}")
        if update_fields:
            layer.updateFields()
        return result

    def _refresh_layer_symbology(self, layer):
        """Repaint *layer* and refresh its legend node in the layer tree view."""
        layer.triggerRepaint()
        iface = getattr(self, "iface", None)
        if iface is not None:
            tree_view = iface.layerTreeView()
            if tree_view is not None:
                tree_view.refreshLayerSymbology(layer.id())

    @classmethod
    def _function_calls(cls, node):
        """Yield every ``QgsExpressionNodeFunction`` in the expression tree under *node*."""
        if isinstance(node, QgsExpressionNodeFunction):
            yield node
        kids = [
            getattr(node, name)() for name in _EXPRESSION_SINGLE_CHILDREN if hasattr(node, name)
        ]
        for name in ("args", "list"):
            node_list = getattr(node, name)() if hasattr(node, name) else None
            if node_list is not None:
                kids.extend(node_list.list() or ())
        conditions = node.conditions() if hasattr(node, "conditions") else None
        for when_then in conditions or ():
            kids.extend((when_then.whenExp(), when_then.thenExp()))
        for kid in kids:
            if kid is not None:
                yield from cls._function_calls(kid)

    @classmethod
    def _check_safe_expression(cls, expr):
        """Raise ``CommandError`` if *expr* cannot be parsed safely or calls a blocked function.

        Keeps *expr* alive for the duration of the AST walk so QGIS 4 does not
        free the underlying ``QgsExpressionNode`` tree under it.
        """
        if expr is None or expr.hasParserError():
            err = expr.parserErrorString() if expr is not None else "missing expression"
            raise CommandError(f"Expression parse error: {err}")
        root = expr.rootNode()
        if root is None:
            raise CommandError("Expression AST could not be parsed safely")
        functions = None
        for call in cls._function_calls(root):
            if functions is None:
                expr_cls = type(expr)
                functions = (
                    expr_cls.Functions()
                    if hasattr(expr_cls, "Functions")
                    else QgsExpression.Functions()
                )
            fn_index = call.fnIndex()
            if not isinstance(fn_index, int) or fn_index < 0:
                raise CommandError("Expression AST could not be validated safely")
            try:
                fn_name = functions[fn_index].name()
            except (IndexError, TypeError, AttributeError):
                raise CommandError("Expression AST could not be validated safely") from None
            if not isinstance(fn_name, str):
                raise CommandError("Expression AST could not be validated safely")
            if fn_name.lower() in _BLOCKED_EXPRESSION_FUNCTIONS:
                raise CommandError(f"Function '{fn_name}' is not allowed in expressions")

    @classmethod
    def _check_filter_expression(cls, layer, expression):
        """Raise unless *expression* parses safely and prepares against *layer*.

        A filter that fails to parse, or names a field the layer lacks, matches
        nothing without raising - so "0 features" reads as a real answer when
        the filter never ran.
        """
        cls._require_str(expression, "expression")
        expr = QgsExpression(expression)
        if expr.hasParserError():
            raise CommandError(f"Expression parse error: {expr.parserErrorString()}")
        cls._check_safe_expression(expr)
        context = QgsExpressionContext(QgsExpressionContextUtils.globalProjectLayerScopes(layer))
        if not expr.prepare(context) or expr.hasEvalError():
            raise CommandError(f"Expression error: {expr.evalErrorString()}")
        return expr

    @staticmethod
    def _pick(mapping, key, label):
        try:
            return mapping[key]
        except (KeyError, TypeError):
            raise CommandError(f"Unknown {label}: {key!r}. Use one of {sorted(mapping)}") from None

    @staticmethod
    def _layer_tree_map(project):
        """Index layer tree nodes by layer ID in a single O(T) traversal."""
        tree_map = {}
        for node in project.layerTreeRoot().findLayers():
            tree_map.setdefault(node.layerId(), node)
        return tree_map

    def _is_visible(self, project, layer_id, tree_map=None):
        """Visibility of a layer in the layer tree.

        Non-spatial tables (attribute-only tables, e.g. GeoPackage tables used by QGIS relations)
        live in the project but have no node in the layer tree, so findLayer() returns None.
        Treat them as not visible instead of raising AttributeError.
        """
        if tree_map is not None:
            node = tree_map.get(layer_id)
        else:
            node = project.layerTreeRoot().findLayer(layer_id)
        return node.isVisible() if node is not None else False

    def _get_layer_type(self, layer):
        if layer.type() == LAYER_VECTOR:
            return f"vector_{layer.geometryType()}"
        elif layer.type() == LAYER_RASTER:
            return "raster"
        else:
            return str(layer.type())

    def _convert_attribute(self, value):
        """Convert a QVariant / Qt / Python attribute value to a JSON-serializable type.

        PyQGIS hands back Qt date types unwrapped, so the date branch has to run on
        the bare value, not only inside the QVariant case. A value that reaches
        str() unconverted comes out as a PyQt repr, not a date.
        """
        if isinstance(value, QVariant):
            if value.isNull():
                return None
            value = value.value()
        # Tuple form, not `int | float | ...`: PEP 604 unions in isinstance need
        # Python 3.10, and QGIS ships 3.9 well past 3.28 (3.42 still does). The
        # union form raises TypeError there, which broke every feature read.
        if isinstance(value, (int, float, str, bool, type(None))):
            return value
        for to_py in ("toPyDateTime", "toPyDate", "toPyTime"):
            if hasattr(value, to_py):
                value = getattr(value, to_py)()
                break
        if hasattr(value, "isoformat"):
            return value.isoformat()
        return str(value)
