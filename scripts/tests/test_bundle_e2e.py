import argparse
import importlib.util
import io
import os
import plistlib
import stat
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import pytest


SCRIPT = Path(__file__).parents[1] / "e2e" / "bundle_e2e.py"
SPEC = importlib.util.spec_from_file_location("bundle_e2e", SCRIPT)
assert SPEC and SPEC.loader
e2e = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(e2e)


@pytest.fixture(autouse=True)
def isolate_windows_profile(monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))


@pytest.mark.parametrize(
    "name,app,edition",
    [
        ("activitywatch-v0.14.3-linux-x86_64.zip", "qt", "standard"),
        ("activitywatch-research-v0.14.0b5-linux-x86_64.zip", "qt", "research"),
        ("activitywatch-tauri-v0.14.3-linux-x86_64.zip", "tauri", "standard"),
        ("activitywatch-tauri-research-v0.14.0b5-windows-x86_64.zip", "tauri", "research"),
    ],
)
def test_detects_app_and_edition_from_release_names(name, app, edition):
    assert e2e.detect_app(name) == app
    assert e2e.detect_edition(name) == edition


def test_research_runs_on_its_own_port():
    assert e2e.default_port("standard") == 5600
    assert e2e.default_port("research") == 5667


@pytest.mark.parametrize(
    "reported,expected,ok",
    [
        ("v0.14.3", "v0.14.3", True),
        ("v0.14.3 (rust)", "0.14.3", True),
        ("v0.14.0b5", "v0.14.0b5", True),
        # aw-server-rust reports prereleases in semver form.
        ("v0.14.4-beta.3 (rust)", "v0.14.4b3", True),
        ("v0.14.4-rc.1 (rust)", "v0.14.4rc1", True),
        ("v0.14.4-alpha.2 (rust)", "v0.14.4a2", True),
        ("v0.14.4-beta.2 (rust)", "v0.14.4b3", False),
        ("v0.14.4-beta.3 (rust)", "v0.14.4", False),
        ("v0.14.2", "v0.14.3", False),
        ("", "v0.14.3", False),
    ],
)
def test_version_matches(reported, expected, ok):
    assert e2e.version_matches(reported, expected) is ok


@pytest.mark.parametrize(
    "reported,edition,ok",
    [
        # aw-tauri compiles the original research tag into its embedded server.
        ("v0.14.4b3-research", "research", True),
        # The Qt research bundle's servers report the plain version.
        ("v0.14.4b3", "research", True),
        # Since #1608 the Qt research bundle runs only aw-server-rust, which
        # reports the semver prerelease plus the edition suffix.
        ("v0.14.4-beta.3-research (rust)", "research", True),
        ("v0.14.4-beta.3-research (rust)", "standard", False),
        ("v0.14.4-beta.2-research (rust)", "research", False),
        # A standard bundle reporting the research build is a wrong artifact.
        ("v0.14.4b3-research", "standard", False),
        ("v0.14.4b2-research", "research", False),
    ],
)
def test_research_bundle_may_report_its_edition_suffix(reported, edition, ok):
    # The workflow passes the tag with "-research" stripped.
    assert e2e.version_matches(reported, "v0.14.4b3", edition) is ok


# The exact --expect-version each release.yml leg passes on a tag, paired with
# what that leg's bundled servers report. Qt legs strip "-research"; the Tauri
# research leg may pass the full tag, because aw-tauri embeds it (AW_VERSION).
@pytest.mark.parametrize(
    "leg,expected,reported,edition",
    [
        ("standard qt", "v0.14.4b3", "v0.14.4b3", "standard"),
        ("standard tauri", "v0.14.4b3", "v0.14.4b3", "standard"),
        ("research qt", "v0.14.4b3", "v0.14.4b3", "research"),
        ("research qt, rust server", "v0.14.4b3", "v0.14.4-beta.3-research (rust)", "research"),
        ("research tauri, stripped tag", "v0.14.4b3", "v0.14.4b3-research", "research"),
        ("research tauri, full tag", "v0.14.4b3-research", "v0.14.4b3-research", "research"),
        ("research tauri, full tag, plain server", "v0.14.4b3-research", "v0.14.4b3", "research"),
    ],
)
def test_workflow_expect_version_matches_each_leg(leg, expected, reported, edition):
    assert e2e.version_matches(reported, expected, edition), leg
    # A stale server still fails on every leg, whichever form was passed.
    stale = reported.replace("b3", "b2").replace("beta.3", "beta.2")
    assert not e2e.version_matches(stale, expected, edition), leg


def test_full_research_tag_does_not_relax_standard_bundles():
    assert not e2e.version_matches("v0.14.4b3", "v0.14.4b3-research", "standard")
    assert not e2e.version_matches("v0.14.4b3-research", "v0.14.4b3", "standard")


def test_b5_missing_server_log_line_is_a_failure():
    log = (
        "2026-12-09 11:52:40 [INFO ]: Starting module aw-watcher-afk  (aw_qt.manager:214)\n"
        "2026-12-09 11:52:40 [ERROR]: Module aw-server not found  (aw_qt.manager:383)\n"
    )
    assert e2e.scan_text(log) == [
        "2026-12-09 11:52:40 [ERROR]: Module aw-server not found  (aw_qt.manager:383)"
    ]


@pytest.mark.parametrize(
    "line",
    [
        "Traceback (most recent call last):",
        "thread 'main' panicked at src/main.rs:10:5:",
        "Module aw-watcher-window quit unexpectedly after 3 auto-restart attempts",
    ],
)
def test_crash_lines_are_failures(line):
    assert e2e.scan_text(f"ok\n{line}\nok\n") == [line]


def test_healthy_log_has_no_hits():
    assert e2e.scan_text("[WARNING]: window_prop was None\n[INFO ]: Stopped module aw-server\n") == []


def test_scan_logs_reads_log_files_only(tmp_path):
    (tmp_path / "log").mkdir()
    (tmp_path / "log" / "aw-qt.log").write_text("Module aw-server not found\n")
    (tmp_path / "log" / "data.db").write_bytes(b"Traceback (most recent call last)")
    hits = e2e.scan_logs([tmp_path])
    assert list(hits) == [str(tmp_path / "log" / "aw-qt.log")]


def test_find_entrypoint_prefers_shallowest_executable(tmp_path):
    top = tmp_path / "activitywatch" / "aw-qt"
    deep = tmp_path / "activitywatch" / "lib" / "aw-qt"
    for p in (deep, top):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("#!/bin/sh\n")
        p.chmod(0o755)
    assert e2e.find_entrypoint(tmp_path, "qt") == top


@pytest.mark.skipif(os.name == "nt", reason="exec bits are POSIX-only")
def test_find_entrypoint_ignores_non_executable(tmp_path):
    p = tmp_path / "activitywatch" / "aw-qt"
    p.parent.mkdir(parents=True)
    p.write_text("not executable")
    with pytest.raises(e2e.SetupError):
        e2e.find_entrypoint(tmp_path, "qt")


def test_missing_entrypoint_is_a_setup_error(tmp_path):
    (tmp_path / "activitywatch").mkdir()
    with pytest.raises(e2e.SetupError, match="aw-tauri"):
        e2e.find_entrypoint(tmp_path, "tauri")


def test_appimage_is_its_own_entrypoint(tmp_path):
    src = tmp_path / "activitywatch-v0.14.3-linux-x86_64.AppImage"
    src.write_bytes(b"\x7fELF")
    root = e2e.unpack(src, tmp_path / "out")
    entry = e2e.find_entrypoint(root, "qt")
    assert entry.name == src.name
    assert os.access(entry, os.X_OK)


@pytest.mark.skipif(os.name == "nt", reason="exec bits are POSIX-only")
def test_unpacked_zip_keeps_exec_bits(tmp_path):
    archive = tmp_path / "activitywatch-v0.14.3-linux-x86_64.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        info = zipfile.ZipInfo("activitywatch/aw-qt")
        info.external_attr = (stat.S_IFREG | 0o755) << 16
        zf.writestr(info, "#!/bin/sh\n")
    root = e2e.unpack(archive, tmp_path / "out")
    assert e2e.find_entrypoint(root, "qt") == root / "activitywatch" / "aw-qt"


@pytest.mark.skipif(os.name == "nt", reason="exec bits are POSIX-only")
def test_zip_fallback_permissions_stay_on_the_sanitized_path(tmp_path, monkeypatch):
    monkeypatch.setattr(e2e.shutil, "which", lambda _: None)
    victim = tmp_path / "victim"
    victim.write_text("outside")
    victim.chmod(0o600)
    archive = tmp_path / "bundle.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        info = zipfile.ZipInfo("../victim")
        info.external_attr = (stat.S_IFREG | 0o755) << 16
        zf.writestr(info, "inside")
    root = e2e.unpack(archive, tmp_path / "out")
    assert victim.read_text() == "outside"
    assert stat.S_IMODE(victim.stat().st_mode) == 0o600
    assert (root / "victim").read_text() == "inside"
    assert stat.S_IMODE((root / "victim").stat().st_mode) == 0o755


def test_unsupported_artifact_is_a_setup_error(tmp_path):
    f = tmp_path / "activitywatch-v0.14.3-linux-x86_64.rpm"
    f.write_bytes(b"")
    with pytest.raises(e2e.SetupError, match="unsupported"):
        e2e.unpack(f, tmp_path / "out")


def test_isolated_env_points_user_dirs_at_home(tmp_path):
    env = e2e.isolated_env(tmp_path, base={"PATH": "/usr/bin", "HOME": "/home/real"})
    assert env["PATH"] == "/usr/bin"
    assert env["HOME"] == str(tmp_path)
    assert env["XDG_DATA_HOME"].startswith(str(tmp_path))
    assert env["LOCALAPPDATA"].startswith(str(tmp_path))
    assert env["AW_DISABLE_AUTO_UPDATE"] == "1"
    assert Path(env["XDG_CONFIG_HOME"]).is_dir()


def test_matching_buckets_by_prefix():
    ids = ["aw-watcher-afk_host", "aw-watcher-window_host", "aw-watcher-web-chrome"]
    assert e2e.matching_buckets(ids, ["aw-watcher-afk_", "aw-watcher-input_"]) == {
        "aw-watcher-afk_": ["aw-watcher-afk_host"],
        "aw-watcher-input_": [],
    }


def test_parse_ps_groups_excludes_other_groups_and_zombies():
    out = "  100   100 Ssl\n  101   100 S\n  102   100 Z\n  200   200 S\n"
    assert e2e.parse_ps_groups(out, 100) == [100, 101]


def test_missing_artifact_exits_2(tmp_path, capsys):
    assert e2e.main([str(tmp_path / "nope.zip"), "--report", str(tmp_path / "r.json")]) == 2
    assert '"setup_error"' in (tmp_path / "r.json").read_text()


def test_missing_artifact_creates_report_parent(tmp_path, capsys):
    report = tmp_path / "e2e" / "bundle.json"
    assert e2e.main([
        str(tmp_path / "nope.zip"), "--workdir", str(tmp_path / "e2e" / "bundle"),
        "--report", str(report),
    ]) == 2
    assert '"setup_error"' in report.read_text()
    assert "SETUP ERROR" in capsys.readouterr().err


@pytest.mark.skipif(sys.platform == "win32", reason="uses a POSIX shell script as the entry point")
def test_entry_point_that_never_serves_fails(tmp_path, monkeypatch):
    # Stands in for the b5 bundle: aw-qt starts, the server never comes up.
    root = tmp_path / "bundle" / "activitywatch"
    root.mkdir(parents=True)
    entry = root / "aw-qt"
    entry.write_text("#!/bin/sh\necho 'Module aw-server not found'\nexec sleep 60\n")
    entry.chmod(0o755)
    port = 5999
    monkeypatch.setattr(e2e, "port_in_use", lambda p: False)
    def refused(_url):
        raise e2e.urllib.error.URLError("test server never starts")
    monkeypatch.setattr(e2e, "get_json", refused)
    code = e2e.main(
        [
            str(tmp_path / "bundle"),
            "--port",
            str(port),
            "--startup-timeout",
            "2",
            "--shutdown-timeout",
            "5",
            "--workdir",
            str(tmp_path / "work"),
            "--report",
            str(tmp_path / "r.json"),
        ]
    )
    report = (tmp_path / "r.json").read_text()
    assert code == 1
    assert "did not answer" in report
    assert "Module aw-server not found" in report


@pytest.mark.skipif(sys.platform == "win32", reason="uses a POSIX shell script as the entry point")
def test_entry_point_that_ignores_sigterm_fails(tmp_path, monkeypatch):
    # Stands in for aw-qt before ActivityWatch/aw-qt#169: it serves, but SIGTERM
    # does not stop it, so aw-qt's single-instance lock would stay held.
    import json

    root = tmp_path / "bundle" / "activitywatch"
    root.mkdir(parents=True)
    entry = root / "aw-qt"
    entry.write_text("#!/bin/sh\ntrap '' TERM\nwhile :; do sleep 1; done\n")
    entry.chmod(0o755)

    def fake_json(url):
        if url.endswith("/buckets/"):
            return ["aw-watcher-afk_test", "aw-watcher-window_test"]
        return {"testing": False, "version": "v0.14.3"}

    monkeypatch.setattr(e2e, "port_in_use", lambda p: False)
    monkeypatch.setattr(e2e, "get_json", fake_json)
    code = e2e.main(
        [
            str(tmp_path / "bundle"),
            "--port",
            "5999",
            "--startup-timeout",
            "2",
            "--duration",
            "0.3",
            "--interval",
            "0.05",
            "--shutdown-timeout",
            "1",
            "--workdir",
            str(tmp_path / "work"),
            "--report",
            str(tmp_path / "r.json"),
        ]
    )
    report = json.loads((tmp_path / "r.json").read_text())
    assert code == 1
    assert any("did not exit within" in failure for failure in report["failures"])
    # The SIGKILL cleanup still runs and is reported.
    assert report["shutdown"]["entry_exited"] is False
    assert report["shutdown"]["killed"]


def test_shutdown_failures_cover_the_restart_shutdown():
    # The restart leg must not let a hung entry point hide either.
    failures = e2e.shutdown_failures(
        " after the restart",
        {
            "survivors_checked": True,
            "entry_exited": False,
            "killed": {123: "aw-qt --verbose"},
            "still_running": {456: "aw-server"},
        },
        timeout=30,
    )
    assert any("did not exit within 30s of SIGTERM after the restart" in f for f in failures)
    assert any("SIGKILLed aw-qt --verbose" in f for f in failures)
    assert any("still running after SIGKILL after the restart: PID 456: aw-server" in f for f in failures)


@pytest.mark.parametrize("suffix", [".zip", ".tar.gz"])
def test_malformed_archive_replaces_stale_report(tmp_path, monkeypatch, suffix):
    import json

    artifact = tmp_path / ("bundle" + suffix)
    artifact.write_bytes(b"not an archive")
    report_path = tmp_path / "report.json"
    report_path.write_text('{"passed": true, "previous_run": true}')
    monkeypatch.setattr(e2e, "port_in_use", lambda port: False)
    # Exercise the stdlib ZIP fallback even on hosts with system unzip.
    monkeypatch.setattr(e2e.shutil, "which", lambda command: None)
    assert e2e.main([
        str(artifact), "--workdir", str(tmp_path / "work"), "--report", str(report_path),
    ]) == 2
    report = json.loads(report_path.read_text())
    assert report["passed"] is False and report["setup_error"]
    assert "previous_run" not in report


def test_bundle_contains_finds_needle_across_chunk_boundary(tmp_path):
    f = tmp_path / "aw-server-rust"
    f.write_bytes(b"x" * 10 + b"research-study" + b"y" * 10)
    assert e2e._file_contains(f, b"research-study", chunk=16)
    assert e2e.bundle_contains(tmp_path, b"research-study")
    assert not e2e.bundle_contains(tmp_path, b"missing-preset")


def test_dirs_named_matches_exact_names_only(tmp_path):
    (tmp_path / ".local" / "share" / "activitywatch-research").mkdir(parents=True)
    assert e2e.dirs_named(tmp_path, "activitywatch") == []
    (tmp_path / ".cache" / "activitywatch").mkdir(parents=True)
    assert e2e.dirs_named(tmp_path, "activitywatch") == [tmp_path / ".cache" / "activitywatch"]


def _make_app(root: Path, bundle: str, exe: str) -> Path:
    contents = root / bundle / "Contents"
    (contents / "MacOS").mkdir(parents=True)
    (contents / "Resources").mkdir()
    with open(contents / "Info.plist", "wb") as f:
        plistlib.dump({"CFBundleExecutable": exe}, f)
    path = contents / "MacOS" / exe
    path.write_text("#!/bin/sh\n")
    path.chmod(0o755)
    return path


def test_app_bundle_is_launched_through_its_bundle_executable(tmp_path):
    # A flat aw-tauri next to the .app is shallower, but the .app is what a
    # user launches, and only it resolves modules from Contents/Resources.
    flat = tmp_path / "aw-tauri"
    flat.write_text("#!/bin/sh\n")
    flat.chmod(0o755)
    exe = _make_app(tmp_path, "ActivityWatch.app", "aw-tauri")
    assert e2e.find_entrypoint(tmp_path, "tauri") == exe


@pytest.mark.skipif(os.name == "nt", reason="exec bits are not checked on Windows")
def test_app_bundle_without_info_plist_falls_back_to_name_search(tmp_path):
    exe = tmp_path / "ActivityWatch.app" / "Contents" / "MacOS" / "aw-qt"
    exe.parent.mkdir(parents=True)
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    assert e2e.find_entrypoint(tmp_path, "qt") == exe


@pytest.mark.skipif(sys.platform == "darwin", reason="hdiutil exists on macOS")
def test_dmg_outside_macos_is_a_setup_error(tmp_path):
    f = tmp_path / "activitywatch-v0.14.3-macos-arm64.dmg"
    f.write_bytes(b"")
    with pytest.raises(e2e.SetupError, match="macOS"):
        e2e.unpack(f, tmp_path / "out")


@pytest.mark.skipif(sys.platform == "win32", reason="setup.exe is runnable on Windows")
def test_setup_exe_outside_windows_is_a_setup_error(tmp_path):
    f = tmp_path / "activitywatch-v0.14.3-windows-x86_64-setup.exe"
    f.write_bytes(b"")
    with pytest.raises(e2e.SetupError, match="Windows"):
        e2e.unpack(f, tmp_path / "out")


REAL_OS_NAME = os.name


def _fake_windows(monkeypatch, run):
    """Make `_install_inno` believe it is on Windows for the duration of the fake installer only.

    pathlib picks its flavour from os.name, so it must read the real value everywhere else.
    """

    def wrapped(cmd, **kw):
        monkeypatch.setattr(e2e.os, "name", REAL_OS_NAME)
        try:
            return run(cmd, **kw)
        finally:
            monkeypatch.setattr(e2e.os, "name", "nt")

    monkeypatch.setattr(e2e.subprocess, "run", wrapped)
    monkeypatch.setattr(e2e.os, "name", "nt")


def test_setup_exe_installs_silently_per_user_into_the_workdir(tmp_path, monkeypatch):
    f = tmp_path / "activitywatch-v0.14.3-windows-x86_64-setup.exe"
    f.write_bytes(b"")
    seen = {}

    def run(cmd, **kw):
        seen["cmd"] = cmd
        target = next(a for a in cmd if a.startswith("/DIR=")).removeprefix("/DIR=")
        Path(target).mkdir(parents=True)
        (Path(target) / "aw-qt.exe").write_bytes(b"")
        (Path(target) / "aw-qt.exe").chmod(0o755)  # find_entrypoint checks the exec bit off Windows
        return subprocess.CompletedProcess(cmd, 0, "", "")

    _fake_windows(monkeypatch, run)
    out = tmp_path / "work" / "unpacked"
    try:
        root = e2e.unpack(f, out)
    finally:
        monkeypatch.setattr(e2e.os, "name", REAL_OS_NAME)
    assert root == out
    assert {"/VERYSILENT", "/CURRENTUSER", "/NORESTART", "/SUPPRESSMSGBOXES"} <= set(seen["cmd"])
    assert f"/DIR={out / 'installed'}" in seen["cmd"]
    assert e2e.find_entrypoint(root, "qt") == out / "installed" / "aw-qt.exe"


def test_setup_exe_failure_reports_the_install_log(tmp_path, monkeypatch):
    f = tmp_path / "activitywatch-v0.14.3-windows-x86_64-setup.exe"
    f.write_bytes(b"")
    out = tmp_path / "work" / "unpacked"

    def run(cmd, **kw):
        (out.parent / f"{f.stem}-install.log").write_text("line1\nRolling back changes.\n")
        return subprocess.CompletedProcess(cmd, 5, "", "")

    _fake_windows(monkeypatch, run)
    with pytest.raises(e2e.SetupError, match="exited 5.*Rolling back"):
        try:
            e2e.unpack(f, out)
        finally:
            monkeypatch.setattr(e2e.os, "name", REAL_OS_NAME)


def test_setup_exe_timeout_reports_install_log_in_json_report(tmp_path, monkeypatch):
    import json

    f = tmp_path / "activitywatch-v0.14.3-windows-x86_64-setup.exe"
    f.write_bytes(b"")
    workdir = tmp_path / "work"
    report = tmp_path / "report.json"

    def fake_run(cmd, **kw):
        log_arg = next(a for a in cmd if a.startswith("/LOG=")).removeprefix("/LOG=")
        # Inno Setup 6 writes UTF-8 with BOM; trailing blank lines must not hide the tail.
        Path(log_arg).write_bytes(
            "\ufeffline1\r\nline2\r\nline3\r\nline4\r\nline5\r\nWaiting on locked file.\r\n\r\n\r\n".encode(
                "utf-8"
            )
        )
        raise subprocess.TimeoutExpired(cmd, 300)

    real_install_inno = e2e._install_inno

    def fake_install_inno(installer, dest):
        _fake_windows(monkeypatch, fake_run)
        try:
            return real_install_inno(installer, dest)
        finally:
            monkeypatch.setattr(e2e.os, "name", REAL_OS_NAME)

    monkeypatch.setattr(e2e, "port_in_use", lambda p: False)
    monkeypatch.setattr(e2e, "_install_inno", fake_install_inno)
    code = e2e.main([str(f), "--workdir", str(workdir), "--report", str(report), "--port", "5999"])
    assert code == 2
    data = json.loads(report.read_text(encoding="utf-8"))
    assert data["passed"] is False
    assert "installer timed out after 300s" in data["setup_error"]
    assert "Waiting on locked file." in data["setup_error"]
    assert "line2" in data["setup_error"]
    assert "line1" not in data["setup_error"]
    assert "\ufeff" not in data["setup_error"]


def test_setup_exe_timeout_strips_utf8_bom_and_handles_blank_log(tmp_path, monkeypatch):
    f = tmp_path / "activitywatch-v0.14.3-windows-x86_64-setup.exe"
    f.write_bytes(b"")

    def run_bom(cmd, **kw):
        log_arg = next(a for a in cmd if a.startswith("/LOG=")).removeprefix("/LOG=")
        Path(log_arg).write_bytes("\ufeffLog opened.\r\nStuck here.\r\n".encode("utf-8"))
        raise subprocess.TimeoutExpired(cmd, 300)

    _fake_windows(monkeypatch, run_bom)
    with pytest.raises(e2e.SetupError) as exc_info:
        try:
            e2e.unpack(f, tmp_path / "work1" / "unpacked")
        finally:
            monkeypatch.setattr(e2e.os, "name", REAL_OS_NAME)
    assert str(exc_info.value).endswith("installer timed out after 300s; Log opened. | Stuck here.")

    def run_blank(cmd, **kw):
        log_arg = next(a for a in cmd if a.startswith("/LOG=")).removeprefix("/LOG=")
        Path(log_arg).write_bytes(b"\xef\xbb\xbf\r\n  \r\n\r\n")
        raise subprocess.TimeoutExpired(cmd, 300)

    _fake_windows(monkeypatch, run_blank)
    with pytest.raises(e2e.SetupError, match="installer timed out after 300s; no install log$"):
        try:
            e2e.unpack(f, tmp_path / "work2" / "unpacked")
        finally:
            monkeypatch.setattr(e2e.os, "name", REAL_OS_NAME)


def test_setup_exe_timeout_without_log_reports_fallback(tmp_path, monkeypatch):
    f = tmp_path / "activitywatch-v0.14.3-windows-x86_64-setup.exe"
    f.write_bytes(b"")
    out = tmp_path / "work" / "unpacked"

    def fake_run(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 300)

    _fake_windows(monkeypatch, fake_run)
    with pytest.raises(e2e.SetupError, match="installer timed out after 300s; no install log"):
        try:
            e2e.unpack(f, out)
        finally:
            monkeypatch.setattr(e2e.os, "name", REAL_OS_NAME)


def test_deb_refuses_a_system_install_without_the_opt_in(tmp_path, monkeypatch):
    f = tmp_path / "activitywatch-tauri-v0.14.3-linux-x86_64.deb"
    f.write_bytes(b"")
    monkeypatch.setattr(e2e.sys, "platform", "linux")
    monkeypatch.setattr(e2e.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.delenv("AW_E2E_ALLOW_SYSTEM_INSTALL", raising=False)
    with pytest.raises(e2e.SetupError, match="AW_E2E_ALLOW_SYSTEM_INSTALL"):
        e2e.unpack(f, tmp_path / "out")


@pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX symlinks and geteuid")
def test_deb_installs_then_links_the_entry_point(tmp_path, monkeypatch):
    f = tmp_path / "activitywatch-tauri-v0.14.3-linux-x86_64.deb"
    f.write_bytes(b"")
    exe = tmp_path / "usr" / "bin" / "aw-tauri"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    exe.chmod(0o755)
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        out = ""
        if "dpkg-deb" in cmd:
            if "--extract" in cmd:
                preset = Path(cmd[-1]) / "usr" / "share" / "activitywatch" / "webui.js"
                preset.parent.mkdir(parents=True)
                preset.write_bytes(e2e.RESEARCH_PRESET_ID)
            else:
                out = "aw-tauri\n"
        elif "dpkg" in cmd:
            out = f"/usr/bin\n{exe}\n"
        return subprocess.CompletedProcess(cmd, 0, out, "")

    monkeypatch.setattr(e2e.sys, "platform", "linux")
    monkeypatch.setattr(e2e.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setenv("AW_E2E_ALLOW_SYSTEM_INSTALL", "1")
    monkeypatch.setattr(e2e.subprocess, "run", run)
    root = e2e.unpack(f, tmp_path / "out")
    download, install = [c for c in calls if "apt-get" in c]
    assert "--download-only" in download and "--download-only" not in install
    assert install[-2:] == ["-y", str(f.resolve())]
    assert (root / "installed" / "aw-tauri").resolve() == exe.resolve()
    assert e2e.find_entrypoint(root, "tauri").name == "aw-tauri"
    assert e2e.bundle_contains(root, e2e.RESEARCH_PRESET_ID)


@pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX geteuid")
def test_deb_install_failure_reports_apt_output(tmp_path, monkeypatch):
    f = tmp_path / "activitywatch-v0.14.3-linux-x86_64.deb"
    f.write_bytes(b"")

    def run(cmd, **kw):
        if "apt-get" in cmd:
            return subprocess.CompletedProcess(cmd, 100, "E: Unable to locate package\n")
        return subprocess.CompletedProcess(cmd, 0, "activitywatch\n", "")

    monkeypatch.setattr(e2e.sys, "platform", "linux")
    monkeypatch.setattr(e2e.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setenv("AW_E2E_ALLOW_SYSTEM_INSTALL", "1")
    monkeypatch.setattr(e2e.subprocess, "run", run)
    with pytest.raises(e2e.SetupError, match="apt-get install --download-only exited 100.*Unable to locate"):
        e2e.unpack(f, tmp_path / "out")


def _fake_apt(tmp_path, monkeypatch, script):
    """Put an `apt-get` on PATH that logs its arguments, then runs `script`; return package and log."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "apt.log"
    for name, body in {
        "apt-get": f'echo "$@" >> "{log}"\n{script}',
        "sudo": 'shift\nexec "$@"',  # drops -n
        "dpkg-deb": "echo activitywatch",
    }.items():
        exe = bin_dir / name
        exe.write_text(f"#!/bin/sh\n{body}\n")
        exe.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    package = tmp_path / "activitywatch-v0.14.3-linux-x86_64.deb"
    package.write_bytes(b"")
    return package, log


linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="needs coreutils timeout")


@linux_only
def test_stalled_apt_is_stopped_and_retried(tmp_path, monkeypatch):
    # The first call hangs, the second works.
    package, log = _fake_apt(
        tmp_path, monkeypatch, f'echo $$ >> "{tmp_path}/pids"\n[ $(wc -l < "{tmp_path}/pids") -gt 1 ] || exec sleep 60'
    )
    e2e._apt_install(package, "--download-only", limit=1, attempts=3)
    assert len(log.read_text().splitlines()) == 2
    stalled_pid = int((tmp_path / "pids").read_text().split()[0])
    with pytest.raises(ProcessLookupError):  # still running, it would hold the package lock
        os.kill(stalled_pid, 0)


@linux_only
def test_apt_that_keeps_stalling_reports_where_it_stopped(tmp_path, monkeypatch):
    package, log = _fake_apt(tmp_path, monkeypatch, 'echo "Get:7 http://mirror libfoo"\necho "W: slow" >&2\nexec sleep 60')
    with pytest.raises(e2e.SetupError, match=r"timed out after 1s \(attempt 2 of 2\); Get:7 http://mirror libfoo \| W: slow"):
        e2e._apt_install(package, limit=1, attempts=2)
    assert len(log.read_text().splitlines()) == 2


@linux_only
def test_apt_that_ignores_the_stop_signal_is_killed_and_retried(tmp_path, monkeypatch):
    monkeypatch.setattr(e2e, "APT_KILL_AFTER_S", 1)
    package, log = _fake_apt(tmp_path, monkeypatch, f"trap '' TERM\necho $$ >> '{tmp_path}/pids'\nexec sleep 60")
    with pytest.raises(e2e.SetupError, match=r"timed out after 1s \(attempt 2 of 2\)"):
        e2e._apt_install(package, limit=1, attempts=2)
    pids = [int(pid) for pid in (tmp_path / "pids").read_text().split()]
    assert len(pids) == 2
    for pid in pids:
        # `timeout` killed itself too, so init collects the process when it gets to
        # it; until then it is a zombie (Z), which holds no lock.
        try:
            state = Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1][0]
        except (FileNotFoundError, ProcessLookupError):
            continue
        assert state in "ZX"


@linux_only
def test_apt_killed_by_something_else_is_not_called_a_stall(tmp_path, monkeypatch):
    package, log = _fake_apt(tmp_path, monkeypatch, "echo Unpacking\nkill -9 $$")
    with pytest.raises(e2e.SetupError, match=r"exited (137|-9); Unpacking"):
        e2e._apt_install(package, limit=60, attempts=3)
    assert len(log.read_text().splitlines()) == 1


@linux_only
def test_failed_deb_install_is_not_retried_and_lands_in_the_json_report(tmp_path, monkeypatch):
    import json

    # The download works, the install breaks.
    package, log = _fake_apt(
        tmp_path, monkeypatch, 'case "$*" in *--download-only*) exit 0;; esac\necho "E: dpkg was interrupted" >&2\nexit 100'
    )
    report = tmp_path / "report.json"
    monkeypatch.setattr(e2e, "port_in_use", lambda p: False)
    monkeypatch.setenv("AW_E2E_ALLOW_SYSTEM_INSTALL", "1")
    code = e2e.main([str(package), "--workdir", str(tmp_path / "work"), "--report", str(report), "--port", "5999"])
    assert code == 2
    data = json.loads(report.read_text(encoding="utf-8"))
    assert data["passed"] is False
    assert "apt-get install exited 100; E: dpkg was interrupted" in data["setup_error"]
    assert len(log.read_text().splitlines()) == 2


@pytest.mark.parametrize(
    "status,content_type,served",
    [
        (200, "text/csv; charset=utf-8", True),
        (200, "", True),
        (200, "text/html; charset=utf-8", False),  # web UI fallback page, not an export
        (403, "text/plain", False),
        (404, "application/json", False),
    ],
)
def test_serves_export(status, content_type, served):
    assert e2e.serves_export(status, content_type) is served


def test_output_tail_returns_last_lines(tmp_path):
    log = tmp_path / "out.log"
    log.write_text("".join(f"line {i}\n" for i in range(100)))
    assert e2e.output_tail(log, lines=2) == ["line 98", "line 99"]
    assert e2e.output_tail(tmp_path / "missing.log") == []


def test_untouched_standard_install_has_no_changes(tmp_path):
    # The AFK driver config lands under the standard dirs before the snapshot.
    e2e.write_afk_config(tmp_path, 20)
    e2e.seed_standard_install(tmp_path, platform="linux")
    before = e2e.snapshot_standard_dirs(tmp_path)
    (tmp_path / ".local" / "share" / "activitywatch-research").mkdir()
    assert e2e.snapshot_changes(before, e2e.snapshot_standard_dirs(tmp_path)) == []


@pytest.mark.skipif(sys.platform == "win32", reason="Windows does not seed an isolated standard install")
def test_reused_research_workdir_writes_fresh_setup_report(tmp_path, monkeypatch):
    import json

    entry = tmp_path / "bundle" / "activitywatch" / "aw-qt"
    entry.parent.mkdir(parents=True)
    entry.touch()
    entry.chmod(0o755)
    workdir = tmp_path / "work"
    home = workdir / "home"
    e2e.seed_standard_install(home)
    before = e2e.snapshot_standard_dirs(home)
    report_path = tmp_path / "report.json"
    report_path.write_text('{"passed": true, "previous_run": true}')
    monkeypatch.setattr(e2e, "port_in_use", lambda port: False)
    def unexpected_launch(*args, **kwargs):
        pytest.fail("a reused research seed must be rejected before launch")
    monkeypatch.setattr(e2e, "launch", unexpected_launch)
    assert e2e.main([
        str(tmp_path / "bundle"), "--edition", "research", "--workdir", str(workdir),
        "--report", str(report_path),
    ]) == 2
    report = json.loads(report_path.read_text())
    assert report["passed"] is False
    assert "fresh --workdir" in report["setup_error"]
    assert "previous_run" not in report
    assert e2e.snapshot_standard_dirs(home) == before


def test_reused_workdir_cannot_launch_a_module_dropped_from_the_bundle(tmp_path, monkeypatch):
    import json

    archive = tmp_path / "activitywatch-v0.14.3-linux-x86_64.zip"
    workdir = tmp_path / "work"
    module = workdir / "unpacked" / "activitywatch" / "aw-server" / "aw-server"
    report_path = tmp_path / "report.json"

    def build(*names):
        with zipfile.ZipFile(archive, "w") as zf:
            for name in names:
                info = zipfile.ZipInfo(name)
                info.external_attr = (stat.S_IFREG | 0o755) << 16
                zf.writestr(info, "#!/bin/sh\n")

    module_at_launch = []

    def fake_launch(*args, **kwargs):
        module_at_launch.append(module.is_file())
        raise e2e.SetupError("stop at launch")

    monkeypatch.setattr(e2e, "port_in_use", lambda port: False)
    monkeypatch.setattr(e2e.shutil, "which", lambda command: None)  # stdlib extraction, as on Windows
    monkeypatch.setattr(e2e, "launch", fake_launch)
    argv = [str(archive), "--workdir", str(workdir), "--report", str(report_path)]
    build("activitywatch/aw-qt", "activitywatch/aw-server/aw-server")
    e2e.main(argv)
    build("activitywatch/aw-qt")

    assert e2e.main(argv) == 2
    assert module_at_launch == [True]  # the second run never reached launch
    assert "fresh --workdir" in json.loads(report_path.read_text())["setup_error"]
    assert module.is_file()  # the first run's files are left in place


def test_standard_install_writes_are_reported(tmp_path):
    e2e.seed_standard_install(tmp_path, platform="darwin")
    server = tmp_path / "Library" / "Application Support" / "activitywatch" / "aw-server"
    before = e2e.snapshot_standard_dirs(tmp_path)
    db = server / "peewee-sqlite.v2.db"
    db.write_bytes(db.read_bytes() + b"x")
    (server / "new.db").write_bytes(b"")
    (tmp_path / ".cache" / "activitywatch").mkdir(parents=True)
    prefix = "Library/Application Support/activitywatch/aw-server"
    assert e2e.snapshot_changes(before, e2e.snapshot_standard_dirs(tmp_path)) == [
        "created .cache/activitywatch",
        f"created {prefix}/new.db",
        f"modified {prefix}/peewee-sqlite.v2.db",
    ]


def test_research_checks_report_an_imported_standard_bucket(tmp_path, monkeypatch):
    responses = {
        "base/info": {"profile": "research"},
        "base/buckets/": {e2e.SENTINEL_BUCKET: {}},
    }
    monkeypatch.setattr(e2e, "get_json", lambda url: responses[url])
    monkeypatch.setattr(e2e.urllib.request, "urlopen", lambda url, timeout: io.BytesIO(b"{}"))
    (tmp_path / "home" / "activitywatch-research").mkdir(parents=True)
    result = e2e.research_checks("base", tmp_path, tmp_path / "home", {})
    imported = "research server imported the standard install's history"
    assert (imported in result["failures"]) == (os.name != "nt")


@pytest.mark.skipif(os.name == "nt", reason="Windows known folders do not follow the isolated home")
@pytest.mark.parametrize("has_database", [False, True])
def test_research_storage_requires_server_database_not_harness_config(tmp_path, monkeypatch, has_database):
    home = tmp_path / "home"
    e2e.write_afk_config(home, 5)
    if has_database:
        db = home / ".local" / "share" / "activitywatch-research" / "aw-server-rust" / "sqlite.db"
        db.parent.mkdir(parents=True)
        db.write_bytes(b"server-created database")
    responses = {"base/info": {"profile": "research"}, "base/buckets/": {}}
    monkeypatch.setattr(e2e, "get_json", lambda url: responses[url])
    monkeypatch.setattr(e2e.urllib.request, "urlopen", lambda url, timeout: io.BytesIO(b"{}"))
    monkeypatch.setattr(e2e, "bundle_contains", lambda *_: True)
    result = e2e.research_checks("base", tmp_path, home, {})
    assert bool(result["failures"]) is not has_database
    if not has_database:
        assert "database" in result["failures"][0]


def test_failed_run_reports_entry_point_output(tmp_path, monkeypatch):
    entry = tmp_path / "bundle" / "activitywatch" / "aw-qt"
    entry.parent.mkdir(parents=True)
    entry.write_text("#!/bin/sh\necho 'aw-qt: error while loading shared libraries: libfoo.so.0'\nexit 127\n")
    entry.chmod(0o755)
    if os.name == "nt":
        pytest.skip("shell-script entry point")
    monkeypatch.setattr(e2e, "port_in_use", lambda port: False)
    args = e2e.parse_args(
        [str(tmp_path / "bundle"), "--app", "qt", "--port", "5999", "--startup-timeout", "3",
         "--workdir", str(tmp_path / "work"), "--shutdown-timeout", "2"]
    )
    report = e2e.run(args)
    assert report["passed"] is False
    assert any("libfoo.so.0" in line for line in report["entrypoint_output_tail"])


def _tar_with(tmp_path, name, **attrs):
    import io
    import tarfile

    archive = tmp_path / "a.tar.gz"
    with tarfile.open(archive, "w:gz") as tf:
        info = tarfile.TarInfo(name)
        for k, v in attrs.items():
            setattr(info, k, v)
        data = b"x" if info.isfile() else b""
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    return archive


@pytest.mark.parametrize(
    "name,attrs",
    [
        ("../escape.txt", {}),
        ("link", {"type": __import__("tarfile").SYMTYPE, "linkname": "../../etc/passwd"}),
    ],
)
def test_tar_members_outside_the_destination_are_refused(tmp_path, name, attrs):
    archive = _tar_with(tmp_path, name, **attrs)
    with pytest.raises(e2e.SetupError):
        e2e.unpack(archive, tmp_path / "out")
    assert not (tmp_path / "escape.txt").exists()


def test_tar_members_inside_the_destination_extract(tmp_path):
    archive = _tar_with(tmp_path, "activitywatch/aw-qt")
    root = e2e.unpack(archive, tmp_path / "out")
    assert (root / "activitywatch" / "aw-qt").read_bytes() == b"x"


def test_tar_without_extraction_filters_is_refused(tmp_path, monkeypatch):
    # No unfiltered fallback: an interpreter without the "data" filter is a setup error.
    import tarfile

    monkeypatch.delattr(tarfile, "data_filter", raising=False)
    with pytest.raises(e2e.SetupError, match="extraction filters"):
        e2e.unpack(_tar_with(tmp_path, "activitywatch/aw-qt"), tmp_path / "out")
    assert not (tmp_path / "out" / "activitywatch").exists()


def test_parse_ps_names_keeps_full_command_lines():
    out = "  101 /tmp/x/aw-tauri --flag\n  102 aw-watcher-afk\n junk\n"
    assert e2e.parse_ps_names(out) == {101: "/tmp/x/aw-tauri --flag", 102: "aw-watcher-afk"}


def _runtime_like_entry(tmp_path):
    # Stands in for the AppImage runtime under APPIMAGE_EXTRACT_AND_RUN: it forks
    # the app, waits for it, and dies on SIGTERM without passing it on.
    entry = tmp_path / "app.AppImage"
    entry.write_text("#!/bin/sh\nsleep 60 &\nwait\n")
    entry.chmod(0o755)
    proc = e2e.launch(entry, "tauri", dict(os.environ), tmp_path / "out.log", gui=True)
    deadline = time.monotonic() + 10
    while not e2e.children_of(proc.pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert e2e.children_of(proc.pid), "the stand-in runtime never started its app"
    return proc


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
def test_sigterm_to_appimage_runtime_orphans_the_app(tmp_path):
    proc = _runtime_like_entry(tmp_path)
    result = e2e.shutdown(proc, timeout=3)
    assert result["entry_exited"] and len(result["surviving_children"]) == 1
    assert "sleep" in next(iter(result["surviving_commands"].values()))


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
def test_appimage_shutdown_signals_the_app_not_the_runtime(tmp_path):
    proc = _runtime_like_entry(tmp_path)
    result = e2e.shutdown(proc, timeout=5, appimage=True)
    assert "sleep" in next(iter(result["signalled"].values()))
    assert result["entry_exited"] and result["surviving_children"] == []


def _setpgrp_app_entry(tmp_path, module=False):
    # Reproduces the CI failure on #1602's AppImage leg: the runtime forks aw-qt,
    # aw-qt calls setpgrp() (so it leaves the runtime's process group), stops its
    # modules on SIGTERM but keeps running (stuck in the no-system-tray dialog).
    app = tmp_path / "app.py"
    app.write_text(
        "import os, pathlib, signal, subprocess, sys, time\n"
        "os.setpgrp()\n"
        "signal.signal(signal.SIGTERM, lambda *a: (pathlib.Path(sys.argv[1]) / 'stopped').touch())\n"
        + ("subprocess.Popen(['sleep', '60'], preexec_fn=lambda: signal.signal(signal.SIGTERM, signal.SIG_IGN))\n" if module else "")
        + "(pathlib.Path(sys.argv[1]) / 'ready').touch()\n"
        "while True: time.sleep(0.1)\n"
    )
    entry = tmp_path / "app.AppImage"
    entry.write_text(f'#!/bin/sh\n"{sys.executable}" "{app}" "{tmp_path}" &\nwait\n')
    entry.chmod(0o755)
    proc = e2e.launch(entry, "tauri", dict(os.environ), tmp_path / "out.log", gui=True)
    deadline = time.monotonic() + 10
    while not (tmp_path / "ready").exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert (tmp_path / "ready").exists(), (tmp_path / "out.log").read_text()
    return proc


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
def test_appimage_shutdown_kills_an_app_that_left_the_runtimes_group(tmp_path):
    proc = _setpgrp_app_entry(tmp_path)
    (app_pid,) = e2e.children_of(proc.pid)
    result = e2e.shutdown(proc, timeout=1, appimage=True)
    assert (tmp_path / "stopped").exists()  # it got the SIGTERM, and ignored it
    assert app_pid in result["process_groups"]
    assert result["entry_exited"] is False and result["surviving_children"] == []
    assert app_pid in result["killed"] and result["still_running"] == {}
    assert not e2e.pid_exists(app_pid), "the app outlived shutdown() and would hold aw-qt's lock"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
def test_appimage_shutdown_sees_modules_in_the_apps_own_group(tmp_path):
    proc = _setpgrp_app_entry(tmp_path, module=True)
    result = e2e.shutdown(proc, timeout=1, appimage=True)
    assert len(result["surviving_children"]) == 1, result
    assert "sleep" in next(iter(result["surviving_commands"].values()))
    assert result["still_running"] == {}


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX processes")
def test_restart_waits_for_the_previous_instance_and_names_it(tmp_path):
    old = subprocess.Popen(["sleep", "60"])
    try:
        args = argparse.Namespace(shutdown_timeout=1, startup_timeout=1, no_gui=False, edition="standard")
        result = e2e.restart_check(
            tmp_path / "aw-qt", "qt", {}, tmp_path / "out.log", _free_port(), {"b": []}, args,
            previous={"signalled": {old.pid: "aw-qt --verbose"}, "still_running": {}},
        )
        assert result["failures"] == [
            f"previous instance still running 1s after SIGTERM and SIGKILL (PID {old.pid}: "
            f"{e2e.process_names([old.pid])[old.pid]}); cannot restart"
        ]
        assert not (tmp_path / "out.log").exists()  # never launched on top of it
    finally:
        old.kill()
        old.wait()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX processes")
def test_restart_starts_once_the_previous_instance_is_gone(tmp_path, monkeypatch):
    old = subprocess.Popen(["sleep", "0.3"])
    launched = []

    def fake_launch(*a, **k):
        launched.append(e2e.pid_exists(old.pid) and old.poll() is None)
        raise OSError("stop here")

    monkeypatch.setattr(e2e, "launch", fake_launch)
    args = argparse.Namespace(shutdown_timeout=5, startup_timeout=1, no_gui=False, edition="standard")
    reaper = __import__("threading").Thread(target=old.wait)
    reaper.start()
    with pytest.raises(OSError):
        e2e.restart_check(
            tmp_path / "aw-qt", "qt", {}, tmp_path / "out.log", _free_port(), {"b": []}, args,
            previous={"signalled": {old.pid: "aw-qt"}},
        )
    reaper.join()
    assert launched == [False]


@pytest.mark.skipif(sys.platform != "linux", reason="Linux AppImage launcher")
def test_packaged_qt_apprun_forwards_shutdown_to_the_app(tmp_path):
    import signal

    # Execute the real packaging script's AppRun generation, not a copy of it.
    package = SCRIPT.parents[1] / "package" / "package-appimage.sh"
    generate = package.read_text().split("# create AppRun\n", 1)[1].split("# build appimage", 1)[0]
    appdir = tmp_path / "activitywatch"
    appdir.mkdir()
    subprocess.run(["bash", "-ec", generate, str(package)], cwd=tmp_path, check=True)
    app = appdir / "aw-qt"
    app.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, signal, sys, time\n"
        "root = pathlib.Path(__file__).parent\n"
        "def stop(*args):\n"
        "    (root / 'stopped').touch()\n"
        "    sys.exit(0)\n"
        "signal.signal(signal.SIGTERM, stop)\n"
        "(root / 'ready').touch()\n"
        "while True: time.sleep(0.1)\n"
    )
    app.chmod(0o755)
    runtime = tmp_path / "qt.AppImage"
    runtime.write_text(f'#!/bin/sh\n"{appdir / "AppRun"}" "$@" &\nwait\n')
    runtime.chmod(0o755)
    proc = e2e.launch(runtime, "qt", dict(os.environ), tmp_path / "out.log", gui=True)
    try:
        deadline = time.monotonic() + 10
        while not (appdir / "ready").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert (appdir / "ready").exists(), (tmp_path / "out.log").read_text()
        result = e2e.shutdown(proc, timeout=2, appimage=True)
        assert (appdir / "stopped").exists(), result
        assert result["entry_exited"] and result["surviving_children"] == []
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass  # successful shutdown already removed the process group
        proc.wait(timeout=10)


def _ev(start, duration, title):
    from datetime import datetime, timezone

    ts = datetime.fromtimestamp(start, tz=timezone.utc).isoformat()
    return {"timestamp": ts, "duration": duration, "data": {"app": "xterm", "title": title}}


T0 = 1_765_000_000.0
DRIVER_LOG = [
    {"title": "a", "at": T0},
    {"title": "b", "at": T0 + 10},
    {"title": None, "at": T0 + 20},
]


def test_window_events_matching_the_driver_log_pass():
    events = [_ev(T0 + 0.4, 9.5, "a"), _ev(T0 + 10.3, 9.0, "b")]
    assert e2e.check_window_events(events, DRIVER_LOG) == []


def test_window_events_missing_a_focused_title_fail():
    events = [_ev(T0 + 0.4, 19.5, "a")]
    failures = e2e.check_window_events(events, DRIVER_LOG)
    assert len(failures) == 1 and "'b'" in failures[0]


def test_window_event_outside_the_focus_interval_does_not_count():
    # A 'b' event an hour later is not evidence that 'b' was seen when focused.
    events = [_ev(T0 + 0.4, 9.5, "a"), _ev(T0 + 3600, 9.0, "b")]
    assert any("'b'" in f for f in e2e.check_window_events(events, DRIVER_LOG))


def test_negative_and_overlapping_window_events_fail():
    events = [_ev(T0, 15.0, "a"), _ev(T0 + 2, 9.0, "b"), _ev(T0 + 12, -1.0, "b")]
    failures = e2e.check_window_events(events, DRIVER_LOG)
    assert any("negative duration" in f for f in failures)
    assert any("overlap" in f for f in failures)


def test_window_event_starting_well_after_its_focus_fails():
    # 4s after the 'b' interval ends is a timing error, not poll rounding.
    events = [_ev(T0 + 0.4, 9.5, "a"), _ev(T0 + 24, 5.0, "b")]
    assert any("'b'" in f for f in e2e.check_window_events(events, DRIVER_LOG))


def test_research_window_events_cover_focus_without_titles():
    # Research builds record "excluded" in place of raw titles.
    events = [_ev(T0 + 0.4, 9.5, "excluded"), _ev(T0 + 10.3, 9.0, "excluded")]
    assert e2e.check_window_events(events, DRIVER_LOG, titles_recorded=False) == []
    # The same events fail the standard check: they carry no driven title.
    assert len(e2e.check_window_events(events, DRIVER_LOG)) == 2


def test_research_window_events_with_raw_titles_leak():
    events = [_ev(T0 + 0.4, 9.5, "a"), _ev(T0 + 10.3, 9.0, "excluded")]
    failures = e2e.check_window_events(events, DRIVER_LOG, titles_recorded=False)
    assert failures == ["research build recorded raw window titles: a"]


def test_research_window_gap_still_fails():
    events = [_ev(T0 + 0.4, 5.0, "excluded")]
    failures = e2e.check_window_events(events, DRIVER_LOG, titles_recorded=False)
    assert len(failures) == 2
    assert any("'a' focus" in failure for failure in failures)
    assert any("'b' focus" in failure for failure in failures)


@pytest.mark.parametrize("titles_recorded", [True, False])
@pytest.mark.parametrize("start,duration", [(0, 0.1), (9.5, 0.1), (4, 0.1)])
def test_window_tiny_overlap_does_not_prove_sustained_activity(titles_recorded, start, duration):
    title = "a" if titles_recorded else "excluded"
    events = [_ev(T0 + start, duration, title), _ev(T0 + 10, 10, "b" if titles_recorded else "excluded")]
    failures = e2e.check_window_events(events, DRIVER_LOG, titles_recorded=titles_recorded)
    assert len(failures) == 1 and "'a' focus" in failures[0]


def test_window_union_of_adjacent_spans_covers_the_focus_interior():
    events = [_ev(T0 + 0.5, 4.5, "a"), _ev(T0 + 5, 4.5, "a"), _ev(T0 + 10.5, 9, "b")]
    assert e2e.check_window_events(events, DRIVER_LOG) == []


def test_window_gap_in_focus_interior_is_not_covered():
    events = [_ev(T0, 3, "a"), _ev(T0 + 7, 3, "a"), _ev(T0 + 10, 10, "b")]
    failures = e2e.check_window_events(events, DRIVER_LOG)
    assert len(failures) == 1 and "'a' focus" in failures[0]


@pytest.mark.parametrize("length", [3.0, 4.0])
def test_focus_too_short_for_boundary_slack_is_not_silently_accepted(length):
    log = [{"title": "a", "at": T0}, {"title": None, "at": T0 + length}]
    failures = e2e.check_window_events([_ev(T0, length, "a")], log)
    assert len(failures) == 1 and "too short" in failures[0]



def test_window_event_timestamps_with_nanoseconds_parse():
    assert e2e._iso_to_epoch("2026-12-09T15:00:00.123456789+00:00") == pytest.approx(
        e2e._iso_to_epoch("2026-12-09T15:00:00.123456Z"), rel=0, abs=1e-6
    )


def test_window_driver_refuses_without_a_display(monkeypatch):
    monkeypatch.delenv("DISPLAY", raising=False)
    with pytest.raises(e2e.SetupError):
        e2e.drive_windows_x11(["a"], 1.0)


def _afk(start, duration, status):
    from datetime import datetime, timezone

    ts = datetime.fromtimestamp(start, tz=timezone.utc).isoformat()
    return {"timestamp": ts, "duration": duration, "data": {"status": status}}


AFK_LOG = [
    {"title": "not-afk", "at": T0},
    {"title": "afk", "at": T0 + 10},
    {"title": "not-afk", "at": T0 + 40},
    {"title": None, "at": T0 + 50},
]


def test_afk_events_following_the_schedule_pass():
    # The watcher backdates afk to the last input, so afk starts at ~T0+10.
    events = [_afk(T0 - 5, 15.0, "not-afk"), _afk(T0 + 10, 30.5, "afk"), _afk(T0 + 40.5, 9.5, "not-afk")]
    assert e2e.check_afk_events(events, AFK_LOG, timeout=15) == []


def test_afk_transition_allows_a_delayed_poll_after_input_resumes():
    events = [
        _afk(T0 - 5, 15.0, "not-afk"),
        _afk(T0 + 10, 33.0, "afk"),
        _afk(T0 + 43, 7.0, "not-afk"),
    ]
    assert e2e.check_afk_events(events, AFK_LOG, timeout=15) == []


def test_setup_error_creates_report_parent_directory(tmp_path):
    import json

    report = tmp_path / "reports" / "nested" / "result.json"
    code = e2e.main([str(tmp_path / "missing.zip"), "--report", str(report)])
    assert code == 2
    data = json.loads(report.read_text())
    assert data["passed"] is False
    assert "artifact not found" in data["setup_error"]


@pytest.mark.parametrize("continuous_status", ["not-afk", "afk"])
def test_afk_contradictory_statuses_cannot_satisfy_the_schedule(continuous_status):
    events = [
        _afk(T0 - 5, 15.0, "not-afk"),
        _afk(T0 + 10, 30.5, "afk"),
        _afk(T0 + 40.5, 9.5, "not-afk"),
        _afk(T0, 50.0, continuous_status),
    ]
    failures = e2e.check_afk_events(events, AFK_LOG, timeout=15)
    assert any("contradictory" in f for f in failures)


def test_afk_contradictory_status_during_phase_is_rejected():
    events = [_afk(T0 - 5, 55, "not-afk"), _afk(T0 + 10, 30, "afk")]
    failures = e2e.check_afk_events(events, AFK_LOG, timeout=15)
    assert any("contradictory" in failure for failure in failures)


def test_afk_sliver_events_do_not_satisfy_a_phase():
    # A watcher that records an instant of the right status and stops must not pass.
    events = [_afk(T0 - 5, 0.0, "not-afk"), _afk(T0 + 10, 0.0, "afk"), _afk(T0 + 40.5, 0.0, "not-afk")]
    failures = e2e.check_afk_events(events, AFK_LOG, timeout=15)
    assert any("no 'afk' afk event covering" in f for f in failures)
    assert any("no 'not-afk' afk event covering" in f for f in failures)


def test_afk_events_split_by_a_heartbeat_still_cover_the_phase():
    events = [_afk(T0 - 5, 15.0, "not-afk"), _afk(T0 + 10, 15.0, "afk"), _afk(T0 + 25, 15.5, "afk"), _afk(T0 + 40.5, 9.5, "not-afk")]
    assert e2e.check_afk_events(events, AFK_LOG, timeout=15) == []


def test_afk_never_declared_fails():
    events = [_afk(T0 - 5, 55.0, "not-afk")]
    failures = e2e.check_afk_events(events, AFK_LOG, timeout=15)
    assert len(failures) == 1 and "'afk'" in failures[0]


def test_afk_stuck_after_input_resumes_fails():
    events = [_afk(T0 - 5, 15.0, "not-afk"), _afk(T0 + 10, 40.0, "afk")]
    failures = e2e.check_afk_events(events, AFK_LOG, timeout=15)
    assert len(failures) == 1 and "'not-afk'" in failures[0]


def test_idle_phase_shorter_than_the_timeout_is_reported():
    log = [{"title": "afk", "at": T0}, {"title": None, "at": T0 + 10}]
    assert "too short" in e2e.check_afk_events([], log, timeout=15)[0]


def test_afk_config_is_written_for_both_editions(tmp_path):
    *paths, awatcher = e2e.write_afk_config(tmp_path, 15)
    # activitywatch-default: aw-tauri starts the Python watchers (macOS/Windows)
    # under the "default" profile.
    assert {p.parts[-3] for p in paths} == {"activitywatch", "activitywatch-research", "activitywatch-default"}
    assert all("timeout = 15\n" in p.read_text() for p in paths)
    # Linux Tauri bundles run aw-awatcher, which reads only its own config.
    assert awatcher == tmp_path / ".config" / "awatcher" / "config.toml"
    assert "idle-timeout-seconds = 15\n" in awatcher.read_text()


def test_afk_config_also_lands_in_the_windows_known_folder(tmp_path):
    local = tmp_path / "Local"
    paths = e2e.write_afk_config(tmp_path / "home", 15, local_appdata=local)
    std = local / "activitywatch" / "activitywatch" / "aw-watcher-afk" / "aw-watcher-afk.toml"
    research = local / "activitywatch-research" / "activitywatch-research" / "aw-watcher-afk" / "aw-watcher-afk.toml"
    tauri = local / "activitywatch-default" / "activitywatch-default" / "aw-watcher-afk" / "aw-watcher-afk.toml"
    assert std in paths and research in paths and tauri in paths
    assert "timeout = 15\n" in research.read_text()
    # aw-awatcher stays last so callers can still unpack it.
    assert paths[-1].name == "config.toml"


def test_afk_config_leaves_the_real_localappdata_alone_by_default(tmp_path, monkeypatch):
    real = tmp_path / "real-local"
    monkeypatch.setenv("LOCALAPPDATA", str(real))
    paths = e2e.write_afk_config(tmp_path / "home", 15)
    assert not real.exists()
    assert all(tmp_path / "home" in p.parents for p in paths)


def test_known_folder_afk_config_is_restored_after_the_run(tmp_path):
    local = tmp_path / "Local"
    existing, created_a, created_b = e2e.afk_config_paths_under(local)
    existing.parent.mkdir(parents=True)
    existing.write_text("[aw-watcher-afk]\ntimeout = 180\n")
    backup = e2e.backup_files(e2e.afk_config_paths_under(local))
    e2e.write_afk_config(tmp_path / "home", 15, local_appdata=local)
    assert "timeout = 15\n" in existing.read_text()
    assert e2e.restore_files(backup) == []
    assert existing.read_text() == "[aw-watcher-afk]\ntimeout = 180\n"
    # Files and dirs the run created are gone; the user's own dirs stay.
    assert not created_a.exists() and not (local / "activitywatch-research").exists()
    assert not created_b.exists() and not (local / "activitywatch-default").exists()
    assert existing.parent.is_dir()


def test_run_restores_known_folder_files_when_it_fails(tmp_path, monkeypatch):
    target = tmp_path / "Local" / "aw.toml"
    target.parent.mkdir()
    target.write_text("user")

    def failing_run(args, backup):
        backup.extend(e2e.backup_files([target]))
        target.write_text("harness")
        raise e2e.SetupError("boom")

    monkeypatch.setattr(e2e, "_run", failing_run)
    with pytest.raises(e2e.SetupError):
        e2e.run(argparse.Namespace())
    assert target.read_text() == "user"


def test_afk_config_is_written_where_macos_looks(tmp_path, monkeypatch):
    monkeypatch.setattr(e2e.sys, "platform", "darwin")
    paths = e2e.write_afk_config(tmp_path, 15)
    want = tmp_path / "Library" / "Application Support" / "activitywatch-research" / "aw-watcher-afk" / "aw-watcher-afk.toml"
    assert want in paths and "timeout = 15\n" in want.read_text()
    tauri = tmp_path / "Library" / "Application Support" / "activitywatch-default" / "aw-watcher-afk" / "aw-watcher-afk.toml"
    assert tauri in paths


def test_afk_schedule_is_input_idle_input(monkeypatch):
    slept = []
    monkeypatch.setattr(e2e.time, "sleep", slept.append)
    bursts = []
    log = e2e._afk_schedule(bursts.append, timeout=20, active=10, margin=15)
    assert [step["title"] for step in log] == ["not-afk", "afk", "not-afk", None]
    assert bursts == [10, 10]
    assert slept == [35]


def test_windows_afk_driver_refuses_other_platforms(monkeypatch):
    with monkeypatch.context() as platform:
        platform.setattr(e2e.os, "name", "posix")
        with pytest.raises(e2e.SetupError):
            e2e.drive_afk_windows(20)


@pytest.mark.parametrize("platform,driver", [("linux", "drive_afk_x11"), ("win32", "drive_afk_windows"), ("darwin", "drive_afk_macos")])
def test_afk_activity_dispatches_to_the_native_driver(monkeypatch, platform, driver):
    monkeypatch.setattr(e2e.sys, "platform", platform)
    log = [{"title": "not-afk", "at": 1}, {"title": None, "at": 2}]
    seen = []
    monkeypatch.setattr(e2e, driver, lambda timeout: seen.append(timeout) or log, raising=False)
    monkeypatch.setattr(e2e, "poll_checked_events", lambda *a, **k: ([], []))
    out = e2e.afk_activity("http://x", {"aw-watcher-afk_": ["aw-watcher-afk_h"]}, 20)
    assert seen == [20] and out["failures"] == []


@pytest.mark.parametrize("platform,driver", [("linux", "drive_windows_x11"), ("darwin", "drive_windows_macos"), ("win32", "drive_windows_windows")])
def test_window_activity_dispatches_to_the_native_driver(monkeypatch, platform, driver):
    monkeypatch.setattr(e2e.sys, "platform", platform)
    log = [{"title": "alpha", "at": 1}, {"title": None, "at": 2}]
    calls = []
    monkeypatch.setattr(e2e, driver, lambda titles, dwell: calls.append((titles, dwell)) or log, raising=False)
    monkeypatch.setattr(e2e, "poll_checked_events", lambda *a: ([], []))
    report = e2e.window_activity("http://localhost", {"aw-watcher-window_": ["bucket"]}, 10)
    assert calls == [((e2e.WARMUP_TITLE, *e2e.ACTIVITY_TITLES), 10)]
    assert report["driver_log"] == log


def test_window_activity_skips_the_warmup_focus(monkeypatch):
    # The first focus is the warm-up: a late first title there must not fail.
    monkeypatch.setattr(e2e.sys, "platform", "darwin")
    log = [
        {"title": e2e.WARMUP_TITLE, "at": T0},
        {"title": "alpha", "at": T0 + 10},
        {"title": None, "at": T0 + 20},
    ]
    monkeypatch.setattr(e2e, "drive_windows_macos", lambda titles, dwell: log)
    late = [_ev(T0 + 3, 7, e2e.WARMUP_TITLE), _ev(T0 + 10, 10, "alpha")]
    monkeypatch.setattr(e2e, "poll_checked_events", lambda base, bucket, driven, check: (late, check(late, driven)))
    report = e2e.window_activity("http://localhost", {"aw-watcher-window_": ["bucket"]}, 10)
    assert report["failures"] == []
    assert report["driver_log"][0] == {"title": None, "at": T0, "warmup": True}



def test_window_activity_reports_the_events_it_checked(monkeypatch):
    monkeypatch.setattr(e2e.sys, "platform", "linux")
    monkeypatch.setattr(e2e, "drive_windows_x11", lambda titles, dwell: [{"title": "alpha", "at": 1}, {"title": None, "at": 2}])
    event = {"timestamp": "2026-12-10T05:11:18+00:00", "duration": 9.5, "data": {"title": "alpha", "app": "WindowDriver"}}
    monkeypatch.setattr(e2e, "poll_checked_events", lambda *a: ([event], ["incomplete"]))
    report = e2e.window_activity("http://localhost", {"aw-watcher-window_": ["bucket"]}, 10)
    assert report["events"] == [
        {"timestamp": "2026-12-10T05:11:18+00:00", "duration": 9.5, "title": "alpha", "app": "WindowDriver"}
    ]
    assert report["failures"] == ["incomplete"]

def test_macos_driver_uses_appkit_and_returns_the_focus_log(monkeypatch):
    import json
    import subprocess
    calls = []
    expected = [{"title": "alpha", "at": 1}, {"title": None, "at": 11}]
    def run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        if cmd[0] == "open":
            Path(cmd[cmd.index("--stdout") + 1]).write_text(json.dumps(expected))
        return subprocess.CompletedProcess(cmd, 0, stdout="")
    monkeypatch.setattr(e2e.subprocess, "run", run)
    assert e2e.drive_windows_macos(["alpha"], 10, rounds=1) == expected
    assert calls[0][0][0] == "swiftc"
    assert calls[1][0][-3:] == ["10", "1", "alpha"]
    assert calls[1][0][:3] == ["open", "-W", "-n"]
    assert any(arg.endswith("WindowDriver.app") for arg in calls[1][0])
    assert calls[1][1]["timeout"] > 10


@pytest.mark.parametrize("output", ["not-json", "[]", '[{"title":"alpha","at":1}]'])
def test_macos_driver_refuses_incomplete_logs(monkeypatch, output):
    import subprocess
    def run(cmd, **kwargs):
        if cmd[0] == "open":
            Path(cmd[cmd.index("--stdout") + 1]).write_text(output)
        return subprocess.CompletedProcess(cmd, 0, stdout="")
    monkeypatch.setattr(e2e.subprocess, "run", run)
    with pytest.raises(e2e.SetupError, match="log"):
        e2e.drive_windows_macos(["alpha"], 10, rounds=1)


def test_macos_driver_classifies_focus_failure_as_setup(monkeypatch):
    import subprocess
    def fail(cmd, **kwargs):
        raise subprocess.CalledProcessError(2, cmd, stderr="AppKit did not activate alpha within 10s")
    monkeypatch.setattr(e2e.subprocess, "run", fail)
    with pytest.raises(e2e.SetupError, match="activate"):
        e2e.drive_windows_macos(["alpha"], 10, rounds=1)


def test_windows_driver_runs_the_powershell_script_and_returns_the_focus_log(monkeypatch):
    import json
    import subprocess
    calls = []
    expected = [{"title": "alpha", "at": 1}, {"title": None, "at": 11}]
    def run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(expected), stderr="")
    monkeypatch.setattr(e2e.shutil, "which", lambda name: "powershell" if name == "powershell" else None)
    monkeypatch.setattr(e2e.subprocess, "run", run)
    assert e2e.drive_windows_windows(["alpha"], 10, rounds=1) == expected
    cmd = calls[0][0]
    assert cmd[0] == "powershell" and cmd[-3:] == ["10", "1", "alpha"]
    assert Path(cmd[cmd.index("-File") + 1]).name == "windows_windows.ps1"
    assert Path(cmd[cmd.index("-File") + 1]).is_file()
    assert calls[0][1]["timeout"] > 10


@pytest.mark.parametrize("output", ["not-json", "[]", '[{"title":"alpha","at":1}]'])
def test_windows_driver_refuses_incomplete_logs(monkeypatch, output):
    import subprocess
    monkeypatch.setattr(e2e.shutil, "which", lambda name: "powershell")
    monkeypatch.setattr(
        e2e.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=output, stderr="")
    )
    with pytest.raises(e2e.SetupError, match="log"):
        e2e.drive_windows_windows(["alpha"], 10, rounds=1)


def test_windows_driver_classifies_focus_failure_as_setup(monkeypatch):
    import subprocess
    monkeypatch.setattr(e2e.shutil, "which", lambda name: "powershell")
    monkeypatch.setattr(
        e2e.subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 3, stdout="", stderr="window alpha never became the foreground window"),
    )
    with pytest.raises(e2e.SetupError, match="foreground"):
        e2e.drive_windows_windows(["alpha"], 10, rounds=1)


def test_windows_driver_needs_powershell(monkeypatch):
    monkeypatch.setattr(e2e.shutil, "which", lambda name: None)
    with pytest.raises(e2e.SetupError, match="powershell"):
        e2e.drive_windows_windows(["alpha"], 10, rounds=1)


def test_research_export_leaks_fail(tmp_path, monkeypatch):
    """b4-research Tauri shipped the real hostname and served CSV, as warnings."""
    import io

    home = tmp_path / "home"
    database = home / ".local" / "share" / "activitywatch-research" / "aw-server-rust" / "sqlite.db"
    database.parent.mkdir(parents=True)
    database.write_bytes(b"db")
    monkeypatch.setattr(e2e.socket, "gethostname", lambda: "leaky-host")
    monkeypatch.setattr(e2e, "get_json", lambda url, timeout=3.0: {"profile": "research"})
    monkeypatch.setattr(e2e.urllib.request, "urlopen", lambda url, timeout=30: io.BytesIO(b'{"leaky-host": 1}'))
    monkeypatch.setattr(e2e, "http_status", lambda url, timeout=10.0: (200, "text/csv"))
    monkeypatch.setattr(e2e, "bundle_contains", lambda root, needle: True)
    buckets = {"aw-watcher-afk_": ["aw-watcher-afk_leaky-host"]}

    result = e2e.research_checks("http://127.0.0.1:5667/api/0", tmp_path, home, buckets)

    assert any("real hostname" in f for f in result["failures"])
    assert any("CSV export" in f for f in result["failures"])


def test_refused_research_export_fails(tmp_path, monkeypatch):
    """Linux Tauri stored raw titles until aw-awatcher got the filter: no export at all."""
    import io

    def refuse(url, timeout=30):
        raise e2e.urllib.error.HTTPError(url, 409, "Conflict", {}, io.BytesIO(b"contains unfiltered event data"))

    monkeypatch.setattr(e2e, "get_json", lambda url, timeout=3.0: {"profile": "research"})
    monkeypatch.setattr(e2e.urllib.request, "urlopen", refuse)
    monkeypatch.setattr(e2e, "bundle_contains", lambda root, needle: True)

    result = e2e.research_checks("http://127.0.0.1:5667/api/0", tmp_path, tmp_path, {})

    refused = [f for f in result["failures"] if "refused (409)" in f]
    assert len(refused) == 1 and "unfiltered event data" in refused[0]


def test_other_export_errors_are_not_treated_as_a_refusal(tmp_path, monkeypatch):
    import io

    def broken(url, timeout=30):
        raise e2e.urllib.error.HTTPError(url, 500, "Internal Server Error", {}, io.BytesIO(b""))

    monkeypatch.setattr(e2e, "get_json", lambda url, timeout=3.0: {"profile": "research"})
    monkeypatch.setattr(e2e.urllib.request, "urlopen", broken)
    with pytest.raises(e2e.urllib.error.HTTPError):
        e2e.research_checks("http://127.0.0.1:5667/api/0", tmp_path, tmp_path, {})


def test_research_fails_on_wrong_profile(tmp_path, monkeypatch):
    import io

    monkeypatch.setattr(e2e, "get_json", lambda url, timeout=3.0: {"profile": "default"})
    monkeypatch.setattr(e2e.urllib.request, "urlopen", lambda url, timeout=30: io.BytesIO(b"{}"))
    monkeypatch.setattr(e2e, "bundle_contains", lambda root, needle: True)

    result = e2e.research_checks("http://127.0.0.1:5667/api/0", tmp_path, tmp_path, {})

    assert any("profile" in f for f in result["failures"])


def test_raw_titles_fail_research_window_activity(monkeypatch):
    log = [{"title": "a", "at": T0}, {"title": None, "at": T0 + 10}]
    leak = [_ev(T0, 10, "a")]
    for driver in ("drive_windows_x11", "drive_windows_macos", "drive_windows_windows"):
        monkeypatch.setattr(e2e, driver, lambda titles, dwell: log)
    monkeypatch.setattr(e2e, "poll_checked_events", lambda base, bucket, driven, check: (leak, check(leak, driven)))
    buckets = {"aw-watcher-window_": ["bucket"]}

    result = e2e.window_activity("base", buckets, 10, "research")

    assert result["failures"] == [f"{e2e.RAW_TITLE_LEAK}: a"]


def test_research_missing_window_coverage_still_fails(monkeypatch):
    log = [{"title": "a", "at": T0}, {"title": None, "at": T0 + 10}]
    for driver in ("drive_windows_x11", "drive_windows_macos", "drive_windows_windows"):
        monkeypatch.setattr(e2e, driver, lambda titles, dwell: log)
    monkeypatch.setattr(e2e, "poll_checked_events", lambda base, bucket, driven, check: ([], check([], driven)))

    result = e2e.window_activity("base", {"aw-watcher-window_": ["bucket"]}, 10, "research")

    assert len(result["failures"]) == 1 and "incomplete" in result["failures"][0]


RENDERED_BUCKETS = (
    "<html><head><title>ActivityWatch</title><script src='/js/index.js'></script></head><body>"
    "<noscript>We're sorry but the ActivityWatch Web UI doesn't work properly without JavaScript</noscript>"
    "<nav><a>Activity</a><a>Timeline</a></nav><h3>Buckets</h3>"
    "<div>aw-watcher-afk_host</div><div>aw-watcher-window_host</div></body></html>"
)
BUCKETS = ["aw-watcher-afk_host", "aw-watcher-window_host"]


def test_web_ui_dom_with_all_buckets_passes():
    assert e2e.check_web_ui_dom(RENDERED_BUCKETS, BUCKETS) == []


def test_web_ui_dom_before_javascript_runs_fails():
    unrendered = (
        "<html><head><script src='/js/index.js'></script></head><body>"
        "<noscript>aw-watcher-afk_host aw-watcher-window_host Buckets Timeline</noscript>"
        "<div id='app'></div></body></html>"
    )
    failures = e2e.check_web_ui_dom(unrendered, BUCKETS)
    assert any("JavaScript did not run" in f for f in failures)
    assert any("does not list" in f for f in failures)


# The Buckets page as aw-webui renders it since aw-webui#1198 (v0.14.4): the
# heading and the menu entry say "Data", and the word "Buckets" appears nowhere.
RENDERED_DATA_PAGE = (
    "<html><head><title>ActivityWatch</title><script src='/js/index.js'></script></head><body>"
    "<noscript>We're sorry but the ActivityWatch Web UI doesn't work properly without JavaScript</noscript>"
    "<nav><a>Activity</a><a>Timeline</a><a>Stopwatch</a><a>Data</a><a>Settings</a></nav>"
    "<h3>Data</h3><div>host this device</div>"
    "<li>aw-watcher-afk_host</li><li>aw-watcher-window_host</li></body></html>"
)


def test_web_ui_dom_renamed_data_page_passes():
    assert e2e.check_web_ui_dom(RENDERED_DATA_PAGE, BUCKETS) == []


def test_web_ui_dom_app_shell_without_buckets_fails():
    dom = RENDERED_DATA_PAGE.replace("aw-watcher-afk_host", "").replace("aw-watcher-window_host", "")
    assert e2e.check_web_ui_dom(dom, BUCKETS) == [
        "web UI Buckets page does not list: aw-watcher-afk_host, aw-watcher-window_host"
    ]


def test_web_ui_check_records_the_failing_page_text(monkeypatch, tmp_path):
    dom = RENDERED_DATA_PAGE.replace("aw-watcher-window_host", "")
    monkeypatch.setattr(
        e2e.subprocess, "run", lambda cmd, **kw: e2e.subprocess.CompletedProcess(cmd, 0, stdout=dom, stderr="")
    )
    result = e2e.web_ui_check("http://127.0.0.1:5600", BUCKETS, tmp_path, browser="chrome")
    assert result["failures"] == ["web UI Buckets page does not list: aw-watcher-window_host"]
    assert result["attempts"][0]["page_text"].startswith("Activity Timeline Stopwatch Data")


def test_web_ui_dom_missing_a_bucket_names_it():
    dom = RENDERED_BUCKETS.replace("aw-watcher-window_host", "")
    failures = e2e.check_web_ui_dom(dom, BUCKETS)
    assert failures == ["web UI Buckets page does not list: aw-watcher-window_host"]


def test_web_ui_check_requires_a_browser(monkeypatch, tmp_path):
    monkeypatch.setenv("AW_E2E_BROWSER", "/nonexistent/browser")
    with pytest.raises(e2e.SetupError, match="Chromium-family browser"):
        e2e.web_ui_check("http://127.0.0.1:1", BUCKETS, tmp_path)


def test_web_ui_check_runs_the_browser_headless_and_checks_the_dump(monkeypatch, tmp_path):
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        return e2e.subprocess.CompletedProcess(cmd, 0, stdout=RENDERED_BUCKETS, stderr="")

    monkeypatch.setattr(e2e.subprocess, "run", fake_run)
    result = e2e.web_ui_check("http://127.0.0.1:5600", BUCKETS, tmp_path, browser="chrome")
    assert result["failures"] == []
    assert "--dump-dom" in seen["cmd"] and "--headless=new" in seen["cmd"]
    assert seen["cmd"][-1] == "http://127.0.0.1:5600/#/buckets"


@pytest.mark.parametrize("stdout,code", [("", 0), (RENDERED_BUCKETS, 1)])
def test_web_ui_check_fails_when_the_browser_fails(monkeypatch, tmp_path, stdout, code):
    monkeypatch.setattr(
        e2e.subprocess,
        "run",
        lambda cmd, **kw: e2e.subprocess.CompletedProcess(cmd, code, stdout=stdout, stderr="boom"),
    )
    result = e2e.web_ui_check("http://127.0.0.1:5600", BUCKETS, tmp_path, browser="chrome")
    assert result["failures"] and "browser exited" in result["failures"][0]


def test_web_ui_check_reports_a_render_timeout(monkeypatch, tmp_path):
    def hang(cmd, **kw):
        raise e2e.subprocess.TimeoutExpired(cmd, 1)

    monkeypatch.setattr(e2e.subprocess, "run", hang)
    result = e2e.web_ui_check("http://127.0.0.1:5600", BUCKETS, tmp_path, browser="chrome", timeout=1)
    assert "did not finish rendering" in result["failures"][0]


def test_check_web_events_requires_every_driven_page():
    log = [
        {"title": "aw-e2e-web-alpha", "url": "http://127.0.0.1:1/aw-e2e-web-alpha.html", "at": 0},
        {"title": "aw-e2e-web-beta", "url": "http://127.0.0.1:1/aw-e2e-web-beta.html", "at": 8},
    ]
    alpha = {"timestamp": "t", "duration": 7.5, "data": {"url": log[0]["url"], "title": "aw-e2e-web-alpha"}}
    beta = {"timestamp": "t", "duration": 0, "data": {"url": log[1]["url"], "title": "aw-e2e-web-beta"}}
    assert e2e.check_web_events([alpha, beta], log) == []
    assert e2e.check_web_events([alpha], log) == [f"no web event for 'aw-e2e-web-beta' ({log[1]['url']})"]
    wrong_title = dict(beta, data={"url": log[1]["url"], "title": "other"})
    assert len(e2e.check_web_events([alpha, wrong_title], log)) == 1
    assert e2e.check_web_events([alpha, beta, dict(beta, duration=-1)], log) == ["negative duration -1 at t"]


def test_serve_pages_serves_each_title(tmp_path):
    import urllib.request

    server, urls = e2e.serve_pages(tmp_path / "pages", ("aw-e2e-web-alpha", "aw-e2e-web-beta"))
    try:
        for title, url in urls.items():
            body = urllib.request.urlopen(url, timeout=5).read().decode()
            assert f"<title>{title}</title>" in body
    finally:
        server.shutdown()
        server.server_close()


def test_web_extension_refuses_a_non_default_port(tmp_path):
    artifact = tmp_path / "activitywatch-v0.14.3-linux-x86_64.zip"
    artifact.write_bytes(b"")
    for extra in (["--edition", "research"], ["--port", "5601"]):
        args = e2e.parse_args([str(artifact), "--drive-web-extension", str(tmp_path), *extra])
        with pytest.raises(e2e.SetupError, match="port 5600"):
            e2e.run(args)


def test_extension_browser_args_load_only_the_extension(tmp_path):
    args = e2e.extension_browser_args("chromium", tmp_path / "ext", tmp_path / "profile")
    assert f"--load-extension={tmp_path / 'ext'}" in args
    assert f"--disable-extensions-except={tmp_path / 'ext'}" in args
    assert f"--user-data-dir={tmp_path / 'profile'}" in args
    assert "--enable-logging=stderr" in args  # the extension's console lands in browser-output.log


def _ld(field, payload):
    """A length-delimited protobuf field (payloads here are < 128 bytes)."""
    return bytes([field << 3 | 2, len(payload)]) + payload


def test_crx_public_key_picks_the_key_matching_the_id():
    store_key, dev_key = b"store-signing-key", b"developer-key"
    header = _ld(2, _ld(1, store_key) + _ld(2, b"sig")) + _ld(2, _ld(1, dev_key) + _ld(2, b"sig"))
    crx = b"Cr24" + (3).to_bytes(4, "little") + len(header).to_bytes(4, "little") + header + b"PK..."
    assert e2e.crx_public_key(crx, e2e.extension_id(dev_key)) == dev_key
    with pytest.raises(ValueError, match="no signing key"):
        e2e.crx_public_key(crx, "a" * 32)
    with pytest.raises(ValueError, match="CRX3"):
        e2e.crx_public_key(b"PK\x03\x04", "a" * 32)


def test_extension_id_uses_the_chromium_alphabet():
    ext_id = e2e.extension_id(b"any key")
    assert len(ext_id) == 32 and set(ext_id) <= set("abcdefghijklmnop")


def test_keyed_extension_adds_the_key_to_a_copy(tmp_path):
    import base64
    import json

    src = tmp_path / "ext"
    src.mkdir()
    (src / "manifest.json").write_text('{"name": "aw-watcher-web"}')
    assert e2e.keyed_extension(src, tmp_path / "copy", None) == src
    out = e2e.keyed_extension(src, tmp_path / "copy", b"key")
    assert json.loads((out / "manifest.json").read_text())["key"] == base64.b64encode(b"key").decode()
    assert "key" not in json.loads((src / "manifest.json").read_text())


def test_serve_pages_chain_to_the_next_page(tmp_path):
    server, _urls = e2e.serve_pages(tmp_path / "pages", ("a", "b"), dwell=5)
    server.shutdown()
    server.server_close()
    assert "location.href = 'b.html'" in (tmp_path / "pages" / "a.html").read_text()
    assert "location.href" not in (tmp_path / "pages" / "b.html").read_text()


@pytest.mark.parametrize("crx", [b"not a CRX", b"Cr24\x03\x00\x00\x00\x01\x00\x00\x00\x80"])
def test_bad_store_crx_is_reported_as_setup_error(monkeypatch, tmp_path, crx):
    import json

    extension = tmp_path / "ext"
    extension.mkdir()
    (extension / "manifest.json").write_text("{}")
    package = tmp_path / "store.crx"
    package.write_bytes(crx)
    monkeypatch.setenv("AW_E2E_EXTENSION_CRX", str(package))
    monkeypatch.setenv("AW_E2E_EXTENSION_BROWSER", "chrome")
    monkeypatch.setattr(
        e2e, "run", lambda args: e2e.web_extension_activity("base", extension, tmp_path, 8)
    )
    report = tmp_path / "report.json"
    assert e2e.main(["bundle.zip", "--report", str(report)]) == 2
    assert "store CRX" in json.loads(report.read_text())["setup_error"]


def test_page_visits_are_observed_by_the_server(tmp_path):
    visits = {}
    server, urls = e2e.serve_pages(tmp_path / "pages", ("a", "b"), visits=visits)
    try:
        before = time.time()
        e2e.urllib.request.urlopen(urls["a"], timeout=5).close()
        deadline = time.monotonic() + 2
        while "/a.html" not in visits and time.monotonic() < deadline:
            time.sleep(0.01)
        assert before <= visits["/a.html"] <= time.time()
        assert "/b.html" not in visits
    finally:
        server.shutdown()
        server.server_close()


def test_extension_drive_waits_for_slow_start_and_uses_its_own_profile(monkeypatch, tmp_path):
    clock = [0.0]
    visits = {}
    seen = {}

    def sleep(seconds):
        clock[0] += seconds
        for i, title in enumerate(("a", "b", "c")):
            at = 20 + i * 8
            if clock[0] >= at:
                visits[f"/{title}.html"] = at

    class Browser:
        returncode = None

        def __init__(self, args, **kwargs):
            seen["args"] = args

        def poll(self):
            return None

        def terminate(self):
            seen["terminated_at"] = clock[0]

        def wait(self, timeout):
            return 0

    monkeypatch.setattr(e2e.time, "sleep", sleep)
    monkeypatch.setattr(e2e.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(e2e.time, "time", lambda: clock[0])
    monkeypatch.setattr(e2e.subprocess, "Popen", Browser)
    urls = {title: f"http://127.0.0.1:1/{title}.html" for title in ("a", "b", "c")}
    log = e2e.drive_web_extension("chrome", tmp_path / "ext", tmp_path, urls, 8, visits)
    assert [step["at"] for step in log] == [20, 28, 36]
    assert seen["terminated_at"] >= 44
    assert f"--user-data-dir={tmp_path / 'extension-browser-profile'}" in seen["args"]


def test_warmup_page_retitles_until_started_then_opens_the_first_page(tmp_path):
    page = e2e.warmup_page("aw-e2e-web-alpha.html", tick=0.5)
    assert f"<title>{e2e.WEB_WARMUP_TITLE}</title>" in page
    assert f"document.title = '{e2e.WEB_WARMUP_TITLE} ' + (++n)" in page
    assert f"fetch('{e2e.WEB_START_FILE}'" in page
    assert "location.href = 'aw-e2e-web-alpha.html'" in page
    assert "}, 500)" in page


def test_serve_pages_with_warmup_serves_it_first_and_clears_a_stale_start(tmp_path):
    root = tmp_path / "pages"
    root.mkdir()
    (root / e2e.WEB_START_FILE).write_text("")
    server, urls = e2e.serve_pages(root, ("a", "b"), dwell=5, warmup=True)
    try:
        assert list(urls) == [e2e.WEB_WARMUP_TITLE, "a", "b"]
        body = e2e.urllib.request.urlopen(urls[e2e.WEB_WARMUP_TITLE], timeout=5).read().decode()
        assert "location.href = 'a.html'" in body
        assert not (root / e2e.WEB_START_FILE).exists()
    finally:
        server.shutdown()
        server.server_close()


def _fake_browser(seen, clock):
    class Browser:
        returncode = None

        def __init__(self, args, **kwargs):
            seen["args"] = args

        def poll(self):
            return None

        def terminate(self):
            seen["terminated_at"] = clock[0]

        def wait(self, timeout):
            return 0

    return Browser


def test_extension_drive_holds_measured_pages_until_the_warmup_is_recorded(monkeypatch, tmp_path):
    clock = [0.0]
    visits = {}
    seen = {}
    start = tmp_path / e2e.WEB_START_FILE

    def sleep(seconds):
        clock[0] += seconds
        if start.exists():  # the released warm-up page opens a, which chains to b
            seen.setdefault("released_at", clock[0])
            for i, title in enumerate(("a", "b")):
                at = seen["released_at"] + 1 + i * 8
                if clock[0] >= at:
                    visits.setdefault(f"/{title}.html", at)

    def ready():
        return clock[0] >= 10  # the extension records the warm-up page 10 s in

    monkeypatch.setattr(e2e.time, "sleep", sleep)
    monkeypatch.setattr(e2e.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(e2e.subprocess, "Popen", _fake_browser(seen, clock))
    urls = {t: f"http://127.0.0.1:1/{t}.html" for t in ("a", "b")}
    warmup = e2e.Warmup("http://127.0.0.1:1/warmup.html", ready, start)
    log = e2e.drive_web_extension("chrome", tmp_path / "ext", tmp_path, urls, 8, visits, warmup=warmup)
    assert seen["args"][-1] == warmup.url
    assert seen["released_at"] >= 10
    assert [step["title"] for step in log] == ["a", "b"]
    assert all(step["at"] > 10 for step in log)


def test_extension_drive_warmup_timeout_stops_the_browser(monkeypatch, tmp_path):
    clock = [0.0]
    seen = {}
    start = tmp_path / e2e.WEB_START_FILE
    monkeypatch.setattr(e2e.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(e2e.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    monkeypatch.setattr(e2e.subprocess, "Popen", _fake_browser(seen, clock))
    with pytest.raises(e2e.WarmupTimeout, match="no event for the warm-up page within 5s.*browser-output.log"):
        e2e.drive_web_extension(
            "chrome", tmp_path / "ext", tmp_path, {"a": "http://127.0.0.1:1/a.html"}, 8, {},
            startup_timeout=5, warmup=e2e.Warmup("http://127.0.0.1:1/warmup.html", lambda: False, start),
        )
    assert seen["terminated_at"] == 5
    assert not start.exists()


def test_web_bucket_with_url_only_counts_the_hostname_bucket(monkeypatch):
    url = "http://127.0.0.1:1/aw-e2e-web-warmup.html"
    hit = [{"data": {"url": url, "title": "aw-e2e-web-warmup 3"}}]
    data = {
        "base/buckets/": {"aw-watcher-web-chrome": {}, "aw-watcher-web-chrome_host": {}, "aw-watcher-afk_host": {}},
        "base/buckets/aw-watcher-web-chrome/events?limit=100": hit,
        "base/buckets/aw-watcher-web-chrome_host/events?limit=100": [],
    }
    monkeypatch.setattr(e2e, "get_json", lambda u, timeout=3.0: data[u])
    # The hostname-less bucket (a heartbeat that raced the extension's hostname lookup) does not count.
    assert e2e.web_bucket_with_url("base", "host", url) is None
    data["base/buckets/aw-watcher-web-chrome_host/events?limit=100"] = [{"data": {"url": "other"}}] + hit
    assert e2e.web_bucket_with_url("base", "host", url) == "aw-watcher-web-chrome_host"
    assert e2e.web_bucket_with_url("base", None, url) == "aw-watcher-web-chrome"


@pytest.mark.parametrize("started", [False, True])
def test_extension_drive_times_out_and_stops_browser(monkeypatch, tmp_path, started):
    clock = [0.0]
    stopped = []
    visits = {"/a.html": 0} if started else {}

    class Browser:
        def __init__(self, *args, **kwargs):
            pass

        def poll(self):
            return None

        def terminate(self):
            stopped.append(True)

        def wait(self, timeout):
            return 0

    monkeypatch.setattr(e2e.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(e2e.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    monkeypatch.setattr(e2e.subprocess, "Popen", Browser)
    phase = "page navigation" if started else "startup"
    with pytest.raises(e2e.SetupError, match=f"browser {phase} timed out.*browser-output.log"):
        e2e.drive_web_extension(
            "chrome", tmp_path / "ext", tmp_path,
            {"a": "http://127.0.0.1:1/a.html", "b": "http://127.0.0.1:1/b.html"},
            8, visits, startup_timeout=2,
        )
    assert stopped == [True]
    assert clock[0] == (46 if started else 2)


def test_installer_timeout_still_writes_setup_report(tmp_path, monkeypatch):
    import json

    def timeout(args):
        raise subprocess.TimeoutExpired("installer", 300)

    monkeypatch.setattr(e2e, "run", timeout)
    report = tmp_path / "report.json"
    assert e2e.main(["bundle-setup.exe", "--report", str(report)]) == 2
    assert "timed out" in json.loads(report.read_text())["setup_error"]


def test_entry_point_exit_during_tier1_fails(tmp_path, monkeypatch):
    entry = tmp_path / "aw-qt"
    entry.write_text("entry point")

    class Process:
        exited = False

        def poll(self):
            return 0 if self.exited else None

    proc = Process()
    monkeypatch.setattr(e2e, "port_in_use", lambda port: False)
    monkeypatch.setattr(e2e, "unpack", lambda *args: tmp_path)
    monkeypatch.setattr(e2e, "find_entrypoint", lambda *args: entry)
    monkeypatch.setattr(e2e, "launch", lambda *args, **kwargs: proc)
    monkeypatch.setattr(e2e, "get_json", lambda url: {"testing": False})
    monkeypatch.setattr(e2e, "shutdown", lambda *args, **kwargs: {})
    monkeypatch.setattr(e2e, "scan_logs", lambda *args: {})

    def web_ui(*args):
        proc.exited = True
        return {"failures": []}

    monkeypatch.setattr(e2e, "web_ui_check", web_ui)
    args = e2e.parse_args([
        str(tmp_path), "--app", "qt", "--duration", "0", "--check-web-ui",
        "--workdir", str(tmp_path / "work"),
    ])
    args.bucket_prefix = []
    report = e2e.run(args)
    assert report["web_ui"]["failures"] == []
    assert report["passed"] is False
    assert "entry point exited with 0 during Tier 1 checks" in report["failures"]


def _restart_ev(ts, **data):
    return {"timestamp": ts, "duration": 1.0, "data": data}


def test_event_key_ignores_sub_microsecond_precision_and_key_order():
    a = e2e.event_key({"timestamp": "2026-12-10T11:00:00.123456789Z", "data": {"app": "x", "title": "y"}})
    b = e2e.event_key({"timestamp": "2026-12-10T11:00:00.123456+00:00", "data": {"title": "y", "app": "x"}})
    assert a == b


def test_check_persisted_accepts_a_superset_and_names_lost_events():
    before = {"aw-watcher-afk_h": [e2e.event_key(_restart_ev("2026-12-10T11:00:00Z", status="afk"))]}
    later = e2e.event_key(_restart_ev("2026-12-10T11:01:00Z", status="not-afk"))
    assert e2e.check_persisted(before, {"aw-watcher-afk_h": before["aw-watcher-afk_h"] + [later]}) == []
    lost = e2e.check_persisted(before, {"aw-watcher-afk_h": [later]})
    assert lost == ["1 of 1 event(s) in aw-watcher-afk_h are gone after a restart"]
    assert "is gone" in e2e.check_persisted(before, {})[0]


@pytest.mark.parametrize("duration", [0, 299, 300, 301])
def test_check_persisted_preserves_duration_but_allows_growth(monkeypatch, duration):
    event = _restart_ev("2026-12-10T11:00:00Z", status="afk")
    monkeypatch.setattr(e2e, "get_json", lambda *a, **kw: [dict(event, duration=300)])
    before = e2e.persisted_events("base", ["afk"])
    monkeypatch.setattr(e2e, "get_json", lambda *a, **kw: [dict(event, duration=duration)])
    after = e2e.persisted_events("base", ["afk"])
    failures = e2e.check_persisted(before, after)
    assert bool(failures) == (duration < 300)
    if failures:
        assert "duration" in failures[0]


def test_check_persisted_matches_duplicate_durations_one_to_one():
    start, data, _ = e2e.event_key(_restart_ev("2026-12-10T11:00:00Z", status="afk"))
    before = {"afk": [(start, data, 300), (start, data, 200)]}
    assert e2e.check_persisted(before, {"afk": [(start, data, 200), (start, data, 301)]}) == []
    assert "lost duration" in e2e.check_persisted(
        before, {"afk": [(start, data, 301), (start, data, 0)]}
    )[0]
    assert "gone" in e2e.check_persisted(before, {"afk": [(start, data, 301)]})[0]


def test_check_persisted_refuses_an_empty_snapshot():
    # Nothing to compare is not a pass.
    assert "no events" in e2e.check_persisted({"aw-watcher-afk_h": []}, {"aw-watcher-afk_h": []})[0]


FAKE_SERVER = r'''
import json, os, sys, threading, time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer

print("fake server: starting", flush=True)
home = Path(os.environ["HOME"])
db = home / "fake-db.json"
starts = home / "starts"
n = int(starts.read_text()) + 1 if starts.exists() else 1
starts.write_text(str(n))
events = json.loads(db.read_text()) if db.exists() else {}
if n > 1 and os.environ.get("FAKE_AW_LOSE_DATA"):
    mode = os.environ["FAKE_AW_LOSE_DATA"]
    events = {b: ([] if mode == "all" or b.startswith("aw-watcher-web-") else ev) for b, ev in events.items()}
if n > 1 and os.environ.get("FAKE_AW_SHRINK_DURATION"):
    for bucket_events in events.values():
        for event in bucket_events:
            event["duration"] = 0
if n > 1 and os.environ.get("FAKE_AW_IMPORT_STANDARD"):
    events["aw-e2e-standard-sentinel"] = []
for b in ("aw-watcher-afk_h", "aw-watcher-window_h", "aw-watcher-web-chrome_h"):
    now = datetime.now(timezone.utc).isoformat()
    events.setdefault(b, []).append({"timestamp": now, "duration": 300, "data": {"start": n}})
# Like the real watchers, each start logs reaching the server in a new file.
# Linux Tauri runs aw-awatcher, which writes no aw-watcher-* logs.
if os.environ.get("FAKE_AW_WRITE_STANDARD_FOR") == Path(sys.argv[0]).name:
    std = home / ".local" / "share" / "activitywatch"
    std.mkdir(parents=True, exist_ok=True)
    # One file per start, so that each leg's write can be told apart.
    (std / f"written-by-{Path(sys.argv[0]).name}-{n}").write_text("x")
no_logs = os.environ.get("FAKE_AW_NO_WATCHER_LOGS_FOR") == Path(sys.argv[0]).name
if not no_logs and not (n > 1 and os.environ.get("FAKE_AW_NO_RESUME")):
    for w in ("aw-watcher-afk", "aw-watcher-window"):
        log = home / "Logs" / w / f"{w}_{n}.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("Connection to aw-server established by " + w + "\n")
db.write_text(json.dumps(events))

class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass
    def record(self, action):
        with (home / "requests").open("a") as f:
            print(n, action, self.path, file=f)
    def do_POST(self):
        self.record("POST")
        bucket = self.path.split("/")[4]
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path.endswith("/events"):
            events[bucket].extend(payload)
        else:
            events[bucket] = []
        db.write_text(json.dumps(events))
        self.send_response(200)
        self.end_headers()
    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/api/0/info":
            body = {"version": "v0.0.0", "testing": False}
        elif path == "/api/0/export":
            self.record("GET")
            if n == 1 and os.environ.get("FAKE_AW_EXPORT_ERROR"):
                if os.environ["FAKE_AW_EXPORT_ERROR"] == "truncated":
                    self.send_response(200)
                    self.send_header("Content-Length", "100")
                    self.end_headers()
                    self.wfile.write(b"{")
                else:
                    self.send_error(500)
                return
            body = {"buckets": {b: {"events": rows} for b, rows in events.items()}}
            if n == 2 and os.environ.get("FAKE_AW_DROP_EXPORTED_AFK"):
                body["buckets"].pop("aw-watcher-afk_journey-e2e", None)
        elif path == "/api/0/buckets/":
            body = {b: {"id": b} for b in events}
        elif path.startswith("/api/0/buckets/") and path.endswith("/events"):
            body = events.get(path.split("/")[4], [])
        else:
            self.send_response(404); self.end_headers(); return
        data = json.dumps(body).encode()
        if path.endswith("/events") and os.environ.get("FAKE_AW_BAD_JSON"):
            data = b"not-json"
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(data)

class LocalServer(ThreadingHTTPServer):
    def server_bind(self):
        # HTTPServer.server_bind does a reverse DNS lookup via getfqdn().
        # This loopback fixture needs no DNS, which can stall on macOS runners.
        TCPServer.server_bind(self)
        self.server_name = "localhost"
        self.server_port = self.server_address[1]

srv = LocalServer(("127.0.0.1", int(os.environ["FAKE_AW_PORT"])), H)
print("fake server: listening", flush=True)
srv.serve_forever()
'''


def _free_port():
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.mark.skipif(sys.platform == "win32", reason="script entry point")
@pytest.mark.parametrize("loss_mode", [None, "all", "web", "import", "duration", "no-resume"])
def test_restart_check_reads_back_the_first_runs_events(tmp_path, monkeypatch, loss_mode):
    entry = tmp_path / "bundle" / "activitywatch" / "aw-qt"
    entry.parent.mkdir(parents=True)
    entry.write_text(f"#!{sys.executable}\n{FAKE_SERVER}")
    entry.chmod(0o755)
    port = _free_port()
    monkeypatch.setenv("FAKE_AW_PORT", str(port))
    if loss_mode in ("all", "web"):
        monkeypatch.setenv("FAKE_AW_LOSE_DATA", loss_mode)
    if loss_mode == "duration":
        monkeypatch.setenv("FAKE_AW_SHRINK_DURATION", "1")
    if loss_mode == "no-resume":
        monkeypatch.setenv("FAKE_AW_NO_RESUME", "1")
    if loss_mode == "import":
        monkeypatch.setenv("FAKE_AW_IMPORT_STANDARD", "1")
        # Isolate the restart's import assertion from first-start privacy checks.
        monkeypatch.setattr(e2e, "research_checks", lambda *a: {"failures": []})
    args = e2e.parse_args(
        [str(tmp_path / "bundle"), "--app", "qt", "--port", str(port), "--duration", "1", "--interval", "0.5",
         "--restart-check", "--restart-settle", "0", "--restart-module-wait", "1",
         "--startup-timeout", "10", "--shutdown-timeout", "5", "--workdir", str(tmp_path / "work")]
    )
    if loss_mode == "import":
        args.edition = "research"
    report = e2e.run(args)
    assert "restart" in report, repr({k: report.get(k) for k in ("failures", "down_errors", "entrypoint_output_tail", "server_up_after_s")})
    restart = report["restart"]
    assert restart["events_before"] == 3
    assert (tmp_path / "work" / "home" / "starts").read_text() == "2"  # really launched twice
    if loss_mode:
        assert report["passed"] is False
        expected = {
            "all": [
                "1 of 1 event(s) in aw-watcher-afk_h are gone after a restart",
                "1 of 1 event(s) in aw-watcher-web-chrome_h are gone after a restart",
                "1 of 1 event(s) in aw-watcher-window_h are gone after a restart",
            ],
            "web": ["1 of 1 event(s) in aw-watcher-web-chrome_h are gone after a restart"],
            "import": ["research server imported the standard install's history after a restart"],
            "duration": [
                "1 event(s) in aw-watcher-afk_h lost duration after a restart",
                "1 event(s) in aw-watcher-web-chrome_h lost duration after a restart",
                "1 event(s) in aw-watcher-window_h lost duration after a restart",
            ],
            "no-resume": [
                "aw-watcher-afk did not connect to the server within 1s of a restart",
                "aw-watcher-window did not connect to the server within 1s of a restart",
            ],
        }
        assert sorted(restart["failures"]) == expected[loss_mode]
    else:
        assert restart["failures"] == [], report
        assert report["passed"] is True, report


def test_slow_start_names_the_time():
    assert e2e.slow_start(20.0, 20) == []
    assert e2e.slow_start(38.5, 20) == ["server needed 38.5s to answer, more than 20s"]


@pytest.mark.skipif(sys.platform != "linux", reason="activity day requires a standard Linux profile")
def test_a_slow_start_fails_but_the_other_checks_still_run(tmp_path, monkeypatch):
    # The classic app on a Mac started in 3s the first time and in 38s after that.
    entry = tmp_path / "bundle" / "activitywatch" / "aw-qt"
    entry.parent.mkdir(parents=True)
    entry.write_text(f"#!{sys.executable}\n{FAKE_SERVER}")
    entry.chmod(0o755)
    port = _free_port()
    monkeypatch.setenv("FAKE_AW_PORT", str(port))
    args = e2e.parse_args(
        [str(tmp_path / "bundle"), "--app", "qt", "--port", str(port), "--duration", "1", "--interval", "0.5",
         "--restart-check", "--restart-settle", "0", "--restart-module-wait", "1", "--startup-limit", "-1",
         "--check-activity-day",
         "--startup-timeout", "10", "--shutdown-timeout", "5", "--workdir", str(tmp_path / "work")]
    )
    monkeypatch.setattr(e2e, "seed_activity_day", lambda base: None)
    monkeypatch.setattr(e2e, "activity_day_check", lambda base, workdir: {"failures": []})
    report = e2e.run(args)
    assert report["passed"] is False
    assert [f for f in report["failures"] if f.startswith("server needed")], report
    assert "activity_day" in report and "activity_day" in report["restart"], report
    assert report["restart"]["events_before"] == 3, report
    (slow,) = report["restart"]["failures"]
    assert slow.startswith("after a restart: server needed "), report


@pytest.mark.skipif(sys.platform == "win32", reason="script entry point")
def test_restart_with_surviving_children_reports_one_failure(tmp_path, monkeypatch):
    entry = tmp_path / "bundle" / "activitywatch" / "aw-qt"
    entry.parent.mkdir(parents=True)
    entry.write_text(f"#!{sys.executable}\n{FAKE_SERVER}")
    entry.chmod(0o755)
    port = _free_port()
    monkeypatch.setenv("FAKE_AW_PORT", str(port))
    real_shutdown = e2e.shutdown
    calls = []

    def shutdown_with_orphan_after_restart(*a, **kw):
        result = real_shutdown(*a, **kw)
        calls.append(result)
        if len(calls) == 2:  # the restart leg
            result["surviving_children"] = {999999: "aw-watcher-afk"}
        return result

    monkeypatch.setattr(e2e, "shutdown", shutdown_with_orphan_after_restart)
    args = e2e.parse_args(
        [str(tmp_path / "bundle"), "--app", "qt", "--port", str(port), "--duration", "1", "--interval", "0.5",
         "--restart-check", "--restart-settle", "0", "--startup-timeout", "10", "--shutdown-timeout", "5",
         "--workdir", str(tmp_path / "work")]
    )
    report = e2e.run(args)
    assert len(calls) == 2, report
    survived = [f for f in report["failures"] if "survived SIGTERM" in f]
    assert survived == ["1 child process(es) survived SIGTERM to the entry point after the restart"], report["failures"]


@pytest.mark.skipif(sys.platform == "win32", reason="script entry point")
def test_malformed_tier1_json_keeps_report_and_shutdown(tmp_path, monkeypatch):
    import json

    entry = tmp_path / "bundle" / "activitywatch" / "aw-qt"
    entry.parent.mkdir(parents=True)
    entry.write_text(f"#!{sys.executable}\n{FAKE_SERVER}")
    entry.chmod(0o755)
    port = _free_port()
    monkeypatch.setenv("FAKE_AW_PORT", str(port))
    monkeypatch.setenv("FAKE_AW_BAD_JSON", "1")
    monkeypatch.setattr(e2e, "drive_afk_x11", lambda timeout: [{"at": time.time()}])
    monkeypatch.setattr(e2e, "drive_afk_macos", lambda timeout: [{"at": time.time()}])
    report_path = tmp_path / "report.json"
    code = e2e.main([
        str(tmp_path / "bundle"), "--port", str(port), "--duration", "0.1", "--interval", "0.1",
        "--drive-afk", "20", "--startup-timeout", "10", "--shutdown-timeout", "5",
        "--workdir", str(tmp_path / "work"), "--report", str(report_path),
    ])
    report = json.loads(report_path.read_text())
    assert code == 1 and report["passed"] is False
    assert any("Expecting value" in failure for failure in report["failures"])
    assert report["shutdown"]["entry_exited"] is True
    assert report["shutdown"]["surviving_children"] == []
    assert "fake server: listening" in report["entrypoint_output_tail"]
    assert not e2e.port_in_use(port)


def test_restart_check_is_skipped_without_the_flag(tmp_path):
    args = e2e.parse_args([str(tmp_path)])
    assert args.restart_check is False and args.restart_settle == e2e.RESTART_SETTLE
    assert args.restart_module_wait == e2e.RESTART_MODULE_WAIT


def test_restart_waits_for_watchers_that_are_still_starting(tmp_path, monkeypatch):
    """The 2026-12-16 macOS Tauri nightly stopped a restart while aw-tauri was spawning its watchers."""
    logs = tmp_path / "Library" / "Logs" / "activitywatch"
    for name in ("aw-watcher-afk", "aw-watcher-window"):
        (logs / name).mkdir(parents=True)
        (logs / name / f"{name}_1.log").write_text(f"{e2e.WATCHER_READY_LINE} by {name}\n")
    (logs / "aw-watcher-web.log").write_text("no watcher log for the browser\n")
    before = e2e.watcher_logs(tmp_path, ["aw-watcher-afk", "aw-watcher-window", "aw-watcher-web-"])
    assert not before["aw-watcher-web-"]
    # Restart: afk connects at once; window first logs only its start, then connects.
    (logs / "aw-watcher-afk" / "aw-watcher-afk_2.log").write_text(f"{e2e.WATCHER_READY_LINE}\n")
    window = logs / "aw-watcher-window" / "aw-watcher-window_2.log"
    window.write_text("aw-watcher-window started\n")
    sleeps = []

    def connect_on_sleep(seconds):
        sleeps.append(seconds)
        window.write_text(f"aw-watcher-window started\n{e2e.WATCHER_READY_LINE}\n")

    monkeypatch.setattr(e2e.time, "sleep", connect_on_sleep)
    assert e2e.wait_for_watchers(tmp_path, before, 30) == []
    assert sleeps == [1.0]


def test_restart_names_watchers_that_never_connect_again(tmp_path, monkeypatch):
    log = tmp_path / "aw-watcher-afk" / "aw-watcher-afk_1.log"
    log.parent.mkdir()
    log.write_text(f"{e2e.WATCHER_READY_LINE}\n")
    before = e2e.watcher_logs(tmp_path, ["aw-watcher-afk"])
    clock = iter([0.0, 10.0, 20.0])
    sleeps = []
    monkeypatch.setattr(e2e.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(e2e.time, "sleep", sleeps.append)
    # The first-run log alone does not count as a restart connecting.
    assert e2e.wait_for_watchers(tmp_path, before, 15) == [
        "aw-watcher-afk did not connect to the server within 15s of a restart"
    ]
    assert sleeps == [1.0]  # never sleeps past the deadline


def test_restart_settle_crosses_the_datastore_commit_boundary(monkeypatch):
    calls = []
    monkeypatch.setattr(e2e.time, "sleep", lambda seconds: calls.append(("sleep", seconds)))
    monkeypatch.setattr(e2e, "get_json", lambda url: calls.append(("get", url)))
    e2e.settle_writes("http://localhost/api/0", 20)
    assert calls == [
        ("sleep", 20),
        ("get", "http://localhost/api/0/buckets/"),
        ("get", "http://localhost/api/0/buckets/"),
    ]


def test_web_ui_check_retries_a_cold_browser_in_a_fresh_profile(monkeypatch, tmp_path):
    profiles = []
    outputs = iter([("<html><body><noscript>enable JS</noscript></body></html>", "cold"), (RENDERED_BUCKETS, "")])

    def fake_run(cmd, **kwargs):
        profiles.append(next(a for a in cmd if a.startswith("--user-data-dir=")))
        out, err = next(outputs)
        return e2e.subprocess.CompletedProcess(cmd, 0, stdout=out, stderr=err)

    monkeypatch.setattr(e2e.subprocess, "run", fake_run)
    result = e2e.web_ui_check("http://127.0.0.1:5600", BUCKETS, tmp_path, browser="chrome")
    assert result["failures"] == []
    assert len(set(profiles)) == 2
    assert result["retried"][0]["stderr_tail"] == "cold"
    assert "did not render" in result["retried"][0]["failures"][0]


def test_web_ui_check_fails_when_the_retry_fails_too(monkeypatch, tmp_path):
    calls = []

    def hang(cmd, **kw):
        calls.append(cmd)
        raise e2e.subprocess.TimeoutExpired(cmd, 1, stderr=b"stuck")

    monkeypatch.setattr(e2e.subprocess, "run", hang)
    result = e2e.web_ui_check("http://127.0.0.1:5600", BUCKETS, tmp_path, browser="chrome", timeout=1)
    assert len(calls) == 2
    assert result["failures"] == ["browser did not finish rendering the web UI in 1s"]
    assert [a["stderr_tail"] for a in result["attempts"]] == ["stuck", "stuck"]


ACTIVITY_DAY = """
<div>Host: <span>journey-e2e</span></div>
<b>Time active:</b><span>18m 0s</span>
<svg><text>Editor</text><text>15m 0s</text><text>Browser</text><text>3m 0s</text></svg>
<div>Editor task 15m 0s Browser task 3m 0s</div>
"""


def test_activity_day_checks_the_requested_host_and_local_day(monkeypatch, tmp_path):
    args = e2e.parse_args(["app.zip", "--check-activity-day"])
    assert args.restart_check
    assert not e2e.parse_args(["app.zip"]).check_activity_day

    def fake_run(cmd, **kwargs):
        assert cmd[-1] == "http://127.0.0.1:5600/#/activity/journey-e2e/day/2025-01-15"
        return subprocess.CompletedProcess(cmd, 0, stdout=ACTIVITY_DAY, stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    result = e2e.web_ui_check("http://127.0.0.1:5600", [], tmp_path, browser="chrome", activity_day=True)
    assert result["failures"] == []


@pytest.mark.parametrize("old,new", [
    ("18m", "20m"), ("3m", "5m"), ("15m", "5m"), ("journey-e2e", "another-host"),
    ("<text>Editor</text>", "<title>Editor 15m 0s</title>"),
])
def test_activity_day_rejects_wrong_chart_even_with_correct_title_chart(old, new):
    assert e2e.check_activity_dom(ACTIVITY_DAY.replace(old, new, 1))


@pytest.mark.parametrize("fault", ["duplicate", "missing", "duration", "status"])
def test_activity_day_checks_raw_export_including_afk(fault):
    buckets = {b: {"events": list(reversed(events))} for b, _, events in e2e.activity_fixture()}
    export = {"buckets": buckets}
    assert e2e.check_activity_export(export) == []
    afk = buckets["aw-watcher-afk_journey-e2e"]["events"]
    assert afk[1]["duration"] == 120
    if fault == "duplicate":
        afk.append(afk[1])
    elif fault == "missing":
        afk.pop(1)
    elif fault == "duration":
        afk[1]["duration"] -= 1
    else:
        afk[1]["data"]["status"] = "not-afk"
    assert e2e.check_activity_export(export)


def test_activity_day_rejects_colliding_host_before_writing(monkeypatch):
    monkeypatch.setattr(e2e, "get_json", lambda url: {"existing": {"hostname": "journey-e2e"}})
    monkeypatch.setattr(e2e.urllib.request, "urlopen", lambda *a, **kw: pytest.fail("unexpected write"))
    with pytest.raises(e2e.SetupError, match="existing"):
        e2e.seed_activity_day("http://localhost")


@pytest.mark.parametrize("platform,edition", [("win32", "standard"), ("linux", "research"), ("linux", "standard")])
def test_activity_day_requires_fresh_standard_linux_install(tmp_path, monkeypatch, platform, edition):
    if platform == "linux" and edition == "standard":
        (tmp_path / "home").mkdir()
    monkeypatch.setattr(e2e, "port_in_use", lambda port: False)
    monkeypatch.setattr(sys, "platform", platform)
    args = e2e.parse_args([str(tmp_path), "--edition", edition, "--check-activity-day", "--workdir", str(tmp_path)])
    with pytest.raises(e2e.SetupError, match="fresh workdir"):
        e2e.run(args)


@pytest.mark.skipif(sys.platform != "linux", reason="activity day requires a standard Linux profile")
@pytest.mark.parametrize("fault", [None, "lose-export", "http-error", "truncated", "silent-watcher", "focus", "focus-and-loss"])
def test_activity_day_seeds_once_and_reads_both_launches(tmp_path, monkeypatch, fault):
    entry = tmp_path / "bundle" / "aw-qt"
    entry.parent.mkdir()
    entry.write_text(f"#!{sys.executable}\n{FAKE_SERVER}")
    entry.chmod(0o755)
    port = _free_port()
    monkeypatch.setenv("FAKE_AW_PORT", str(port))
    if fault in ("lose-export", "focus-and-loss"):
        monkeypatch.setenv("FAKE_AW_DROP_EXPORTED_AFK", "1")
    if fault in ("http-error", "truncated"):
        monkeypatch.setenv("FAKE_AW_EXPORT_ERROR", fault)
    work = tmp_path / "work"
    renders = []

    def render(browser, url, ids, profile, *args, activity_day):
        assert activity_day
        renders.append(((work / "home" / "starts").read_text(), profile))
        return [], "", ""

    monkeypatch.setattr(e2e, "find_browser", lambda: "chrome")
    monkeypatch.setattr(e2e, "render_web_ui", render)
    args = e2e.parse_args([
        str(entry.parent), "--app", "qt", "--port", str(port), "--check-activity-day",
        "--duration", "0.5", "--interval", "0.25", "--restart-settle", "0",
        "--restart-module-wait", "1", "--startup-timeout", "10", "--shutdown-timeout", "5",
        "--workdir", str(work),
    ])
    if fault in ("silent-watcher", "focus", "focus-and-loss"):
        args.drive_windows = 10

        def drive(titles, dwell, rounds=2):
            if fault != "silent-watcher" and (work / "home" / "starts").read_text() == "2":
                raise e2e.SetupError("window never activated")
            return [{"title": titles[0], "at": 0}, {"title": titles[1], "at": 10}, {"title": None, "at": 20}]

        monkeypatch.setattr(e2e, "drive_windows_x11", drive)

        def poll(base, bucket, log, check):
            assert bucket == "aw-watcher-window_h"
            if (work / "home" / "starts").read_text() == "1":
                return [], []
            assert log[1]["title"].startswith("aw-e2e-restart-")
            return [], check([], log)

        monkeypatch.setattr(e2e, "poll_checked_events", poll)

    report = e2e.run(args)
    assert [launch for launch, _ in renders] == ["1", "2"], report
    assert renders[0][1] != renders[1][1]
    assert report["restart"]["events_before"] == 3  # watcher events only
    assert (work / "home" / "requests").read_text().splitlines() == [
        "1 POST /api/0/buckets/aw-watcher-window_journey-e2e",
        "1 POST /api/0/buckets/aw-watcher-window_journey-e2e/events",
        "1 POST /api/0/buckets/aw-watcher-afk_journey-e2e",
        "1 POST /api/0/buckets/aw-watcher-afk_journey-e2e/events",
        "1 GET /api/0/export",
        "2 GET /api/0/export",
    ]
    first = report["activity_day"]
    second = report["restart"]["activity_day"]
    if fault in ("http-error", "truncated"):
        assert first["browser"] == "chrome"
        error = "HTTP Error 500" if fault == "http-error" else "IncompleteRead"
        assert error in first["export_failures"][0]
        assert report["failures"] == first["export_failures"]
        assert second["failures"] == []
    elif fault in ("focus", "focus-and-loss"):
        assert "window never activated" in report["setup_error"]
        assert bool(second["export_failures"]) == (fault == "focus-and-loss")
        assert report["failures"] == second["export_failures"]
        monkeypatch.setattr(e2e, "run", lambda args: report)
        assert e2e.main(["app.zip"]) == (2 if fault == "focus" else 1)
    elif fault == "silent-watcher":
        assert not first["failures"] and not second["failures"]
        assert "aw-e2e-restart-" in report["restart"]["activity"]["failures"][0]
        assert report["failures"] == report["restart"]["activity"]["failures"]
    else:
        expected = ["raw export differs from the seeded events for aw-watcher-afk_journey-e2e"] if fault else []
        assert first["failures"] == []
        assert second["failures"] == expected
        assert report["failures"] == expected
    assert report["passed"] == (fault is None)


@pytest.mark.parametrize("bucket_prefix", ["aw-watcher-window_", "aw-watcher-afk_"])
@pytest.mark.parametrize("window_bucket", [True, False])
@pytest.mark.parametrize(
    "initialized,dialog,query_error,passed",
    [(True, False, False, True), (False, False, False, False), (True, True, False, False), (True, False, True, False)],
)
def test_required_qt_tray_checks_startup_and_early_window_events(
    tmp_path, monkeypatch, initialized, dialog, query_error, passed,
    bucket_prefix, window_bucket,
):
    entry = tmp_path / "aw-qt"
    entry.write_text("entry point")

    class Process:
        def poll(self):
            return None

    def launch(*args, **kwargs):
        (tmp_path / "work" / "entrypoint-output.log").write_text(
            "Initialized aw-qt and trayicon successfully\n"
            if initialized
            else "Waiting for system tray\n"
        )
        return Process()

    urls = []

    def get_json(url, **kwargs):
        urls.append(url)
        if url.endswith("/info"):
            return {"testing": False}
        if "/events?" in url:
            if query_error:
                raise OSError("server exited before tray validation")
            return [{"data": {"app": "aw-qt", "title": "Systray"}}] if dialog else []
        buckets = {"aw-watcher-afk_test": {}}
        if window_bucket:
            buckets["aw-watcher-window_test"] = {}
        return buckets

    monkeypatch.setattr(e2e, "port_in_use", lambda port: False)
    monkeypatch.setattr(e2e, "unpack", lambda *args: tmp_path)
    monkeypatch.setattr(e2e, "find_entrypoint", lambda *args: entry)
    monkeypatch.setattr(e2e, "launch", launch)
    monkeypatch.setattr(e2e, "get_json", get_json)
    monkeypatch.setattr(e2e, "shutdown", lambda *args, **kwargs: {})
    args = e2e.parse_args(
        [
            str(tmp_path),
            "--app",
            "qt",
            "--duration",
            "0.01",
            "--interval",
            "0.01",
            "--require-qt-tray",
            "--bucket-prefix",
            bucket_prefix,
            "--workdir",
            str(tmp_path / "work"),
        ]
    )
    report = e2e.run(args)
    assert report["passed"] is (passed and window_bucket)
    assert report["qt_tray"]["initialized"] is initialized
    assert report["qt_tray"]["systray_window_events"] == int(dialog and window_bucket)
    if not window_bucket:
        assert any("no bucket with prefix aw-watcher-window_" in failure for failure in report["failures"])
    if query_error and window_bucket:
        assert any("server exited before tray validation" in failure for failure in report["failures"])
        assert "shutdown" in report
    # Query the whole isolated run, not the driver's start-filtered window events:
    # the startup dialog can disappear before the Tier 1 driver starts.
    assert any("aw-watcher-window_test/events?limit=-1" in url for url in urls) is window_bucket


def test_autostart_entries_filters_hidden_and_unrelated(tmp_path):
    autostart = tmp_path / ".config" / "autostart"
    autostart.mkdir(parents=True)
    (autostart / "aw-qt.desktop").write_text("[Desktop Entry]\nName=ActivityWatch\nExec=/usr/bin/aw-qt\n")
    (autostart / "aw-tauri.desktop").write_text("[Desktop Entry]\nName=ActivityWatch\nExec=/usr/bin/aw-tauri\n")
    (autostart / "aw-hidden.desktop").write_text("[Desktop Entry]\nName=ActivityWatch\nHidden=true\n")
    (autostart / "aw-disabled.desktop").write_text(
        "[Desktop Entry]\nName=ActivityWatch\nX-GNOME-Autostart-Enabled=false\n"
    )
    (autostart / "other.desktop").write_text("[Desktop Entry]\nName=OtherApp\nExec=/usr/bin/other\n")
    found = [p.name for p in e2e.autostart_entries(tmp_path)]
    assert found == ["aw-qt.desktop", "aw-tauri.desktop"]


def test_port_listener_pids_parses_ss_output(monkeypatch):
    monkeypatch.setattr(e2e.sys, "platform", "linux")
    monkeypatch.setattr(e2e.shutil, "which", lambda name: "/usr/bin/ss" if name == "ss" else None)
    sample = (
        'LISTEN 0 128 127.0.0.1:5600 0.0.0.0:* users:(("aw-server-rust",pid=101,fd=7))\n'
        'LISTEN 0 128 [::1]:5600 [::]:* users:(("aw-server",pid=202,fd=8),("aw-server-rust",pid=101,fd=9))\n'
    )
    monkeypatch.setattr(
        e2e.subprocess,
        "run",
        lambda *a, **kw: e2e.subprocess.CompletedProcess(a[0], 0, stdout=sample, stderr=""),
    )
    assert e2e.port_listener_pids(5600) == [101, 202]


def test_distribution_switch_missing_artifact_is_setup_error(tmp_path):
    bundle = tmp_path / "bundle" / "activitywatch"
    bundle.mkdir(parents=True)
    entry = bundle / "aw-qt"
    entry.write_text("#!/bin/sh\n")
    entry.chmod(0o755)
    args = e2e.parse_args(
        [str(tmp_path / "bundle"), "--app", "qt", "--switch-to", str(tmp_path / "missing.AppImage")]
    )
    with pytest.raises(e2e.SetupError, match="--switch-to artifact not found"):
        e2e.run(args)


@pytest.mark.skipif(sys.platform == "win32", reason="script entry point")
@pytest.mark.parametrize(
    "failure_mode", [None, "duplicate_autostart", "multi_listener", "lose_data", "tauri_without_watcher_logs"]
)
def test_distribution_switch_qt_to_tauri_and_back(tmp_path, monkeypatch, failure_mode):
    qt_entry = tmp_path / "qt-bundle" / "activitywatch" / "aw-qt"
    qt_entry.parent.mkdir(parents=True)
    qt_entry.write_text(f"#!{sys.executable}\n{FAKE_SERVER}")
    qt_entry.chmod(0o755)

    tauri_entry = tmp_path / "tauri-bundle" / "activitywatch-tauri" / "aw-tauri"
    tauri_entry.parent.mkdir(parents=True)
    tauri_entry.write_text(f"#!{sys.executable}\n{FAKE_SERVER}")
    tauri_entry.chmod(0o755)

    port = _free_port()
    monkeypatch.setenv("FAKE_AW_PORT", str(port))
    if failure_mode == "lose_data":
        monkeypatch.setenv("FAKE_AW_LOSE_DATA", "all")
    if failure_mode == "tauri_without_watcher_logs":
        monkeypatch.setenv("FAKE_AW_NO_WATCHER_LOGS_FOR", "aw-tauri")

    workdir = tmp_path / "work"
    if failure_mode == "duplicate_autostart":
        autostart = workdir / "home" / ".config" / "autostart"
        autostart.mkdir(parents=True)
        (autostart / "aw-qt.desktop").write_text("[Desktop Entry]\nName=ActivityWatch\nExec=aw-qt\n")
        (autostart / "aw-tauri.desktop").write_text("[Desktop Entry]\nName=ActivityWatch\nExec=aw-tauri\n")
    if failure_mode == "multi_listener":
        monkeypatch.setattr(e2e, "port_listener_pids", lambda p: [111, 222])
        real_process_names = e2e.process_names
        fake_listeners = {111: "aw-server", 222: "aw-server-rust"}
        # Only name the fake listeners: shutdown() and wait_gone() also call
        # process_names for real PIDs, and fake "still running" PIDs that stay
        # alive on a runner would abort the switch before the way back.
        monkeypatch.setattr(
            e2e,
            "process_names",
            lambda pids: fake_listeners if set(pids) == set(fake_listeners) else real_process_names(pids),
        )

    args = e2e.parse_args(
        [
            str(tmp_path / "qt-bundle"),
            "--app", "qt",
            "--switch-to", str(tmp_path / "tauri-bundle"),
            "--switch-app", "tauri",
            "--port", str(port),
            "--duration", "1",
            "--interval", "0.5",
            "--restart-settle", "0",
            "--restart-module-wait", "1",
            "--startup-timeout", "10",
            "--shutdown-timeout", "5",
            "--workdir", str(workdir),
        ]
    )
    report = e2e.run(args)
    assert "distribution_switch" in report, report
    sw = report["distribution_switch"]
    assert sw["from_app"] == "qt" and sw["to_app"] == "tauri"
    assert (workdir / "home" / "starts").read_text() == "3"  # qt -> tauri -> qt
    if failure_mode in (None, "tauri_without_watcher_logs"):
        # The Qt run left aw-watcher-* logs in the shared HOME; a Tauri leg that
        # writes none of its own must not be failed for them.
        assert sw["failures"] == [], report
        assert report["passed"] is True, report
    elif failure_mode == "duplicate_autostart":
        assert report["passed"] is False
        assert any("duplicate autostart entries" in f for f in sw["forward"]["failures"])
    elif failure_mode == "multi_listener":
        assert report["passed"] is False
        assert any("multiple processes listening on port" in f for f in sw["forward"]["failures"])
        assert not any("still running" in f for f in report["failures"]), report
    elif failure_mode == "lose_data":
        assert report["passed"] is False
        assert any("gone after a restart" in f for f in sw["forward"]["failures"])


@pytest.mark.skipif(sys.platform == "win32", reason="Windows does not seed an isolated standard install")
@pytest.mark.parametrize("writer,expect_failure", [("aw-tauri", False), ("aw-qt", True)])
def test_distribution_switch_attributes_standard_install_writes(tmp_path, monkeypatch, writer, expect_failure):
    # Tauri's writes to the standard install are the known research gap; Qt's
    # stay failures even when a Tauri switch leg ran in the same HOME.
    for bundle, name in (("qt-bundle", "aw-qt"), ("tauri-bundle", "aw-tauri")):
        entry = tmp_path / bundle / "activitywatch" / name
        entry.parent.mkdir(parents=True)
        entry.write_text(f"#!{sys.executable}\n{FAKE_SERVER}")
        entry.chmod(0o755)
    port = _free_port()
    monkeypatch.setenv("FAKE_AW_PORT", str(port))
    monkeypatch.setenv("FAKE_AW_WRITE_STANDARD_FOR", writer)
    args = e2e.parse_args(
        [
            str(tmp_path / "qt-bundle"),
            "--app", "qt",
            "--edition", "research",
            "--switch-to", str(tmp_path / "tauri-bundle"),
            "--switch-app", "tauri",
            "--port", str(port),
            "--duration", "1",
            "--interval", "0.5",
            "--restart-settle", "0",
            "--restart-module-wait", "1",
            "--startup-timeout", "10",
            "--shutdown-timeout", "5",
            "--workdir", str(tmp_path / "work"),
        ]
    )
    report = e2e.run(args)
    # Starts: 1 = first run (qt), 2 = switch to tauri, 3 = back to qt.
    markers = {"aw-qt": ["written-by-aw-qt-1", "written-by-aw-qt-3"], "aw-tauri": ["written-by-aw-tauri-2"]}[writer]
    failed = [f for f in report["failures"] if "changed the standard install" in f]
    warned = [w for w in report.get("warnings", []) if "changed the standard install" in w]
    reported, other = (failed, warned) if expect_failure else (warned, failed)
    assert not other, report
    assert len(reported) == len(markers), report
    for marker, message in zip(markers, reported):
        assert marker in message, report
        assert any(marker in c for c in report["standard_install_changes"]), report


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="only Linux knows aw-qt's watchers beforehand")
@pytest.mark.parametrize("silent", [None, "aw-qt", "aw-tauri"])
def test_switch_from_tauri_waits_for_qt_watchers_it_has_not_seen(tmp_path, monkeypatch, silent):
    # A Tauri first run may leave no aw-watcher-* logs. The Qt leg must still
    # fail when its own watchers never reach the server.
    for bundle, name in (("qt-bundle", "aw-qt"), ("tauri-bundle", "aw-tauri")):
        entry = tmp_path / bundle / "activitywatch" / name
        entry.parent.mkdir(parents=True)
        entry.write_text(f"#!{sys.executable}\n{FAKE_SERVER}")
        entry.chmod(0o755)
    port = _free_port()
    monkeypatch.setenv("FAKE_AW_PORT", str(port))
    if silent:
        monkeypatch.setenv("FAKE_AW_NO_WATCHER_LOGS_FOR", silent)
    report = e2e.run(
        e2e.parse_args(
            [
                str(tmp_path / "tauri-bundle"),
                "--app", "tauri",
                "--switch-to", str(tmp_path / "qt-bundle"),
                "--switch-app", "qt",
                "--port", str(port),
                "--duration", "1",
                "--interval", "0.5",
                "--restart-settle", "0",
                "--restart-module-wait", "1",
                "--startup-timeout", "10",
                "--shutdown-timeout", "5",
                "--workdir", str(tmp_path / "work"),
            ]
        )
    )
    sw = report["distribution_switch"]
    missing = [f for f in sw["failures"] if "did not connect to the server" in f]
    if silent == "aw-qt":
        assert len(missing) == 2 and all(f.startswith("[tauri->qt]") for f in missing), report
        assert report["passed"] is False
    else:
        assert sw["failures"] == [], report


def test_switch_leg_watchers_per_distribution(monkeypatch):
    prefixes = ("aw-watcher-afk_", "aw-watcher-window_", "aw-watcher-web-")
    qt = {"aw-watcher-afk", "aw-watcher-window"}
    monkeypatch.setattr(e2e.sys, "platform", "linux")
    assert e2e.switch_leg_watchers("qt", (), prefixes) == qt
    assert e2e.switch_leg_watchers("tauri", (), prefixes) == set()
    assert e2e.switch_leg_watchers("tauri", qt, prefixes) == qt
    monkeypatch.setattr(e2e.sys, "platform", "darwin")
    assert e2e.switch_leg_watchers("qt", (), prefixes) == set()
