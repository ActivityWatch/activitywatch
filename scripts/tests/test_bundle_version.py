"""aw.spec must derive its version from getversion.sh and use a numeric CFBundleVersion (#1575 items 1-2)."""

import ast
import os
import struct
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "package"))

from bundle_version import cf_bundle_version, oldest_macos, release_version  # noqa: E402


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


def _commit(repo, text):
    (repo / "f").write_text(text)
    _git(repo, "commit", "-qam", text)


@pytest.mark.parametrize(
    "master_tag,side_tag,expected",
    [
        ("v0.14.5", "v0.14.6", "0.14.6"),  # patch release cut on a side branch
        ("v0.14.9", "v0.14.10", "0.14.10"),
        ("v0.14.6b1", "v0.14.6", "0.14.6"),
        ("v0.15.0b1", "v0.14.6", "0.15.0b1"),  # master is already past it
        ("v0.14.5", "v0.14.6b1", "0.14.5"),  # only final releases count
        ("v0.14.5", "v0.14.6-research", "0.14.5"),
    ],
)
def test_dev_version_counts_releases_made_on_a_side_branch(repo, master_tag, side_tag, expected):
    _git(repo, "tag", master_tag)
    _git(repo, "checkout", "-qb", "side")
    _commit(repo, "release")
    _git(repo, "tag", side_tag)
    _git(repo, "checkout", "-q", "-")
    _commit(repo, "after")
    assert release_version(cwd=repo).startswith(f"{expected}.dev-")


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


def _macho(*commands):
    body = b"".join(struct.pack("<2I", number, 8 + len(rest)) + rest for number, rest in commands)
    return struct.pack("<8I", 0xFEEDFACF, 0x0100000C, 0, 6, len(commands), len(body), 0, 0) + body


BUILT_FOR_14_4 = _macho((0x19, bytes(64)), (0x32, struct.pack("<4I", 1, 0x000E0400, 0x001A0000, 0)))


@pytest.mark.parametrize(
    "content,expected",
    [
        (BUILT_FOR_14_4, "14.4"),
        (_macho((0x24, struct.pack("<2I", 0x000A0E00, 0x000D0000))), "10.14"),
        (struct.pack(">7I", 0xCAFEBABE, 1, 0x0100000C, 0, 28, len(BUILT_FOR_14_4), 0) + BUILT_FOR_14_4, "14.4"),
    ],
    ids=["today", "older tools", "several architectures"],
)
def test_oldest_macos_reads_the_header(tmp_path, content, expected):
    (tmp_path / "QtCore").write_bytes(content)
    assert oldest_macos(tmp_path / "QtCore") == expected


@pytest.mark.parametrize("content", [b"#!/bin/sh" + bytes(40), _macho((0x19, bytes(64)))])
def test_oldest_macos_does_not_guess(tmp_path, content):
    (tmp_path / "QtCore").write_bytes(content)
    with pytest.raises(ValueError):
        oldest_macos(tmp_path / "QtCore")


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
                            "icon": "logo.icns", "minimum_macos": "14.4"})
              for kw in bundle.keywords if kw.arg in ("version", "info_plist")}
    assert values["version"] == cf_bundle_version(version)
    assert values["info_plist"]["CFBundleVersion"] == values["version"]


def test_aw_spec_uses_the_helpers():
    spec = (ROOT / "aw.spec").read_text()
    assert "git describe" not in spec
    assert "release_version()" in spec
    assert 'cf_bundle_version(current_release)' in spec
