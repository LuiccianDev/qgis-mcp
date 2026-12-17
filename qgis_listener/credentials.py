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

from qgis.core import QgsCredentials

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


class _QuietCredentials(QgsCredentials):
    """Refuse every credential request instead of opening the Enter Credentials dialog."""

    def __init__(self):
        super().__init__()
        self.requests = []
        self.master_password_requests = 0

    def request(self, realm, username, password, message=""):
        self.requests.append((realm, message))
        return False, username, password

    def requestMasterPassword(self, password, stored=False):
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
        return len(self._quiet.requests) - self._start_requests

    @property
    def master_password_requests(self):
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


@contextlib.contextmanager
def suppress_credentials():
    """Suppress modal QGIS credential prompts for the duration of a block.

    Re-entrant: nested calls reuse the active ``_QuietCredentials`` instance so
    the original GUI ``QgsCredentials`` instance is only restored when the
    outermost guard exits. Yields a ``_CredentialScope`` tracking only refusals
    triggered within this block.
    """
    current = QgsCredentials.instance()
    if isinstance(current, _QuietCredentials):
        quiet = current
        installed = False
        previous = None
    else:
        previous = current
        quiet = _QuietCredentials()
        quiet.setInstance(quiet)
        installed = True

    scope = _CredentialScope(quiet, len(quiet.requests), quiet.master_password_requests)
    try:
        yield scope
    finally:
        if installed:
            quiet.setInstance(previous)
