import os
import stat
import sys
from pathlib import Path

import pytest

from qgis_mcp import token_store


@pytest.fixture
def store(monkeypatch, tmp_path):
    monkeypatch.delenv("QGIS_MCP_TOKEN", raising=False)
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(token_store, "_config_root", lambda: tmp_path / "config")
    return token_store


def test_roundtrip(store):
    store.write_token("abc123")
    assert store.read_token() == "abc123"
    assert store.token_status()["source"] == "file"


def test_revoke(store):
    store.write_token("abc123")
    assert store.revoke_token() is True
    assert store.read_token() is None


def test_env_wins_over_file(store, monkeypatch):
    store.write_token("from-file")
    monkeypatch.setenv("QGIS_MCP_TOKEN", "from-env")
    assert store.read_token() == "from-env"
    assert store.token_status()["source"] == "env"


def test_read_token_survives_an_unresolvable_home(monkeypatch):
    """The auth gate reads per command: a broken environment must not raise."""
    monkeypatch.delenv("QGIS_MCP_TOKEN", raising=False)

    def no_home():
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(token_store, "_config_root", no_home)
    assert token_store.read_token() is None


def test_token_directory_is_private_on_posix(store):
    if sys.platform == "win32":
        pytest.skip("POSIX permissions")
    old_umask = os.umask(0o022)
    try:
        token_file = Path(store.write_token("marker_token_fresh"))
        assert stat.S_IMODE(os.stat(token_file.parent).st_mode) == 0o700

        os.chmod(token_file.parent, 0o755)  # noqa: S103 - test tightening broad mode
        store.write_token("marker_token_tighten")
        assert stat.S_IMODE(os.stat(token_file.parent).st_mode) == 0o700
    finally:
        os.umask(old_umask)


def test_preexisting_tmp_file_does_not_relax_token_permissions_on_posix(store):
    if sys.platform == "win32":
        pytest.skip("POSIX permissions")
    old_umask = os.umask(0o022)
    try:
        target_path = Path(store.token_path())
        target_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = Path(f"{target_path}.tmp")
        tmp_path.write_text("stale", encoding="utf-8")
        os.chmod(tmp_path, 0o644)

        store.write_token("marker_token_perm_check")
        assert stat.S_IMODE(os.stat(target_path).st_mode) == 0o600
        assert store.read_token() == "marker_token_perm_check"
    finally:
        os.umask(old_umask)


def test_preexisting_tmp_symlink_is_not_followed_on_posix(store, tmp_path):
    if sys.platform == "win32":
        pytest.skip("POSIX permissions")
    canary = tmp_path / "canary.txt"
    canary.write_text("untouched", encoding="utf-8")

    target_path = Path(store.token_path())
    target_path.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(canary, Path(f"{target_path}.tmp"))

    store.write_token("marker_token_symlink_check")
    assert canary.read_text(encoding="utf-8") == "untouched"
    assert store.read_token() == "marker_token_symlink_check"
    assert stat.S_IMODE(os.stat(target_path).st_mode) == 0o600


def test_invalid_utf8_file_raises_token_file_error(store):
    target = Path(store.token_path())
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"\xff\xfeinvalid-utf8")

    with pytest.raises(store.TokenFileError, match="not valid UTF-8") as exc_info:
        store.read_token()
    assert str(target) in str(exc_info.value)


def test_invalid_utf8_file_reports_invalid_status(store):
    target = Path(store.token_path())
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"\x80\x81\x82")

    status = store.token_status()
    assert status["active"] is False
    assert status["source"] == "invalid"
    assert status["token"] is None
    assert status["path"] == str(target)
    assert "not valid UTF-8" in status["error"]
    assert str(target) in status["error"]


def test_env_token_overrides_invalid_utf8_file(store, monkeypatch):
    target = Path(store.token_path())
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"\xff\xfe\xfd")
    monkeypatch.setenv("QGIS_MCP_TOKEN", "env-wins")

    assert store.read_token() == "env-wins"
    status = store.token_status()
    assert status["active"] is True
    assert status["source"] == "env"
    assert status["token"] == "env-wins"
    assert "error" not in status


def test_read_token_caches_unchanged_file_and_invalidates_on_changes(store, monkeypatch):
    import builtins

    target = Path(store.token_path())
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("initial-token", encoding="utf-8")

    real_open = builtins.open
    open_count = 0

    def counting_open(file, *args, **kwargs):
        nonlocal open_count
        if str(file) == str(target):
            open_count += 1
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", counting_open)

    for _ in range(5):
        assert store.read_token() == "initial-token"
    assert open_count == 1

    # write_token updates the cache immediately without needing a re-open.
    store.write_token("written-token")
    assert store.read_token() == "written-token"
    assert open_count == 1

    # External atomic replacement invalidates via new stat signature.
    replacement = target.parent / ".external-replacement"
    replacement.write_text("external-token", encoding="utf-8")
    os.replace(replacement, target)
    assert store.read_token() == "external-token"
    assert store.read_token() == "external-token"
    assert open_count == 2

    # revoke_token clears the cache immediately.
    assert store.revoke_token() is True
    assert store.read_token() is None
    assert open_count == 2


def test_read_token_caches_invalid_utf8_and_recovers_on_replace_or_delete(store, monkeypatch):
    import builtins

    target = Path(store.token_path())
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"\xff\xfeinvalid-utf8")

    real_open = builtins.open
    open_count = 0

    def counting_open(file, *args, **kwargs):
        nonlocal open_count
        if str(file) == str(target):
            open_count += 1
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", counting_open)

    for _ in range(3):
        with pytest.raises(store.TokenFileError, match="not valid UTF-8") as exc_info:
            store.read_token()
        assert str(target) in str(exc_info.value)
    assert open_count == 1

    # Replacing the corrupted file with valid UTF-8 recovers immediately.
    replacement = target.parent / ".valid-replacement"
    replacement.write_text("recovered-token", encoding="utf-8")
    os.replace(replacement, target)
    assert store.read_token() == "recovered-token"
    assert open_count == 2

    # Deleting a corrupted file recovers immediately to None.
    corrupt = target.parent / ".corrupt-replacement"
    corrupt.write_bytes(b"\x80\x81\x82")
    os.replace(corrupt, target)
    with pytest.raises(store.TokenFileError, match="not valid UTF-8"):
        store.read_token()
    assert open_count == 3

    target.unlink()
    assert store.read_token() is None
    assert open_count == 3


def test_cache_respects_config_root_switch(store, monkeypatch, tmp_path):
    root_a = tmp_path / "root_a"
    root_b = tmp_path / "root_b"

    monkeypatch.setattr(store, "_config_root", lambda: root_a)
    store.write_token("token-a")
    assert store.read_token() == "token-a"

    monkeypatch.setattr(store, "_config_root", lambda: root_b)
    assert store.read_token() is None
    store.write_token("token-b")
    assert store.read_token() == "token-b"

    monkeypatch.setattr(store, "_config_root", lambda: root_a)
    assert store.read_token() == "token-a"
