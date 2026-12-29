import importlib.util
import json
import os
import sys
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

linux_only = pytest.mark.skipif(sys.platform != "linux", reason="reads /proc")


def passes(second, third):
    return {"pass 2": second, "pass 3": third}


def test_the_measured_leak_fails_and_the_fix_passes():
    # aw-server d296054 and ActivityWatch/aw-server#304, measured with this script.
    assert "more than 300 MB" in cost.check(passes(449.8, 449.8), 300)[0]
    assert cost.check(passes(52.0, 52.0), 300) == []


def test_growth_fails_below_the_limit():
    failures = cost.check(passes(100, 111), 300)
    assert len(failures) == 1 and "keeps growing" in failures[0]
    assert cost.check(passes(100, 109), 300) == []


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


def test_the_server_is_told_apart_from_the_rest():
    row = {"mb": 50.0}
    assert cost.server_mb({"aw-server": row, "aw-qt": row}, "qt") == 50
    assert cost.server_mb({"aw-tauri": row, "WebKitWebProcess": row}, "tauri") == 50
    with pytest.raises(cost.e2e.SetupError):
        cost.server_mb({"aw-qt": row}, "qt")


@linux_only
def test_usage_of_a_live_process():
    rows = cost.usage(os.getpid())
    assert rows[Path(os.readlink("/proc/self/exe")).name]["mb"] > 1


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


def report_of(monkeypatch, tmp_path, results):
    """main() with run_bundle replaced: (exit code, JSON report)."""
    calls = iter(results)

    def fake(*args):
        result = next(calls)
        if isinstance(result, Exception):
            raise result
        return dict(result)

    monkeypatch.setattr(cost, "run_bundle", fake)
    monkeypatch.setattr(cost.sys, "platform", "linux")
    out = tmp_path / "report.json"
    code = cost.main(["new.zip", "--compare-to", "old.zip", "--workdir", str(tmp_path), "--report", str(out)])
    return code, json.loads(out.read_text())


def test_only_the_new_bundle_can_fail(monkeypatch, tmp_path):
    good, bad = {"failures": []}, {"failures": ["the server takes 450 MB"]}
    assert report_of(monkeypatch, tmp_path, [good, bad])[0] == 0
    assert report_of(monkeypatch, tmp_path, [bad, good])[0] == 1
    code, report = report_of(monkeypatch, tmp_path, [good, cost.e2e.SetupError("did not start")])
    assert code == 0 and report["compared_to"] == {"error": "did not start"}
    assert report_of(monkeypatch, tmp_path, [cost.e2e.SetupError("did not start")])[0] == 2


def test_the_release_workflow_runs_it_on_nightlies_and_tags_only():
    jobs = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8"))["jobs"]
    steps = [s for s in jobs["e2e-tier0"]["steps"] if "bundle_cost.py" in s.get("run", "")]
    assert len(steps) == 1
    condition = steps[0]["if"]
    assert "'schedule'" in condition and "refs/tags/" in condition and "pull_request" not in condition
