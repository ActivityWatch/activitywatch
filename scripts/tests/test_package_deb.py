"""Tests for scripts/package/package-deb.sh, run against a fixture tree.

Packaging tools (sudo, apt-get, jdupes, dpkg-deb) are stubbed; the script's
own logic (version field, staging directory, output name) runs for real.
"""

from __future__ import annotations

import shutil
import stat
import subprocess
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).parents[1]
PACKAGE_DEB = SCRIPTS / "package" / "package-deb.sh"
CONTROL = SCRIPTS / "package" / "deb" / "control"

STUBS = {
    # chown to root needs real root; everything else runs as the test user.
    "sudo": (
        '#!/bin/bash\nprintf "%s\\n" "$*" >> "$HOME/sudo-calls"\n'
        '[[ "$1" == chown ]] && exit 0\nexec "$@"\n'
    ),
    "apt-get": "#!/bin/bash\nexit 0\n",
    "jdupes": "#!/bin/bash\nexit 0\n",
    # Record the staged control file and tree, then emit the .deb dpkg-deb
    # would produce (named after the staging directory).
    "dpkg-deb": (
        '#!/bin/bash\n[[ "$1" == --build ]] || exit 1\n'
        'cp "$2/DEBIAN/control" "$2.control"\n'
        '(cd "$2" && find . -type f | sort) > "$2.files"\n'
        'touch "$2.deb"\n'
    ),
}


def _exe(path: Path, content: str) -> None:
    path.write_text(content)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def make_tree(tmp_path: Path, version: str) -> Path:
    root = tmp_path / "repo"
    pkg = root / "scripts" / "package"
    (pkg / "deb").mkdir(parents=True)
    shutil.copy(PACKAGE_DEB, pkg / "package-deb.sh")
    shutil.copy(CONTROL, pkg / "deb" / "control")
    _exe(pkg / "getversion.sh", f'#!/bin/bash\necho "{version}"\n')
    dist = root / "dist" / "activitywatch"
    dist.mkdir(parents=True)
    (dist / "aw-qt.desktop").write_text("[Desktop Entry]\nExec=aw-qt\n")
    (dist / "aw-qt").write_text("")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, content in STUBS.items():
        _exe(bindir / name, content)
    return root


def run_package_deb(
    tmp_path: Path,
    root: Path,
    source_date_epoch: str | None = "1700000000",
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = {"PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin", "HOME": str(tmp_path)}
    if source_date_epoch is not None:
        env["SOURCE_DATE_EPOCH"] = source_date_epoch
    env.update(extra_env or {})
    return subprocess.run(
        ["bash", "scripts/package/package-deb.sh"],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def control_version(root: Path, pkgdir: str) -> str:
    for line in (root / f"{pkgdir}.control").read_text().splitlines():
        if line.startswith("Version: "):
            return line.split(": ", 1)[1]
    raise AssertionError("no Version field")


@pytest.mark.parametrize(
    ("tag", "expected"),
    [
        ("v0.14.0", "0.14.0"),
        ("v0.14.0b5", "0.14.0~b5"),
        ("v0.14.0rc1", "0.14.0~rc1"),
        ("v0.14.0a2", "0.14.0~a2"),
        ("v0.14.0b5.dev-abc1234", "0.14.0~b5.dev+1700000000.abc1234"),
        # A dev build after a final tag is newer than that release: no tilde.
        ("v0.14.0.dev-abc1234", "0.14.0.dev+1700000000.abc1234"),
        ("v0.14.0b5-research", "0.14.0~b5"),
    ],
)
def test_control_version(tmp_path: Path, tag: str, expected: str) -> None:
    root = make_tree(tmp_path, tag)
    result = run_package_deb(tmp_path, root)
    assert result.returncode == 0, result.stderr
    # The staging dir and published filename keep the plain version.
    plain = tag.removeprefix("v").removesuffix("-research")
    assert control_version(root, f"activitywatch_{plain}") == f"1:{expected}"
    name = tag.removesuffix("-research")
    assert (root / "dist" / f"activitywatch-{name}-linux-x86_64.deb").exists()


@pytest.mark.skipif(shutil.which("dpkg") is None, reason="needs dpkg")
@pytest.mark.parametrize(
    ("older", "newer"),
    [
        ("v0.14.0b5", "v0.14.0"),
        ("v0.14.0rc1", "v0.14.0"),
        ("v0.14.0b5", "v0.14.0b5.dev-abc1234"),
        ("v0.14.0b5.dev-abc1234", "v0.14.0"),
        ("v0.14.0", "v0.14.0.dev-abc1234"),
    ],
)
def test_upgrade_ordering(tmp_path: Path, older: str, newer: str) -> None:
    versions = []
    for i, tag in enumerate((older, newer)):
        root = make_tree(tmp_path / str(i), tag)
        assert run_package_deb(tmp_path / str(i), root).returncode == 0
        plain = tag.removeprefix("v")
        versions.append(control_version(root, f"activitywatch_{plain}"))
    cmp = subprocess.run(["dpkg", "--compare-versions", versions[0], "lt", versions[1]])
    assert cmp.returncode == 0, f"{versions[0]} should sort below {versions[1]}"


def _dev_version(tmp_path: Path, tag: str, epoch: str) -> str:
    root = make_tree(tmp_path, tag)
    result = run_package_deb(tmp_path, root, source_date_epoch=epoch)
    assert result.returncode == 0, result.stderr
    return control_version(root, f"activitywatch_{tag.removeprefix('v')}")


@pytest.mark.skipif(shutil.which("dpkg") is None, reason="needs dpkg")
@pytest.mark.parametrize(
    ("older", "newer"),
    [
        # The newer build's hash sorts lower; commit time must decide.
        ("v0.14.0.dev-abc1234", "v0.14.0.dev-0aa5678"),
        ("v0.14.0b5.dev-fff0000", "v0.14.0b5.dev-0000fff"),
    ],
)
def test_dev_builds_sort_by_commit_time(tmp_path: Path, older: str, newer: str) -> None:
    old = _dev_version(tmp_path / "old", older, "1700000000")
    new = _dev_version(tmp_path / "new", newer, "1700000600")
    cmp = subprocess.run(["dpkg", "--compare-versions", old, "lt", new])
    assert cmp.returncode == 0, f"{old} should sort below {new}"


@pytest.mark.skipif(shutil.which("dpkg") is None, reason="needs dpkg")
def test_dev_build_upgrades_from_hash_revision_scheme(tmp_path: Path) -> None:
    # Nightlies built before this change carried the hash as the revision.
    new = _dev_version(tmp_path, "v0.14.0.dev-0aa5678", "1700000000")
    cmp = subprocess.run(
        ["dpkg", "--compare-versions", "1:0.14.0.dev-fff0000", "lt", new]
    )
    assert cmp.returncode == 0, f"1:0.14.0.dev-fff0000 should sort below {new}"


# The script runs with PATH=/usr/bin:/bin, so skip on the same lookup.
@pytest.mark.skipif(
    shutil.which("git", path="/usr/bin:/bin") is None, reason="needs git"
)
def test_dev_version_uses_commit_time_without_source_date_epoch(tmp_path: Path) -> None:
    root = make_tree(tmp_path, "v0.14.0.dev-abc1234")
    git_env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
        "GIT_COMMITTER_DATE": "@1712345678 +0000",
        "GIT_AUTHOR_DATE": "@1712345678 +0000",
    }
    for args in (["init", "-q"], ["add", "scripts"], ["commit", "-qm", "x"]):
        subprocess.run(["git", *args], cwd=root, env=git_env, check=True)
    result = run_package_deb(tmp_path, root, source_date_epoch=None)
    assert result.returncode == 0, result.stderr
    version = control_version(root, "activitywatch_0.14.0.dev-abc1234")
    assert version == "1:0.14.0.dev+1712345678.abc1234"


@pytest.mark.skipif(
    shutil.which("git", path="/usr/bin:/bin") is None, reason="needs git"
)
def test_dev_version_without_commit_time_fails(tmp_path: Path) -> None:
    # An enclosing checkout (CI, a dev tree) must not supply the commit time:
    # without a ceiling, git discovers tmp_path/.git and the script succeeds.
    git_env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
        "GIT_AUTHOR_DATE": "@1712345678 +0000",
        "GIT_COMMITTER_DATE": "@1712345678 +0000",
    }
    for args in (["init", "-q"], ["commit", "-qm", "x", "--allow-empty"]):
        subprocess.run(["git", *args], cwd=tmp_path, env=git_env, check=True)
    root = make_tree(tmp_path, "v0.14.0.dev-abc1234")
    result = run_package_deb(
        tmp_path,
        root,
        source_date_epoch=None,
        extra_env={"GIT_CEILING_DIRECTORIES": str(tmp_path)},
    )
    assert result.returncode != 0
    assert "no commit time" in result.stderr
    deb = root / "dist" / "activitywatch-v0.14.0.dev-abc1234-linux-x86_64.deb"
    assert not deb.exists()


@pytest.mark.skipif(shutil.which("dpkg") is None, reason="needs dpkg")
@pytest.mark.parametrize("tag", ["v0.14.4b2", "v0.14.4rc1", "v0.14.4"])
def test_upgrade_from_legacy_beta(tmp_path: Path, tag: str) -> None:
    root = make_tree(tmp_path, tag)
    result = run_package_deb(tmp_path, root)
    assert result.returncode == 0, result.stderr
    version = control_version(root, f"activitywatch_{tag.removeprefix('v')}")
    cmp = subprocess.run(["dpkg", "--compare-versions", "0.14.4b1", "lt", version])
    assert cmp.returncode == 0, f"legacy 0.14.4b1 should upgrade to {version}"


@pytest.mark.parametrize(
    "tag",
    ["v0.14.0 *", "v0.14.0/../../victim", "v0.14.0\nother", "v0.14.0;other", "v"],
)
def test_unsafe_version_rejected_before_cleanup(tmp_path: Path, tag: str) -> None:
    root = make_tree(tmp_path, tag)
    # Even an existing tag-derived staging path must not be removed.
    staging = root / f"activitywatch_{tag.removeprefix('v')}"
    staging.mkdir(parents=True)
    marker = staging / "keep"
    marker.write_text("must survive")
    result = run_package_deb(tmp_path, root)
    assert result.returncode != 0
    assert "Unsafe or unsupported version" in result.stderr
    assert not (tmp_path / "sudo-calls").exists()
    assert marker.read_text() == "must survive"
    assert not list(root.glob("*.control"))


def test_rebuild_drops_stale_files(tmp_path: Path) -> None:
    root = make_tree(tmp_path, "v0.14.0")
    stale = root / "activitywatch_0.14.0" / "opt" / "activitywatch" / "removed-module"
    stale.parent.mkdir(parents=True)
    stale.write_text("left over from an earlier build")
    result = run_package_deb(tmp_path, root)
    assert result.returncode == 0, result.stderr
    files = (root / "activitywatch_0.14.0.files").read_text()
    assert "removed-module" not in files
    assert "./opt/activitywatch/aw-qt" in files
