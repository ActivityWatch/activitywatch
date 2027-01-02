import importlib.util
import json
import os
import socket
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "e2e" / "bundle_cost.py"
SPEC = importlib.util.spec_from_file_location("bundle_cost", SCRIPT)
assert SPEC and SPEC.loader
cost = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cost)


@pytest.mark.parametrize(
    "platform,relative",
    [
        ("linux", "home/.config/activitywatch/aw-tauri/config.toml"),
        ("darwin", "home/Library/Application Support/activitywatch/aw-tauri/config.toml"),
        ("win32", "real-local/activitywatch/aw-tauri/config.toml"),
    ],
)
def test_login_config_uses_the_bundled_tauri_platform_root(tmp_path, monkeypatch, platform, relative):
    monkeypatch.setattr(cost.faults.sys, "platform", platform)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "real-local"))
    home = tmp_path / "home"
    home.mkdir()
    cost.faults.write_login_config(home, "qt", 5678)
    assert list(home.iterdir()) == []
    assert not (tmp_path / "real-local").exists()
    cost.faults.write_login_config(home, "tauri", 5678)
    assert (tmp_path / relative).read_text() == "port = 5678\ndiscovery_paths = []\n"
    assert list(tmp_path.rglob("config.toml")) == [tmp_path / relative]


def check(second, third, whole=0, limit=100, web_views=0):
    server = {"pass 2": second, "pass 3": third, cost.WHOLE: whole}
    return cost.check(server, {step: mb + web_views for step, mb in server.items()}, limit)


def test_the_measured_leak_fails_and_the_fix_passes():
    # aw-server d296054 and ActivityWatch/aw-server#304, measured with this script.
    assert "more than 100 MB" in check(449.8, 449.8)[0]
    assert check(52.0, 52.0) == []


def test_growth_fails_below_the_limit():
    failures = check(80, 89)
    assert len(failures) == 1 and "keeps growing" in failures[0]
    assert check(80, 87) == []


def test_memory_kept_after_the_whole_period_fails():
    # aw-server-rust 2ba7b6be: fine day by day, 889 MB after one query over all days.
    assert check(159, 159, 889, limit=450) == ["889 MB in use after whole period, more than 450 MB"]
    # Asking for it the first time may add to the cache; that is not growth.
    assert check(26, 26, 33) == []


def test_web_views_count_for_the_limit_but_not_as_growth():
    assert len(check(90, 90, 90, limit=200, web_views=185)) == 2
    assert check(100, 111, limit=450, web_views=185)[0].startswith("the server keeps growing: 100 MB")


def test_what_the_limit_counts():
    row = {"mb": 50.0, "peak_mb": 70.0}
    linux = {name: row for name in ("aw-tauri", "WebKitWebProcess", "WebKitNetworkProcess", "aw-awatcher", "AppRun")}
    assert cost.limited_mb(linux, "tauri") == 150
    assert cost.limited_mb({"aw-tauri": row, "msedgewebview2": row}, "tauri") == 100
    assert cost.limited_mb({"aw-qt": row, "aw-server": row, "aw-watcher-afk": row}, "qt") == 50
    assert cost.server_mb(linux, "tauri", "peak_mb") == 70


def test_the_whole_period_is_one_query_over_all_days(monkeypatch):
    asked = []
    monkeypatch.setattr(cost, "request", lambda url, payload, timeout: asked.append(payload) or b'[{"events": [1]}]')
    cost.ask_for_all("http://unused", cost.past_days(3, datetime(2025, 3, 10, tzinfo=timezone.utc)))
    assert [p["timeperiods"] for p in asked] == [["2025-03-06T00:00:00+00:00/2025-03-09T00:00:00+00:00"]]
    monkeypatch.setattr(cost, "request", lambda url, payload, timeout: b'[{"events": []}]')
    with pytest.raises(cost.e2e.SetupError, match="no events"):
        cost.ask_for_all("http://unused", cost.past_days(1))


def test_days_are_whole_and_over_long_enough_to_be_cached():
    now = datetime(2025, 3, 10, 0, 5, tzinfo=timezone.utc)
    days = cost.past_days(3, now)
    assert [f"{d:%m-%d %H:%M}" for d in days] == ["03-06 00:00", "03-07 00:00", "03-08 00:00"]
    assert now - (days[-1] + timedelta(days=1)) > timedelta(hours=12)


def test_a_day_has_all_its_events_inside_the_day_and_without_overlap():
    day = datetime(2025, 3, 6, tzinfo=timezone.utc)
    events = cost.window_events(day, 2500)
    spans = [(datetime.fromisoformat(e["timestamp"]), e["duration"]) for e in events]
    assert len(events) == 2500
    assert day <= spans[0][0] and spans[-1][0] + timedelta(seconds=spans[-1][1]) < day + timedelta(days=1)
    assert all(a + timedelta(seconds=d) <= b for (a, d), (b, _) in zip(spans, spans[1:]))
    # Titles repeat, or summing them up would cost nothing.
    assert len({e["data"]["title"] for e in events}) < 2500


def test_pss_is_the_total_line():
    assert cost.parse_pss("Rss:  900 kB\nPss:  300 kB\nPss_Anon:  200 kB\n") == 300 * 1024
    with pytest.raises(ValueError):
        cost.parse_pss("Rss: 900 kB\n")


def test_cpu_time_with_a_space_in_the_name():
    fields = ["S", "1"] + ["0"] * 9 + ["150", "50"] + ["0"] * 5
    assert cost.parse_cpu(f"42 (Web Content (x)) {' '.join(fields)}", 100) == 2.0


def test_cpu_time_of_one_step():
    before = {"aw-server": {"cpu_s": 13.59}, "aw-watcher-afk": {"cpu_s": 0.23}}
    after = {"aw-server": {"cpu_s": 43.7}, "aw-watcher-window": {"cpu_s": 0.3}}  # one restarted under another name
    assert cost.cpu_between(before, after) == {"aw-server": 30.11}


def test_the_server_is_told_apart_from_the_rest():
    row = {"mb": 50.0}
    assert cost.server_mb({"aw-server": row, "aw-qt": row}, "qt") == 50
    assert cost.server_mb({"aw-tauri": row, "WebKitWebProcess": row}, "tauri") == 50
    with pytest.raises(cost.e2e.SetupError):
        cost.server_mb({"aw-qt": row}, "qt")


def test_usage_of_a_live_process():
    """On every system of the test matrix: this process, with 200 MB more than before."""
    before = dict(cost.samples(os.getpid()))
    ballast = bytearray(200 << 20)
    ballast[::4096] = b"x" * (len(ballast) // 4096)  # touch every page, or it takes no memory
    after = dict(cost.samples(os.getpid()))
    name = max(after, key=lambda n: after[n].memory)
    grown = (after[name].memory - before[name].memory) / cost.MB
    assert 190 < grown < 230, (before, after)
    assert after[name].peak >= after[name].memory * 0.95 and 0 < after[name].cpu < 3600
    assert cost.usage(os.getpid())[name]["mb"] > 190 and len(ballast) == 200 << 20


def test_an_empty_answer_is_not_measured():
    """A server without the data would look fast and small."""

    class Empty(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            body = json.dumps([{"events": []}]).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Empty)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with pytest.raises(cost.e2e.SetupError, match="no events"):
            cost.ask_for_days(f"http://127.0.0.1:{server.server_port}", cost.past_days(1))
    finally:
        server.shutdown()
        server.server_close()


def test_processes_below_the_app_on_macos():
    ps = "  1     0 /sbin/launchd\n 10     1 /A/My App.app/Contents/MacOS/aw-qt\n 12    11 /A/x y/aw-server\n 11    10 /bin/sh\n 13     1 /bin/zsh\n"
    assert cost.parse_ps(ps, 10) == {10: "aw-qt", 11: "sh", 12: "aw-server"}
    assert cost.parse_ps(ps, 99) == {}


def test_processes_below_the_app_on_windows():
    def row(pid, parent, name):
        return {
            "ProcessId": pid, "ParentProcessId": parent, "Name": name, "PrivatePageCount": 5 * cost.MB,
            "PeakPageFileUsage": 6 * 1024, "KernelModeTime": 10_000_000, "UserModeTime": 5_000_000,
        }

    # The idle process is its own parent.
    output = json.dumps([row(0, 0, "System Idle Process"), row(10, 4, "aw-qt.exe"), row(11, 10, "aw-server.exe"), row(12, 4, "x.exe")])
    expected = cost.Sample(5 * cost.MB, 6 * cost.MB, 1.5)
    assert cost.parse_windows(output, 10) == [("aw-qt", expected), ("aw-server", expected)]
    assert [name for name, _ in cost.parse_windows(output, 0)] == ["System Idle Process"]


def result(server, failures=(), web_views=0):
    return {
        "app": "qt", "version": "v1", "server_mb": {"pass 3": server}, "limited_mb": {"pass 3": server + web_views},
        "server_peak_mb": 600.0, "whole_period_s": [3.5, 0.5],
        "query_cpu_s": {"pass 3": {"aw-qt": 0.01, "aw-server": 2.4}}, "seconds_per_day": {"pass 3": {"median_s": 0.1}},
        "idle_cpu_s": {"aw-qt": 0.25, "aw-server": 0.5}, "database_mb": 74.0, "failures": list(failures),
    }


def report_of(monkeypatch, tmp_path, measured, last=None):
    """main() with run_bundle replaced: (exit code, JSON report, job summary)."""

    def fake(*args):
        if isinstance(measured, Exception):
            raise measured
        return dict(measured)

    out, summary, other = tmp_path / "report.json", tmp_path / "summary.md", tmp_path / "last.json"
    summary.write_text("")
    if last is not None:
        other.write_text(json.dumps(last))
    monkeypatch.setattr(cost, "run_bundle", fake)
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    code = cost.main(["new.zip", "--compare-to", str(other), "--workdir", str(tmp_path), "--report", str(out)])
    return code, json.loads(out.read_text()), summary.read_text()


def test_exit_codes(monkeypatch, tmp_path):
    assert report_of(monkeypatch, tmp_path, result(50))[0] == 0
    assert report_of(monkeypatch, tmp_path, result(450, ["the server takes 450 MB"]))[0] == 1
    # The workflow lets a tag pass on 2, but not on 1.
    code, report, _ = report_of(monkeypatch, tmp_path, cost.e2e.SetupError("did not start"))
    assert code == 2 and report["setup_error"] == "did not start"
    # A server that dies under the load is a fault of the bundle, not of the measurement.
    code, report, _ = report_of(monkeypatch, tmp_path, cost.ServerFailed("the server failed"))
    assert code == 1 and report["failures"] == ["the server failed"]
    # A crash of the script would exit 1 by itself.
    code, report, _ = report_of(monkeypatch, tmp_path, KeyError())
    assert code == 2 and report["setup_error"] == "KeyError"


def test_a_server_that_is_gone_is_a_failure():
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{free.getsockname()[1]}/api/0"
    with pytest.raises(cost.ServerFailed, match="/query/"):
        cost.ask_for_days(url, cost.past_days(1))


def test_a_whole_period_that_takes_too_long_is_not_measured(monkeypatch):
    with socket.socket() as silent:  # accepts, never answers
        silent.bind(("127.0.0.1", 0))
        silent.listen()
        monkeypatch.setattr(cost, "WHOLE_TIMEOUT", 0.2)
        with pytest.raises(cost.e2e.SetupError, match="whole period took more than"):
            cost.ask_for_all(f"http://127.0.0.1:{silent.getsockname()[1]}", cost.past_days(1))


def test_a_late_timeout_preserves_measured_memory_failures(monkeypatch, tmp_path):
    monkeypatch.setattr(cost, "request", lambda url, *a, **kw: b"{}")
    monkeypatch.setattr(cost, "load", lambda *a: 1.0)
    monkeypatch.setattr(cost, "database_mb", lambda *a: 10.0)
    monkeypatch.setattr(cost, "ask_for_days", lambda *a: {"median_s": 0.1})
    monkeypatch.setattr(cost, "open_activity_page", lambda *a: "ok")
    monkeypatch.setattr(cost, "ask_for_all", lambda *a: (_ for _ in ()).throw(cost.e2e.SetupError("timed out")))
    args = cost.parse_args(["app.zip", "--limit-mb", "100", "--idle", "0"])

    # Pass 3 already exceeded the limit -> ServerFailed (exit 1), not SetupError (exit 2).
    monkeypatch.setattr(cost, "usage", lambda root: {"aw-server": {"mb": 200.0, "peak_mb": 200.0, "cpu_s": 1.0}})
    with pytest.raises(cost.ServerFailed, match="200 MB in use after pass 3, more than 100 MB"):
        cost.measure("http://unused", 1, "qt", tmp_path, args)

    # Pass 3 was within limits -> SetupError (exit 2) is preserved.
    monkeypatch.setattr(cost, "usage", lambda root: {"aw-server": {"mb": 50.0, "peak_mb": 50.0, "cpu_s": 1.0}})
    with pytest.raises(cost.e2e.SetupError, match="timed out"):
        cost.measure("http://unused", 1, "qt", tmp_path, args)


@pytest.mark.parametrize("app", ["qt", "tauri"])
@pytest.mark.parametrize("memory,expected", [(600, 1), (50, 2), (None, 2)])
@pytest.mark.parametrize("timeout_query", [1, 2])
def test_whole_period_timeout_checks_current_memory(monkeypatch, tmp_path, app, memory, expected, timeout_query):
    # Use the workflow's CLI through main(), and the real HTTP timeout path in
    # ask_for_all(): earlier passes fit, but the unanswered query holds memory.
    with socket.socket() as silent:
        silent.bind(("127.0.0.1", 0))
        silent.listen()
        base = f"http://127.0.0.1:{silent.getsockname()[1]}"
        request = cost.request
        queries = 0

        def answer(url, *args, **kwargs):
            nonlocal queries
            if not url.endswith("/query/"):
                return b"{}"
            queries += 1
            return request(url, *args, **kwargs) if queries == timeout_query else b'[{"events": [1]}]'

        monkeypatch.setattr(cost, "WHOLE_TIMEOUT", 0.1)
        monkeypatch.setattr(cost, "request", answer)
        monkeypatch.setattr(cost, "load", lambda *a: 1.0)
        monkeypatch.setattr(cost, "database_mb", lambda *a: 10.0)
        monkeypatch.setattr(cost, "ask_for_days", lambda *a: {"median_s": 0.1})
        monkeypatch.setattr(cost, "open_activity_page", lambda *a: "ok")
        readings = iter([50] * 5 + [memory])  # start, loaded, passes 1-3, timeout
        name = "aw-tauri" if app == "tauri" else "aw-server"

        def usage(root):
            mb = next(readings)
            if mb is None:
                raise OSError("process sampling failed")
            return {name: {"mb": mb, "peak_mb": 600, "cpu_s": 1}}

        monkeypatch.setattr(cost, "usage", usage)
        monkeypatch.setattr(cost, "run_bundle", lambda artifact, workdir, args: cost.measure(base, 1, app, tmp_path, args))
        out = tmp_path / "cost-new.json"
        code = cost.main(["new.zip", "--app", app, "--compare-to", str(tmp_path / "cost-last-release.json"),
                          "--workdir", str(tmp_path / "cost-new"), "--report", str(out)])
        report = json.loads(out.read_text())
        assert code == expected, report
        assert queries == timeout_query
        if expected == 1:
            assert "600 MB" in report["failures"][0] and "whole period" in report["failures"][0]
        else:
            assert "whole period took more than" in report["setup_error"]


def test_a_slow_run_gives_up_before_the_job_does():
    days = cost.past_days(1)
    for step in (cost.ask_for_days, cost.ask_for_all, lambda *args: cost.load(*args[:2], 1, args[2])):
        with pytest.raises(cost.e2e.SetupError, match="--max-minutes"):
            # The bucket requests of load() are the only ones made.
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(cost, "request", lambda url, payload: b"")
                step("http://unused", days, cost.time.monotonic() - 1)


def test_the_last_release_is_shown_but_cannot_fail(monkeypatch, tmp_path):
    code, _, summary = report_of(monkeypatch, tmp_path, result(50), result(559, ["the server takes 559 MB"]))
    assert code == 0 and "| server memory, pass 3 (MB) | 50 | 559 |" in summary
    assert "| highest server memory (MB) | 600.0 | 600.0 |" in summary and "with web views" not in summary
    assert "| processor time, pass 3, all (s) | 2.41 | 2.41 |" in summary
    assert "| processor time while idle, all (s) | 0.75 | 0.75 |" in summary
    summary = report_of(monkeypatch, tmp_path, result(50, web_views=20), result(60, web_views=30))[2]
    assert "| with web views, pass 3 (MB) | 70 | 90 |" in summary
    # The run of the last release itself adds no table.
    assert cost.main(["old.zip", "--workdir", str(tmp_path)]) == 0
    assert (tmp_path / "summary.md").read_text() == summary
    # Not there, or not measured: the new numbers still show.
    (tmp_path / "last.json").unlink()
    for last in (None, {"setup_error": "did not start"}):
        code, _, summary = report_of(monkeypatch, tmp_path, result(50), last)
        assert code == 0 and "| server memory, pass 3 (MB) | 50 |  |" in summary


def test_the_release_workflow_runs_it_on_nightlies_and_tags_only():
    jobs = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8"))["jobs"]
    steps = [s for s in jobs["e2e-tier0"]["steps"] if "bundle_cost.py" in s.get("run", "")]
    assert len(steps) == 1
    condition = steps[0]["if"]
    assert "'schedule'" in condition and "refs/tags/" in condition and "pull_request" not in condition
    # A tag must not depend on a system no nightly has measured yet.
    assert "refs/tags/') && runner.os == 'Linux'" in condition
