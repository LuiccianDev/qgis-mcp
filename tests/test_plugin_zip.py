"""The plugin ZIP is the only artifact QGIS installs: it must be self-contained.

QGIS unzips the archive straight into the profile and imports `qgis_listener`,
so every entry has to sit under that folder, the license and metadata have to
travel with the code, and caches or development notes must not.
"""

import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.build_plugin_zip import build


def test_zip_root_is_the_plugin_folder(tmp_path):
    archive = build(tmp_path)
    with zipfile.ZipFile(archive) as zf:
        names = zf.namelist()
    assert names, "empty archive"
    assert all(name.startswith("qgis_listener/") for name in names)


def test_zip_contains_required_plugin_files(tmp_path):
    archive = build(tmp_path)
    with zipfile.ZipFile(archive) as zf:
        names = set(zf.namelist())
    assert "qgis_listener/metadata.txt" in names
    assert "qgis_listener/LICENSE" in names
    assert "qgis_listener/token_store.py" in names
    assert "qgis_listener/plugin.py" in names


def test_zip_excludes_caches_and_dev_docs(tmp_path):
    archive = build(tmp_path)
    with zipfile.ZipFile(archive) as zf:
        names = zf.namelist()
    assert not any("__pycache__" in n or n.endswith(".pyc") for n in names)
    assert not any(n.endswith("AGENTS.md") for n in names)


def test_zip_is_under_the_hub_limit(tmp_path):
    archive = build(tmp_path)
    assert archive.stat().st_size < 25 * 1024 * 1024


def test_release_script_checks_and_bumps_versions_consistently(tmp_path):
    from scripts import release

    repo_root = Path(__file__).resolve().parents[1]
    info = release.verify_repo_versions(repo_root)
    assert info["pyproject_version"] == info["metadata_version"]

    fake_repo = tmp_path / "repo"
    (fake_repo / "qgis_listener").mkdir(parents=True)
    (fake_repo / "pyproject.toml").write_text(
        '[project]\nname = "luiccian-qgis-mcp"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    (fake_repo / "qgis_listener" / "metadata.txt").write_text(
        "[general]\nname=Luiccian QGIS Listener\nversion=0.1.0\nchangelog=0.1.0 : Initial\n",
        encoding="utf-8",
    )
    (fake_repo / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [0.1.0] - 2026-04-17\n",
        encoding="utf-8",
    )

    release.set_repo_version(fake_repo, "0.2.0")
    updated = release.verify_repo_versions(fake_repo, expect_tag="v0.2.0")
    assert updated["pyproject_version"] == "0.2.0"
    assert updated["metadata_version"] == "0.2.0"


def test_github_workflows_enforce_security_testing_and_release_tag_verification():
    repo_root = Path(__file__).resolve().parents[1]
    assert not (repo_root / ".flake8").exists()
    assert not (repo_root / ".pre-commit-config.yaml").exists()

    tests_wf = (repo_root / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
    release_wf = (repo_root / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")

    assert "permissions:" in tests_wf and "contents: read" in tests_wf
    assert "concurrency:" in tests_wf
    assert "uv run --no-sync ruff check qgis_listener/ src/ tests/ install.py scripts/" in tests_wf
    assert (
        "uv run --no-sync ruff format --check qgis_listener/ src/ tests/ install.py scripts/"
        in tests_wf
    )
    assert "scripts/release.py --check" in tests_wf
    assert "--cov=src/qgis_mcp" in tests_wf
    assert "flake8" not in tests_wf and "bandit" not in tests_wf
    assert tests_wf.count("pytest tests/") == 1

    assert "uv run --no-sync ruff check" in release_wf
    assert "uv run --no-sync ruff format --check" in release_wf
    assert "scripts/release.py --check --expect-tag" in release_wf
    assert "pytest tests/" in release_wf
    assert "SHA256SUMS.txt" in release_wf
    assert "flake8" not in release_wf and "bandit" not in release_wf


def test_repository_has_no_unused_config_files_or_stale_doc_references():
    repo_root = Path(__file__).resolve().parents[1]
    assert not (repo_root / ".mcp.json").exists()
    assert not (repo_root / ".flake8").exists()
    assert not (repo_root / ".pre-commit-config.yaml").exists()

    gitignore = (repo_root / ".gitignore").read_text(encoding="utf-8")
    assert ".mcp.json" in gitignore

    for doc_rel in ("README.md", "AGENTS.md", "CONTRIBUTING.md", "docs/agent-integration.md"):
        content = (repo_root / doc_rel).read_text(encoding="utf-8")
        assert "src/luiccian_qgis_mcp" not in content, doc_rel
        assert ".flake8" not in content, doc_rel
        assert "flake8" not in content, doc_rel

    readme = (repo_root / "README.md").read_text(encoding="utf-8")
    agent_doc = (repo_root / "docs" / "agent-integration.md").read_text(encoding="utf-8")
    for required in (
        "antigravity",
        "mcp_config.json",
        "claude-desktop",
        "claude-code",
        "scripts/build_plugin_zip.py",
        "--plugin-only --from-zip",
    ):
        assert required in readme, required
    for removed in ("opencode", "qgis-mcp-launch.bat", "kimi-code", "windsurf", "lmstudio"):
        assert removed not in readme, removed
        assert removed not in agent_doc, removed


def test_extract_changelog_section_returns_version_body_and_fallback(tmp_path):
    from scripts import release

    fake_repo = tmp_path / "repo"
    fake_repo.mkdir()
    (fake_repo / "CHANGELOG.md").write_text(
        "# Changelog\n\n"
        "## [0.1.1] - 2026-11-15\n\n"
        "### Fixed\n- Fix A\n\n"
        "## [0.1.0] - 2026-11-10\n\nInitial.\n",
        encoding="utf-8",
    )

    body = release.extract_changelog_section(fake_repo, "v0.1.1")
    assert "### Fixed" in body
    assert "- Fix A" in body
    assert "## [0.1.0]" not in body

    missing = release.extract_changelog_section(fake_repo, "v9.9.9")
    assert "9.9.9" in missing


def test_github_workflows_pin_all_external_actions_to_full_shas_and_configure_dependabot(tmp_path):
    import re

    import pytest
    from scripts import release

    repo_root = Path(__file__).resolve().parents[1]
    pinned = release.verify_workflow_action_pins(repo_root)
    assert pinned >= 29

    # Every non-local `uses:` must also carry a trailing `# vX.Y.Z` version comment
    pin_with_comment_re = re.compile(r"^[^@\s]+@[0-9a-f]{40}\s+#\s+v\d+\.\d+\.\d+$")
    for wf in sorted((repo_root / ".github" / "workflows").glob("*.yml")):
        for lineno, line in enumerate(wf.read_text(encoding="utf-8").splitlines(), start=1):
            match = release.WORKFLOW_USES_RE.match(line)
            if not match:
                continue
            value = match.group(1).strip()
            if value.startswith("./"):
                continue
            assert pin_with_comment_re.match(value), f"{wf.name}:{lineno}: {value}"

    # Dependabot must be configured for weekly github-actions updates at "/"
    dependabot = (repo_root / ".github" / "dependabot.yml").read_text(encoding="utf-8")
    assert 'package-ecosystem: "github-actions"' in dependabot
    assert 'directory: "/"' in dependabot
    assert 'interval: "weekly"' in dependabot

    # verify_workflow_action_pins must reject mutable tags and short SHAs, while allowing local calls
    fake_wf_dir = tmp_path / ".github" / "workflows"
    fake_wf_dir.mkdir(parents=True)
    (fake_wf_dir / "bad.yml").write_text(
        "jobs:\n"
        "  a:\n"
        "    steps:\n"
        "      - uses: actions/checkout@v7\n"
        "      - uses: actions/setup-python@abcdef1\n"
        "      - uses: ./.github/workflows/tests.yml\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Unpinned GitHub Actions"):
        release.verify_workflow_action_pins(tmp_path)
