"""aw.spec must derive its version from getversion.sh and use a numeric CFBundleVersion (#1575 items 1-2)."""

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "package"))

from bundle_version import cf_bundle_version, release_version  # noqa: E402


def _git(repo, *args):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@e")
    # core.hooksPath=/dev/null: a contributor's global git hooks must not break the scratch repo
    subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=repo, check=True, env=env, capture_output=True)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    # Isolate both fixture commands and getversion.sh's git subprocesses.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for var in ("GITHUB_REF", "GITHUB_REF_NAME", "TRAVIS_TAG", "APPVEYOR_REPO_TAG_NAME"):
        monkeypatch.delenv(var, raising=False)
    _git(tmp_path, "init", "-q")
    (tmp_path / "f").write_text("1")
    _git(tmp_path, "add", "f")
    _git(tmp_path, "commit", "-qm", "c1")
    return tmp_path


def test_untagged_repo_never_returns_git_error_text(repo):
    v = release_version(cwd=repo)
    assert "fatal" not in v and " " not in v
    assert v.startswith("0.0.0.dev-")


def test_research_tag_on_earlier_commit_does_not_become_the_version(repo):
    _git(repo, "tag", "v0.14.0b5-research")
    (repo / "f").write_text("2")
    _git(repo, "commit", "-qam", "c2")
    v = release_version(cwd=repo)
    assert "research" not in v
    assert v.startswith("0.0.0.dev-")  # research tags are excluded from the dev base


def test_dev_version_is_based_on_latest_release_tag_not_research_tag(repo):
    _git(repo, "tag", "v0.14.1")
    (repo / "f").write_text("2")
    _git(repo, "commit", "-qam", "c2")
    _git(repo, "tag", "v0.14.2b1-research")
    (repo / "f").write_text("3")
    _git(repo, "commit", "-qam", "c3")
    assert release_version(cwd=repo).startswith("0.14.1.dev-")


@pytest.mark.parametrize("ci_tag", [False, True])
def test_research_release_tag_uses_base_version(repo, monkeypatch, ci_tag):
    _git(repo, "tag", "v0.14.0b5-research")
    if ci_tag:
        monkeypatch.setenv("GITHUB_REF", "refs/tags/v0.14.0b5-research")
        monkeypatch.setenv("GITHUB_REF_NAME", "v0.14.0b5-research")
    assert release_version(cwd=repo) == "0.14.0b5"


@pytest.mark.parametrize(
    "version,expected",
    [
        ("0.14.0", "0.14.0"),
        ("v0.14.0b5", "0.14.0"),
        ("0.14.0b5.dev-abc1234", "0.14.0"),
        ("0.14.0b4-research", "0.14.0"),
        ("0.14", "0.14"),
    ],
)
def test_cf_bundle_version_is_numeric(version, expected):
    assert cf_bundle_version(version) == expected


def test_cf_bundle_version_rejects_garbage():
    with pytest.raises(ValueError):
        cf_bundle_version("fatal: No names found")


@pytest.mark.parametrize("version", ["0.14.4b3", "0.14.0b5.dev-abc1234", "0.14.4-research"])
def test_aw_spec_short_and_build_versions_are_numeric(version):
    tree = ast.parse((ROOT / "aw.spec").read_text())
    bundle = next(node for node in ast.walk(tree) if isinstance(node, ast.Call)
                  and isinstance(node.func, ast.Name) and node.func.id == "BUNDLE")
    values = {kw.arg: eval(compile(ast.Expression(kw.value), "aw.spec", "eval"),
                           {"current_release": version, "cf_bundle_version": cf_bundle_version,
                            "icon": "logo.icns"})
              for kw in bundle.keywords if kw.arg in ("version", "info_plist")}
    assert values["version"] == cf_bundle_version(version)
    assert values["info_plist"]["CFBundleVersion"] == values["version"]


def test_aw_spec_uses_the_helpers():
    spec = (ROOT / "aw.spec").read_text()
    assert "git describe" not in spec
    assert "release_version()" in spec
    assert 'cf_bundle_version(current_release)' in spec


@pytest.mark.parametrize(
    "version,expected",
    [
        ("0.14.0", "0.14.0"),
        ("0.14.0b5", "0.14.0"),
        ("0.14.0b5.dev-abc1234", "0.14.0"),
        ("0.14.4-research", "0.14.4"),
    ],
)
def test_bundle_version_cli_outputs_numeric_cf_bundle_version(version, expected):
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "package" / "bundle_version.py"), version],
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.stdout.strip() == expected


def test_bundle_version_cli_rejects_garbage():
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "package" / "bundle_version.py"), "fatal: No names found"],
        capture_output=True,
        text=True,
    )
    assert proc.returncode != 0


def test_build_app_tauri_uses_numeric_cf_bundle_version():
    script = (ROOT / "scripts" / "package" / "build_app_tauri.sh").read_text()
    assert 'bundle_version.py" "$VERSION"' in script
    assert "<key>CFBundleVersion</key>\n    <string>${BUNDLE_VERSION}</string>" in script
    assert "<key>CFBundleVersion</key>\n    <string>${VERSION}</string>" not in script


def test_build_app_tauri_short_version_is_numeric_too():
    # aw.spec derives CFBundleShortVersionString from the numeric version, so
    # the Tauri bundle must not leave the raw tag (e.g. 0.14.0b5) in that key.
    script = (ROOT / "scripts" / "package" / "build_app_tauri.sh").read_text()
    assert "<key>CFBundleShortVersionString</key>\n    <string>${BUNDLE_VERSION}</string>" in script
    assert "<key>CFBundleShortVersionString</key>\n    <string>${VERSION}</string>" not in script
