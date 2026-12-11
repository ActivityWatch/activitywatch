import importlib.util
import os
import plistlib
import stat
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
        ("v0.14.2", "v0.14.3", False),
        ("", "v0.14.3", False),
    ],
)
def test_version_matches(reported, expected, ok):
    assert e2e.version_matches(reported, expected) is ok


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



def test_zipfile_fallback_chmods_the_written_path_not_the_member_name(tmp_path, monkeypatch):
    # The fallback (Windows, or no unzip) must not chmod outside dest: extract()
    # strips "..", but the raw member name still points at the parent dir.
    monkeypatch.setattr(e2e.shutil, "which", lambda _name: None)
    outside = tmp_path / "victim"
    outside.write_text("")
    outside.chmod(0o600)
    archive = tmp_path / "a.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        info = zipfile.ZipInfo("../victim")
        info.external_attr = (stat.S_IFREG | 0o755) << 16
        zf.writestr(info, "x")
    dest = tmp_path / "out"
    dest.mkdir()
    e2e._extract_zip(archive, dest)
    assert (dest / "victim").read_text() == "x"
    if os.name != "nt":
        assert stat.S_IMODE(outside.stat().st_mode) == 0o600

def test_unsupported_artifact_is_a_setup_error(tmp_path):
    f = tmp_path / "activitywatch-v0.14.3-linux-x86_64.deb"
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


def test_files_under_names_written_files(tmp_path):
    d = tmp_path / "activitywatch" / "aw-qt"
    d.mkdir(parents=True)
    (d / "aw-qt.toml").write_text("")
    assert e2e.files_under([tmp_path / "activitywatch"]) == [str(d / "aw-qt.toml")]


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


@pytest.mark.parametrize("app", ["qt", "tauri"])
def test_tauri_research_privacy_checks_are_known_gaps(app, tmp_path, monkeypatch):
    """A leaky export fails Qt research but is a named known gap on Tauri."""
    import io

    home = tmp_path / "home"
    (home / ".local" / "share" / "activitywatch").mkdir(parents=True)
    (home / ".local" / "share" / "activitywatch-research").mkdir(parents=True)
    monkeypatch.setattr(e2e.socket, "gethostname", lambda: "leaky-host")
    monkeypatch.setattr(e2e, "get_json", lambda url, timeout=3.0: {"profile": "research"})
    monkeypatch.setattr(e2e.urllib.request, "urlopen", lambda url, timeout=30: io.BytesIO(b'{"leaky-host": 1}'))
    monkeypatch.setattr(e2e, "http_status", lambda url, timeout=10.0: (200, "text/csv"))
    monkeypatch.setattr(e2e, "bundle_contains", lambda root, needle: True)
    buckets = {"aw-watcher-afk_": ["aw-watcher-afk_leaky-host"]}

    result = e2e.research_checks("http://127.0.0.1:5667/api/0", tmp_path, home, buckets, app)

    privacy = [*result["failures"], *result["known_gaps"]]
    assert any("real hostname" in f for f in privacy)
    assert any("CSV export" in f for f in privacy)
    if os.name != "nt":
        assert any("standard dirs" in f for f in privacy)
    if app == "tauri":
        assert result["failures"] == []
        assert len(result["known_gaps"]) == len(privacy)
    else:
        assert result["known_gaps"] == []


def test_tauri_research_still_fails_on_wrong_profile(tmp_path, monkeypatch):
    import io

    monkeypatch.setattr(e2e, "get_json", lambda url, timeout=3.0: {"profile": "default"})
    monkeypatch.setattr(e2e.urllib.request, "urlopen", lambda url, timeout=30: io.BytesIO(b"{}"))
    monkeypatch.setattr(e2e, "bundle_contains", lambda root, needle: True)

    result = e2e.research_checks("http://127.0.0.1:5667/api/0", tmp_path, tmp_path, {}, "tauri")

    assert any("profile" in f for f in result["failures"])
