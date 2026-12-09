"""scripts/symlink-systemd.sh must work from any cwd, on a fresh HOME, and be re-runnable (#1575 item 6)."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _fake_repo(tmp_path, modules):
    repo = tmp_path / "repo with space"
    (repo / "scripts").mkdir(parents=True)
    shutil.copy(ROOT / "scripts" / "symlink-systemd.sh", repo / "scripts")
    for m in modules:
        (repo / m / "misc").mkdir(parents=True)
        (repo / m / "misc" / f"{m}.service").write_text("[Service]\n")
    return repo


def _run(repo, home, cwd):
    env = {k: v for k, v in os.environ.items() if k != "XDG_CONFIG_HOME"}
    env["HOME"] = str(home)
    return subprocess.run(
        ["bash", str(repo / "scripts" / "symlink-systemd.sh")],
        cwd=cwd, env=env, capture_output=True, text=True,
    )


def test_fresh_home_creates_unit_dir_and_valid_links(tmp_path):
    repo = _fake_repo(tmp_path, ["aw-server", "aw-watcher-afk"])
    home = tmp_path / "home"
    home.mkdir()
    res = _run(repo, home, cwd=tmp_path)  # not run from the repo root
    assert res.returncode == 0, res.stderr
    units = home / ".config/systemd/user"
    for m in ["aw-server", "aw-watcher-afk"]:
        link = units / f"{m}.service"
        assert link.is_symlink() and link.exists(), f"{link} dangles"
    assert not (units / "aw-watcher-x11.service").exists()


def test_second_run_is_idempotent(tmp_path):
    repo = _fake_repo(tmp_path, ["aw-server", "aw-watcher-afk"])
    home = tmp_path / "home"
    home.mkdir()
    assert _run(repo, home, tmp_path).returncode == 0
    assert _run(repo, home, tmp_path).returncode == 0


@pytest.mark.parametrize("kind", ["file", "directory"])
def test_existing_custom_unit_is_preserved(tmp_path, kind):
    repo = _fake_repo(tmp_path, ["aw-server", "aw-watcher-afk"])
    home = tmp_path / "home"
    units = home / ".config/systemd/user"
    units.mkdir(parents=True)
    custom = units / "aw-server.service"
    if kind == "directory":
        custom.mkdir()
        settings = custom / "custom.conf"
    else:
        settings = custom
    settings.write_text("user settings\n")
    res = _run(repo, home, tmp_path)
    assert settings.read_text() == "user settings\n"
    assert not custom.is_symlink()
    assert res.returncode != 0
    assert "refusing" in res.stderr.lower()
    assert (units / "aw-watcher-afk.service").resolve() == repo / "aw-watcher-afk/misc/aw-watcher-afk.service"


@pytest.mark.parametrize("empty_file", [False, True])
def test_systemd_mask_is_preserved(tmp_path, empty_file):
    repo = _fake_repo(tmp_path, ["aw-server", "aw-watcher-afk"])
    home = tmp_path / "home"
    units = home / ".config/systemd/user"
    units.mkdir(parents=True)
    link = units / "aw-server.service"
    target = tmp_path / "masked.service" if empty_file else Path("/dev/null")
    if empty_file:
        target.touch()
    link.symlink_to(target)
    res = _run(repo, home, tmp_path)
    assert link.is_symlink() and link.readlink() == target
    assert res.returncode != 0
    assert "masked" in res.stderr
    assert (units / "aw-watcher-afk.service").resolve() == repo / "aw-watcher-afk/misc/aw-watcher-afk.service"


def test_custom_service_symlink_is_preserved(tmp_path):
    repo = _fake_repo(tmp_path, ["aw-server", "aw-watcher-afk"])
    home = tmp_path / "home"
    units = home / ".config/systemd/user"
    units.mkdir(parents=True)
    target = tmp_path / "custom.service"
    target.write_text("[Service]\nEnvironment=CUSTOM=1\n")
    link = units / "aw-server.service"
    link.symlink_to(target)
    res = _run(repo, home, tmp_path)
    assert link.readlink() == target
    assert target.read_text() == "[Service]\nEnvironment=CUSTOM=1\n"
    assert res.returncode != 0
    assert "refusing" in res.stderr
    assert (units / "aw-watcher-afk.service").resolve() == repo / "aw-watcher-afk/misc/aw-watcher-afk.service"


def test_existing_dangling_symlink_is_refreshed(tmp_path):
    repo = _fake_repo(tmp_path, ["aw-server", "aw-watcher-afk"])
    home = tmp_path / "home"
    units = home / ".config/systemd/user"
    units.mkdir(parents=True)
    link = units / "aw-server.service"
    link.symlink_to(tmp_path / "old-checkout/aw-server.service")
    assert _run(repo, home, tmp_path).returncode == 0
    assert link.resolve() == repo / "aw-server/misc/aw-server.service"


def test_missing_module_is_skipped_not_dangling(tmp_path):
    repo = _fake_repo(tmp_path, ["aw-server"])
    home = tmp_path / "home"
    home.mkdir()
    res = _run(repo, home, tmp_path)
    assert res.returncode == 0
    assert "aw-watcher-afk" in res.stderr
    assert not (home / ".config/systemd/user/aw-watcher-afk.service").is_symlink()
