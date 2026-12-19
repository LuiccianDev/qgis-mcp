import importlib.util
import os
import stat
import sys
from pathlib import Path

import pytest

PLUGIN_DIR = Path(__file__).resolve().parents[1] / "qgis_listener"


def _load():
    path = PLUGIN_DIR / "token_store.py"
    spec = importlib.util.spec_from_file_location("qgis_listener_token_store", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def store(monkeypatch, tmp_path):
    monkeypatch.delenv("QGIS_MCP_TOKEN", raising=False)
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    return _load()


def test_env_token_wins_over_file(store, monkeypatch):
    store.write_token("from-file")
    monkeypatch.setenv("QGIS_MCP_TOKEN", "from-env")
    assert store.read_token() == "from-env"
    assert store.token_status()["source"] == "env"


def test_reads_file_when_env_unset(store):
    store.write_token("from-file")
    assert store.read_token() == "from-file"
    assert store.token_status()["source"] == "file"


def test_env_whitespace_falls_back_to_file(store, monkeypatch):
    store.write_token("from-file")
    monkeypatch.setenv("QGIS_MCP_TOKEN", "   ")
    assert store.read_token() == "from-file"


def test_whitespace_env_and_empty_file_are_disabled(store, monkeypatch):
    monkeypatch.setenv("QGIS_MCP_TOKEN", "   ")
    assert store.read_token() is None
    store.token_path()
    Path(store.token_path()).parent.mkdir(parents=True, exist_ok=True)
    Path(store.token_path()).write_text("   \n", encoding="utf-8")
    assert store.read_token() is None
    assert store.token_status()["active"] is False


def test_write_is_atomic_and_replaces_previous_token(store):
    old = store.write_token("old-token")
    new = store.write_token("new-token")
    assert old == new
    assert store.read_token() == "new-token"
    assert not list(Path(store.token_path()).parent.glob("*.tmp"))


def test_write_does_not_leave_tmp_file_on_failure(store, monkeypatch):
    store.write_token("keep-me")
    real_replace = os.replace

    def boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        store.write_token("lost")
    monkeypatch.setattr(os, "replace", real_replace)
    assert store.read_token() == "keep-me"


def test_token_file_is_private_on_posix(store):
    if sys.platform == "win32":
        pytest.skip("POSIX permissions")
    store.write_token("secret")
    mode = stat.S_IMODE(os.stat(store.token_path()).st_mode)
    assert mode == 0o600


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


def test_write_cleans_up_exclusive_tmp_file_on_failure(store, monkeypatch):
    store.write_token("keep-me")
    real_replace = os.replace

    def boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        store.write_token("lost")
    monkeypatch.setattr(os, "replace", real_replace)
    assert not list(Path(store.token_path()).parent.glob(".token.*"))


def test_revoke_removes_file(store):
    store.write_token("secret")
    assert store.revoke_token() is True
    assert store.read_token() is None
    assert store.revoke_token() is False


def test_generate_token_is_urlsafe_and_long(store):
    token = store.generate_token()
    assert len(token) >= 32
    assert " " not in token
    assert token != store.generate_token()


def test_token_path_uses_userprofile_when_appdata_missing(store, monkeypatch):
    if sys.platform != "win32":
        pytest.skip("Windows path")
    monkeypatch.delenv("APPDATA", raising=False)
    monkeypatch.setenv("USERPROFILE", r"C:\Users\someone")
    assert store.token_path().endswith(r"qgis-mcp\token")


def test_token_path_uses_xdg_config_home(store, monkeypatch):
    if sys.platform == "win32":
        pytest.skip("POSIX path")
    monkeypatch.setenv("XDG_CONFIG_HOME", "/tmp/xdg")
    assert store.token_path() == "/tmp/xdg/qgis-mcp/token"


def test_read_token_survives_an_unresolvable_home(store, monkeypatch):
    """The auth gate reads per command: a broken environment must not raise."""

    def no_home():
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(store, "_config_root", no_home)
    assert store.read_token() is None
    assert store.token_status()["active"] is False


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
    target.write_text("plugin-initial", encoding="utf-8")

    real_open = builtins.open
    open_count = 0

    def counting_open(file, *args, **kwargs):
        nonlocal open_count
        if str(file) == str(target):
            open_count += 1
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", counting_open)

    for _ in range(5):
        assert store.read_token() == "plugin-initial"
    assert open_count == 1

    store.write_token("plugin-rotated")
    assert store.read_token() == "plugin-rotated"
    assert open_count == 1

    replacement = target.parent / ".external-replacement"
    replacement.write_text("plugin-external", encoding="utf-8")
    os.replace(replacement, target)
    assert store.read_token() == "plugin-external"
    assert store.read_token() == "plugin-external"
    assert open_count == 2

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

    replacement = target.parent / ".valid-replacement"
    replacement.write_text("plugin-recovered", encoding="utf-8")
    os.replace(replacement, target)
    assert store.read_token() == "plugin-recovered"
    assert open_count == 2

    corrupt = target.parent / ".corrupt-replacement"
    corrupt.write_bytes(b"\x80\x81\x82")
    os.replace(corrupt, target)
    with pytest.raises(store.TokenFileError, match="not valid UTF-8"):
        store.read_token()
    assert open_count == 3

    target.unlink()
    assert store.read_token() is None
    assert open_count == 3
