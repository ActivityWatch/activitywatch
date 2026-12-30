import contextlib
import importlib.util
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "e2e" / "bundle_faults.py"
SPEC = importlib.util.spec_from_file_location("bundle_faults", SCRIPT)
assert SPEC and SPEC.loader
faults = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(faults)

linux_only = pytest.mark.skipif(sys.platform != "linux", reason="reads /proc")


@pytest.mark.parametrize("app", ["qt", "tauri"])
def test_a_seed_replays_the_same_plan(app):
    for fault in faults.FAULTS:
        assert faults.make_plan(7, fault, app) == faults.make_plan(7, fault, app)
        assert faults.make_plan(7, fault, app) != faults.make_plan(8, fault, app)


def test_plans_stay_within_their_limits():
    for seed in range(200):
        assert 5 <= faults.make_plan(seed, "empty-desktop", "qt")["empty_for"] <= faults.MAX_EMPTY
        delays = faults.make_plan(seed, "slow-start", "qt")["delays"]
        assert set(delays) == {*faults.SERVERS, *faults.WATCHERS}
        assert all(0 <= s <= faults.MAX_DELAY for s in delays.values())
        freezes = faults.make_plan(seed, "freeze", "qt")["freezes"]
        assert {f["target"] for f in freezes} == {"server", "aw-watcher-afk", "aw-watcher-window"}
        assert all(1 <= f["seconds"] <= faults.MAX_FREEZE for f in freezes)


def test_tauri_freezes_the_app_since_the_server_runs_inside_it():
    freezes = faults.make_plan(1, "freeze", "tauri")["freezes"]
    assert {f["target"] for f in freezes} == {"aw-tauri", "aw-awatcher"}


def test_parse_stat_handles_spaces_and_parens_in_the_command():
    assert faults.parse_stat("12 (a b) (c) S 7 12 12 0") == (7, "S")


def test_module_name_sees_through_the_delay_wrapper():
    assert faults.module_name("/x/aw-awatcher") == "aw-awatcher"
    assert faults.module_name("/x/.aw-awatcher.real") == "aw-awatcher"


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell wrapper")
def test_a_delayed_module_starts_late_with_its_own_arguments(tmp_path):
    exe = tmp_path / "it's here" / "aw-watcher-afk"
    exe.parent.mkdir()
    exe.write_text('#!/bin/sh\nprintf "%s|" "$@"\n')
    exe.chmod(0o755)
    assert faults.module_executables(tmp_path, ["aw-watcher-afk"]) == {"aw-watcher-afk": exe}
    started = faults.delay_module(exe, 0.5)
    assert not faults.wait_for_files([started], 0.1)
    start = time.monotonic()
    out = subprocess.run([str(exe), "--port", "a b"], capture_output=True, text=True, check=True).stdout
    assert out == "--port|a b|"
    assert time.monotonic() - start >= 0.5
    assert faults.wait_for_files([started], 0)
    # Discovery globs aw-*; the real program must not look like a second module.
    assert [p.name for p in exe.parent.glob("aw-*")] == ["aw-watcher-afk"]


@linux_only
def test_frozen_stops_a_process_and_continues_it_even_on_error():
    proc = subprocess.Popen(["sleep", "60"])

    def state():
        return faults.parse_stat(Path(f"/proc/{proc.pid}/stat").read_text())[1]

    def wait_for(wanted):
        deadline = time.monotonic() + 5
        while state() not in wanted and time.monotonic() < deadline:
            time.sleep(0.01)
        return state() in wanted

    def fail_while_frozen():
        with faults.frozen([proc.pid]):
            assert wait_for("T")
            raise RuntimeError

    try:
        pytest.raises(RuntimeError, fail_while_frozen)
        assert wait_for("SR")
    finally:
        proc.kill()
        proc.wait()


@linux_only
def test_descendants_finds_grandchildren_by_executable_name():
    proc = subprocess.Popen(["sh", "-c", "sleep 60 & wait"], start_new_session=True)
    try:
        deadline = time.monotonic() + 5
        while not faults.pids_of(proc.pid, "sleep") and time.monotonic() < deadline:
            time.sleep(0.02)
        assert len(faults.pids_of(proc.pid, "sleep")) == 1
    finally:
        os.killpg(proc.pid, 9)
        proc.wait()


def event(start, duration, title="t"):
    stamp = datetime.fromtimestamp(start, timezone.utc).isoformat()
    return {"timestamp": stamp, "duration": duration, "data": {"title": title}}


def test_only_events_reaching_past_the_fault_count_as_recorded():
    assert not faults.recorded([], 100)
    assert not faults.recorded([event(90, 5)], 100)
    assert faults.recorded([event(90, 15)], 100)
    assert not faults.recorded([event(90, 15, "old")], 100, "new")
    assert faults.recorded([event(101, 1, "new")], 100, "new")


def fake_desktop(monkeypatch, buckets, events):
    monkeypatch.setattr(faults, "focused_window", lambda title: contextlib.nullcontext())
    monkeypatch.setattr(faults.e2e, "_burst_x11", lambda seconds: time.sleep(0.01))
    monkeypatch.setattr(faults.e2e, "get_json", lambda url, timeout=3: dict.fromkeys(buckets))
    monkeypatch.setattr(faults, "recent_events", lambda base, bucket, since: events(bucket, since))


def test_buckets_without_new_events_are_not_a_recovery(monkeypatch):
    """ActivityWatch/aw-tauri#370: the buckets exist, the watcher is gone."""
    fake_desktop(monkeypatch, ["aw-watcher-window_h", "aw-watcher-afk_h"], lambda bucket, since: [])
    result = faults.check_recovery("http://x", "title", 0.1)
    assert result["failures"] == ["no new window events within 0s", "no new afk events within 0s"]


def test_both_watchers_must_record_again(monkeypatch):
    def events(bucket, since):
        return [event(since, 5, "title")] if "window" in bucket else []

    fake_desktop(monkeypatch, ["aw-watcher-window_h", "aw-watcher-afk_h"], events)
    result = faults.check_recovery("http://x", "title", 0.4)
    assert result["recovered_after_s"]["window"] is not None
    assert result["failures"] == ["no new afk events within 0s"]


def test_events_seen_after_the_deadline_are_too_late(monkeypatch):
    fake_desktop(monkeypatch, ["aw-watcher-window_h", "aw-watcher-afk_h"], lambda b, since: [event(since, 5, "title")])
    monkeypatch.setattr(faults.e2e, "_burst_x11", lambda seconds: time.sleep(0.2))
    result = faults.check_recovery("http://x", "title", 0.1)
    assert result["recovered_after_s"] == {"window": None, "afk": None}
    assert len(result["failures"]) == 2


def test_recovery_survives_a_server_that_is_still_coming_back(monkeypatch):
    fake_desktop(monkeypatch, ["aw-watcher-window_h", "aw-watcher-afk_h"], lambda b, since: [event(since, 5, "title")])
    working, calls = faults.e2e.get_json, []

    def flaky(url, timeout=3):
        calls.append(url)
        if len(calls) < 3:
            raise ConnectionResetError
        return working(url)

    monkeypatch.setattr(faults.e2e, "get_json", flaky)
    assert faults.check_recovery("http://x", "title", 5)["failures"] == []


def test_tauri_starts_as_a_later_login(tmp_path, monkeypatch):
    monkeypatch.setattr(faults.sys, "platform", "linux")
    faults.write_login_config(tmp_path, "qt", 5600)
    assert list(tmp_path.iterdir()) == []
    faults.write_login_config(tmp_path, "tauri", 5600)
    config = tmp_path / ".config/activitywatch/aw-tauri/config.toml"
    assert config.read_text() == "port = 5600\ndiscovery_paths = []\n"


@pytest.mark.parametrize("failures,code", [([], 0), (["no new afk events"], 1)])
def test_exit_code_and_report(monkeypatch, tmp_path, failures, code):
    artifact = tmp_path / "activitywatch-v1-linux-x86_64.zip"
    artifact.touch()
    monkeypatch.setattr(faults, "run_fault", lambda fault, plan, *a: {"fault": fault, "plan": plan, "failures": failures})
    report = tmp_path / "report.json"
    args = [str(artifact), "--seed", "5", "--workdir", str(tmp_path / "w"), "--report", str(report)]
    assert faults.main(args) == code
    data = json.loads(report.read_text())
    assert data["seed"] == 5 and data["passed"] is (code == 0)
    assert [r["fault"] for r in data["results"]] == list(faults.FAULTS)


def test_a_display_error_keeps_failures_from_earlier_freezes(monkeypatch, tmp_path):
    artifact = tmp_path / "activitywatch-v1-linux-x86_64.zip"
    artifact.touch()
    for name in ("check_display", "reset_desktop"):
        monkeypatch.setattr(faults, name, lambda: None)
    monkeypatch.setattr(faults, "focused_window", lambda title: contextlib.nullcontext())
    monkeypatch.setattr(faults, "frozen", lambda pids: contextlib.nullcontext())
    monkeypatch.setattr(faults, "pids_of", lambda root, target: [1])
    monkeypatch.setattr(faults, "descendants", lambda root: {})
    monkeypatch.setattr(faults, "make_plan", lambda *a: {"freezes": [{"target": t, "seconds": 0} for t in ("server", "x")]})
    for name, value in {
        "port_in_use": False, "unpack": tmp_path, "find_entrypoint": tmp_path / "aw-qt", "wait_for_server": {},
        "shutdown": {}, "launch": SimpleNamespace(pid=1, poll=lambda: None),
    }.items():
        monkeypatch.setattr(faults.e2e, name, lambda *a, value=value, **k: value)
    checks = iter([[], ["no new afk events within 30s"]])

    def check_recovery(base, title, within):
        for failures in checks:
            return {"recovered_after_s": {}, "failures": failures}
        raise faults.e2e.SetupError("window never mapped")

    monkeypatch.setattr(faults, "check_recovery", check_recovery)
    report = tmp_path / "report.json"
    args = [str(artifact), "--fault", "freeze", "--workdir", str(tmp_path / "w"), "--report", str(report)]
    assert faults.main(args) == 1
    result = json.loads(report.read_text())["results"][0]
    assert result["failures"] == ["after freezing server for 0s: no new afk events within 30s"]
    assert result["setup_error"] == "window never mapped"


@pytest.mark.parametrize("found,code", [([], 2), (["no new afk events"], 1)])
def test_a_fault_that_cannot_run_keeps_the_other_results(monkeypatch, tmp_path, found, code):
    artifact = tmp_path / "activitywatch-v1-linux-x86_64.zip"
    artifact.touch()

    def run_fault(fault, plan, *args):
        if fault == "slow-start":
            raise faults.e2e.SetupError("the desktop is not empty")
        return {"fault": fault, "plan": plan, "failures": found}

    monkeypatch.setattr(faults, "run_fault", run_fault)
    report = tmp_path / "report.json"
    assert faults.main([str(artifact), "--workdir", str(tmp_path / "w"), "--report", str(report)]) == code
    results = json.loads(report.read_text())["results"]
    assert [r["fault"] for r in results] == list(faults.FAULTS)
    assert results[1]["setup_error"] == "the desktop is not empty"


def test_setup_problems_are_not_reported_as_bundle_failures(monkeypatch, tmp_path):
    artifact = tmp_path / "activitywatch-research-v1-linux-x86_64.zip"
    artifact.touch()
    assert faults.main([str(artifact), "--workdir", str(tmp_path / "w")]) == 2
    assert faults.main([str(tmp_path / "missing.zip")]) == 2


def nightly_step():
    workflow = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["e2e-tier0"]["steps"]
    return next(step for step in steps if step.get("name") == "Inject faults (nightly)")


def test_faults_run_nightly_and_never_gate_a_release():
    assert "github.event_name == 'schedule'" in nightly_step()["if"]


@pytest.mark.skipif(sys.platform != "linux", reason="the step runs on Linux")
@pytest.mark.parametrize("app,expected", [
    ("qt", "activitywatch-v1-linux-x86_64.zip"),
    ("tauri", "activitywatch-tauri-v1-linux-x86_64.AppImage"),
])
def test_nightly_picks_the_standard_bundle(tmp_path, app, expected):
    dist = tmp_path / "dist" / "builds"
    dist.mkdir(parents=True)
    for name in ("activitywatch-v1-linux-x86_64.zip", "activitywatch-linux-x86_64.AppImage",
                 "activitywatch-research-v1-linux-x86_64.zip", "activitywatch-tauri-v1-linux-x86_64.zip",
                 "activitywatch-tauri-v1-linux-x86_64.AppImage", "activitywatch-tauri-research-v1-linux-x86_64.AppImage"):
        (dist / name).touch()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "python3"
    fake.write_text('#!/bin/sh\necho "$2" >> calls\n')
    fake.chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "APP": app}
    subprocess.run(["bash", "-c", nightly_step()["run"]], cwd=tmp_path, env=env, check=True)
    assert [Path(p).name for p in (tmp_path / "calls").read_text().split()] == [expected]
