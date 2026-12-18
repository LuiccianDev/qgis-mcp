"""Non-blocking QGIS credential guard for MCP command dispatch.

QGIS data providers (PostgreSQL, WMS/WFS/XYZ, projects with protected layers,
and encrypted authentication databases) call ``QgsCredentials.instance()`` when
credentials are missing or expired. In the desktop GUI that opens a modal
dialog, stalling the Qt event loop that the MCP socket server runs on until a
human clicks Cancel.

``suppress_credentials()`` swaps in a ``_QuietCredentials`` singleton for the
duration of a command so every credential or master-password prompt is refused
immediately, tracks refusals per scope for clear error messages, and restores
the previous GUI ``QgsCredentials`` instance when the outermost scope exits.
"""

import contextlib
import threading

from qgis.core import QgsCredentials, QgsMessageLog

from .compat import MSG_INFO
from .constants import LOG_TAG

_CREDENTIAL_HINT = (
    "Authentication failed: QGIS credential prompt was suppressed "
    "(update or configure saved credentials in QGIS)."
)
_MASTER_PROMPT_HINT = (
    "Authentication failed: QGIS master password prompt was suppressed "
    "(unlock the QGIS authentication database in QGIS first)."
)
_BOTH_HINT = (
    "Authentication failed: QGIS master password and credential prompts were suppressed "
    "(unlock the QGIS authentication database and verify saved credentials in QGIS)."
)

_LOCK = threading.Lock()


class _GuardState:
    """Process-wide reference-counted state for the active ``_QuietCredentials`` singleton."""

    def __init__(self):
        self.active_leases = 0
        self.background_leases = 0
        self.quiet = None
        self.previous = None
        self.installed = False


_GUARD = _GuardState()


class _QuietCredentials(QgsCredentials):
    """Refuse every credential request instead of opening the Enter Credentials dialog."""

    def __init__(self):
        super().__init__()
        self.requests = []
        self.master_password_requests = 0

    def request(self, realm, username, password, message=""):
        with _LOCK:
            self.requests.append((realm, message))
        return False, username, password

    def requestMasterPassword(self, password, stored=False):
        with _LOCK:
            self.master_password_requests += 1
        return False, password


class _CredentialScope:
    """Per-scope view of credential refusals recorded by ``_QuietCredentials``."""

    def __init__(self, quiet, start_requests, start_master):
        self._quiet = quiet
        self._start_requests = start_requests
        self._start_master = start_master

    @property
    def credential_requests(self):
        with _LOCK:
            return len(self._quiet.requests) - self._start_requests

    @property
    def master_password_requests(self):
        with _LOCK:
            return self._quiet.master_password_requests - self._start_master

    @property
    def refused(self):
        return self.credential_requests > 0 or self.master_password_requests > 0

    def auth_hint(self):
        """Return an explicit authentication hint when prompts were refused, else ``""``."""
        cred = self.credential_requests > 0
        master = self.master_password_requests > 0
        if cred and master:
            return _BOTH_HINT
        if master:
            return _MASTER_PROMPT_HINT
        if cred:
            return _CREDENTIAL_HINT
        return ""

    def annotate_error(self, message):
        """Append the scope's authentication hint to *message* if prompts were refused."""
        hint = self.auth_hint()
        if not hint:
            return message
        if "prompt was suppressed" in message or "prompts were suppressed" in message:
            return message
        if not message:
            return hint
        return f"{message} ({hint})"


class _CredentialLease(_CredentialScope):
    """Idempotent reference-counted lease holding ``_QuietCredentials`` active."""

    def __init__(self, quiet, start_requests, start_master, background=False):
        super().__init__(quiet, start_requests, start_master)
        self._background = background
        self._released = False

    @property
    def released(self):
        with _LOCK:
            return self._released

    def release(self):
        """Release this lease once, restoring GUI credentials when the last lease ends."""
        with _LOCK:
            if self._released:
                return
            self._released = True
            if self._background and _GUARD.background_leases > 0:
                _GUARD.background_leases -= 1
            if _GUARD.active_leases > 0:
                _GUARD.active_leases -= 1
            if _GUARD.active_leases == 0:
                quiet = _GUARD.quiet
                previous = _GUARD.previous
                installed = _GUARD.installed
                _GUARD.quiet = None
                _GUARD.previous = None
                _GUARD.installed = False
                if installed and quiet is not None:
                    quiet.setInstance(previous)


def acquire_credential_lease(background=False):
    """Acquire a reference-counted lease keeping ``_QuietCredentials`` installed.

    Thread-safe and re-entrant: shares the active ``_QuietCredentials`` singleton
    with concurrent synchronous ``suppress_credentials()`` calls and other
    background jobs. Restores the original GUI ``QgsCredentials`` instance only
    when every acquired lease has been released.
    """
    log_background_active = False
    with _LOCK:
        if _GUARD.active_leases == 0:
            current = QgsCredentials.instance()
            if isinstance(current, _QuietCredentials):
                _GUARD.quiet = current
                _GUARD.previous = None
                _GUARD.installed = False
            else:
                quiet = _QuietCredentials()
                quiet.setInstance(quiet)
                _GUARD.quiet = quiet
                _GUARD.previous = current
                _GUARD.installed = True
        _GUARD.active_leases += 1
        if background:
            if _GUARD.background_leases == 0:
                log_background_active = True
            _GUARD.background_leases += 1
        quiet = _GUARD.quiet
        start_requests = len(quiet.requests)
        start_master = quiet.master_password_requests

    if log_background_active:
        QgsMessageLog.logMessage(
            "Background credential suppression active while MCP processing jobs run; "
            "interactive credential prompts are deferred until all jobs finish or the server stops.",
            LOG_TAG,
            MSG_INFO,
        )
    return _CredentialLease(quiet, start_requests, start_master, background=background)


@contextlib.contextmanager
def suppress_credentials():
    """Suppress modal QGIS credential prompts for the duration of a block.

    Re-entrant: nested calls reuse the active ``_QuietCredentials`` instance so
    the original GUI ``QgsCredentials`` instance is only restored when the
    outermost guard and any active background leases exit. Yields a
    ``_CredentialScope`` tracking only refusals triggered within this block.
    """
    lease = acquire_credential_lease()
    try:
        yield lease
    finally:
        lease.release()
