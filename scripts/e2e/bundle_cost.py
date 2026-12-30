#!/usr/bin/env python3
"""Measure what a packaged bundle costs to run, and fail when memory grows.

bundle_e2e.py checks that ActivityWatch records and shows the right thing. This
checks memory, processor time and speed. aw-server v0.14.4 reached 926 MB on a
Mac after 11 days, while its unit tests were green: they checked the counter of
a cache, not the memory it took (ActivityWatch/aw-server#304).

The bundle starts in a fresh home and is used like by a person with months of
data:

1. load --days days of made-up window events through the API;
2. ask for every day once, open the Activity page for one of them, then ask for
   the same days twice more;
3. ask for the whole period in one query, twice, like the Year view does;
4. leave it alone for --idle seconds with the watchers running.

Two things fail:

- limit: the app takes more than --limit-mb after the third pass or after the
  whole period (see LIMITS_MB for what counts). This is the check that finds the
  leak above: that cache fills up in the first pass. Day by day is not enough:
  aw-server-rust took 159 MB after the days and 889 MB after the whole period;
- growth: the server takes more than 10% more memory after the third pass than
  after the second. The third pass asks nothing new, so nothing should be kept.
  This finds what grows with every request.

Everything else is only reported, also the highest memory. --compare-to takes the report of another
bundle (the last release), measured before on the same machine, and prints both
next to each other; that never fails.

Memory is what each system calls a process's own share:

- Linux: PSS from /proc/PID/smaps_rollup. Shared pages count once, split between
  the processes that share them;
- macOS: the physical footprint, as `footprint` and Activity Monitor show it.
  Unlike RSS it includes compressed and swapped memory. The web views of the
  Tauri app are not its children there, so they are missing;
- Windows: private bytes.

So compare numbers only within one system. In the Tauri app the server is part
of aw-tauri, so there "server" is that process, without its web views. The web
views count for the limit: the app starts them for a dashboard nobody has opened.
The runtime of the AppImage and the watchers don't count.

On Windows the app ignores the redirected home and uses the real profile: remove
its data before each run.

Exit codes: 0 pass; 1 memory grew or is over the limit, or the server stopped
answering; 2 not measured: a setup error, a crash of this script, or no result
within --max-minutes.
"""

from __future__ import annotations

import argparse
import ctypes
import http.client
import json
import math
import os
import statistics
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional, Sequence, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bundle_e2e as e2e  # noqa: E402
import bundle_faults as faults  # noqa: E402

GROWTH = 1.10
PASSES = 3
WHOLE = "whole period"
WHOLE_TIMEOUT = 120  # seconds for one query over all days
WHOLE_SETTLE = 5  # seconds; the servers give memory back shortly after a slow answer
# Most the server and the app's web views may take, with the dashboard closed.
# The goal for Tauri is 200: 100 for the server and 100 for the app around it.
# TEMPORARY: v0.14.6 takes about 420 before the whole period. Lower this to 200
# when aw-tauri has the compressed query cache (ActivityWatch/aw-server-rust#1041)
# and starts no web view before somebody opens the dashboard
# (ActivityWatch/aw-tauri#434).
LIMITS_MB = {"qt": 100, "tauri": 450}
HOST = "cost-e2e"
WINDOW_BUCKET, AFK_BUCKET = f"aw-watcher-window_{HOST}", f"aw-watcher-afk_{HOST}"
APPS = ("Editor", "Browser", "Terminal", "Mail", "Chat", "Music", "Files", "Calendar")
MB = 1024 * 1024

# What the Activity page asks for, in short: the active events of a day, and
# their sums per app and per title.
DAY_QUERY = f"""
events = flood(query_bucket("{WINDOW_BUCKET}"));
not_afk = flood(query_bucket("{AFK_BUCKET}"));
not_afk = filter_keyvals(not_afk, "status", ["not-afk"]);
events = filter_period_intersect(events, not_afk);
title_events = sort_by_duration(merge_events_by_keys(events, ["app", "title"]));
app_events = sort_by_duration(merge_events_by_keys(title_events, ["app"]));
RETURN = {{"events": events, "title_events": title_events, "app_events": app_events, "duration": sum_durations(events)}};
""".strip()


# --- data --------------------------------------------------------------------


class ServerFailed(Exception):
    """The server ran, then refused, dropped or did not answer a request."""


def request(url: str, payload: object = None, timeout: float = 60) -> bytes:
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(url, data, {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return response.read()
    except (OSError, http.client.HTTPException) as e:  # OSError: URLError, timeouts and lost connections
        raise ServerFailed(f"the server failed on {url}: {e or type(e).__name__}") from e


def past_days(count: int, today: Optional[datetime] = None) -> List[datetime]:
    """Whole UTC days that ended at least a day ago, so the server may cache them."""
    midnight = (today or datetime.now(timezone.utc)).replace(hour=0, minute=0, second=0, microsecond=0)
    return [midnight - timedelta(days=n) for n in range(count + 1, 1, -1)]


def window_events(day: datetime, count: int) -> List[dict]:
    """`count` events in the 16 hours from 06:00, every third title seen before."""
    step = 16 * 3600 / count
    events = []
    for i in range(count):
        page = i // 3 if i % 3 == 0 else i
        title = f"{day:%Y-%m-%d} document {page:05d} - a window title of about the usual length"
        start = day + timedelta(hours=6, seconds=i * step)
        data = {"app": APPS[i % len(APPS)], "title": title}
        events.append({"timestamp": start.isoformat(), "duration": round(step * 0.9, 3), "data": data})
    return events


def in_time(deadline: float) -> None:
    if time.monotonic() > deadline:
        raise e2e.SetupError("not finished within --max-minutes")


def load(base: str, days: Sequence[datetime], per_day: int, deadline: float = math.inf) -> float:
    """Seconds it took to store the made-up history."""
    start = time.monotonic()
    for bucket, client, kind in (
        (WINDOW_BUCKET, "aw-watcher-window", "currentwindow"), (AFK_BUCKET, "aw-watcher-afk", "afkstatus")
    ):
        request(f"{base}/buckets/{bucket}", {"client": client, "type": kind, "hostname": HOST})
    for day in days:
        in_time(deadline)
        active = {"timestamp": (day + timedelta(hours=6)).isoformat(), "duration": 16 * 3600, "data": {"status": "not-afk"}}
        request(f"{base}/buckets/{AFK_BUCKET}/events", [active])
        request(f"{base}/buckets/{WINDOW_BUCKET}/events", window_events(day, per_day))
    return time.monotonic() - start


def ask_for_days(base: str, days: Sequence[datetime], deadline: float = math.inf) -> Dict[str, float]:
    """One pass over all days, one request each. Every day must have its events."""
    seconds = []
    for day in days:
        in_time(deadline)
        period = f"{day.isoformat()}/{(day + timedelta(days=1)).isoformat()}"
        start = time.monotonic()
        body = request(f"{base}/query/", {"query": DAY_QUERY.splitlines(), "timeperiods": [period]})
        seconds.append(time.monotonic() - start)
        if not json.loads(body)[0]["events"]:
            raise e2e.SetupError(f"no events for {day:%Y-%m-%d}; the measurement would mean nothing")
    return {"median_s": round(statistics.median(seconds), 3), "slowest_s": round(max(seconds), 3)}


def ask_for_all(base: str, days: Sequence[datetime], deadline: float = math.inf) -> float:
    """Seconds for one query over the whole period."""
    in_time(deadline)
    period = f"{days[0].isoformat()}/{(days[-1] + timedelta(days=1)).isoformat()}"
    start = time.monotonic()
    try:
        body = request(f"{base}/query/", {"query": DAY_QUERY.splitlines(), "timeperiods": [period]}, WHOLE_TIMEOUT)
    except ServerFailed as e:
        cause = getattr(e.__cause__, "reason", e.__cause__)
        if isinstance(cause, TimeoutError):  # measure() checks memory before treating this as unmeasured
            raise e2e.SetupError(f"the whole period took more than {WHOLE_TIMEOUT} s") from e
        raise
    seconds = time.monotonic() - start
    if not json.loads(body)[0]["events"]:
        raise e2e.SetupError("no events for the whole period; the measurement would mean nothing")
    return round(seconds, 3)


def open_activity_page(base: str, day: datetime, profile: Path) -> str:
    """Let the web UI ask its own questions once. What it shows is bundle_e2e.py's job."""
    browser = e2e.find_browser()
    if browser is None:
        return "skipped: no browser found"
    url = f"{base.removesuffix('/api/0')}/#/activity/{HOST}/day/{day:%Y-%m-%d}"
    cmd = [
        browser, "--headless=new", "--no-sandbox", "--disable-gpu", f"--user-data-dir={profile}",
        "--virtual-time-budget=20000", "--dump-dom", url,
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=120)
    except subprocess.TimeoutExpired:
        return "the browser did not finish in 120s"
    return "opened" if result.returncode == 0 else f"the browser exited {result.returncode}"


# --- processes ---------------------------------------------------------------


class Sample(NamedTuple):
    memory: int  # bytes
    peak: int  # bytes
    cpu: float  # seconds, user and system


def parse_pss(rollup: str) -> int:
    """Bytes from smaps_rollup's `Pss:` line (not Pss_Anon and the like)."""
    for line in rollup.splitlines():
        if line.startswith("Pss:"):
            return int(line.split()[1]) * 1024
    raise ValueError("no Pss line")


def parse_cpu(stat: str, ticks: int) -> float:
    """User and system seconds from /proc/PID/stat."""
    fields = stat.rpartition(")")[2].split()
    return (int(fields[11]) + int(fields[12])) / ticks


def sample_linux(pid: int) -> Sample:
    proc = Path(f"/proc/{pid}")
    status = (proc / "status").read_text()
    # The kernel keeps no highest PSS, so the peak is that of RSS.
    peak = next((int(line.split()[1]) * 1024 for line in status.splitlines() if line.startswith("VmHWM:")), 0)
    cpu = parse_cpu((proc / "stat").read_text(errors="replace"), os.sysconf("SC_CLK_TCK"))
    return Sample(parse_pss((proc / "smaps_rollup").read_text()), peak, cpu)


def sample_macos(pid: int) -> Sample:
    """struct rusage_info_v4 of <sys/resource.h>: a 16-byte UUID, then 64-bit numbers."""
    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    info = (ctypes.c_uint64 * 64)()  # more than v4 needs
    if lib.proc_pid_rusage(pid, 4, ctypes.byref(info)) != 0:
        raise OSError(ctypes.get_errno(), f"proc_pid_rusage({pid})")
    timebase = (ctypes.c_uint32 * 2)()  # times are in ticks of numer/denom nanoseconds
    lib.mach_timebase_info(ctypes.byref(timebase))
    fields = info[2:]  # user_time, system_time, ..., [7] phys_footprint, ..., [28] lifetime_max_phys_footprint
    return Sample(fields[7], fields[28], (fields[0] + fields[1]) * timebase[0] / timebase[1] / 1e9)


def below(root: int, parents: Dict[int, int]) -> List[int]:
    """`root` and every process that descends from it."""
    found = [root]
    for pid in found:
        found += [child for child, parent in parents.items() if parent == pid and child not in found]
    return found


def parse_ps(output: str, root: int) -> Dict[int, str]:
    """{pid: name} below `root` from `ps -axo pid=,ppid=,comm=`."""
    rows = [line.split(None, 2) for line in output.splitlines()]
    table = {int(row[0]): (int(row[1]), Path(row[2]).name) for row in rows if len(row) == 3}
    return {pid: table[pid][1] for pid in below(root, {pid: row[0] for pid, row in table.items()}) if pid in table}


WINDOWS_PROCESSES = (
    "Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId,Name,"
    "PrivatePageCount,PeakPageFileUsage,KernelModeTime,UserModeTime | ConvertTo-Json -Compress"
)


def parse_windows(output: str, root: int) -> List[Tuple[str, Sample]]:
    """Private bytes, their peak (in KB) and 100 ns processor times from Win32_Process."""
    table = {row["ProcessId"]: row for row in json.loads(output)}
    rows = [table[pid] for pid in below(root, {pid: row["ParentProcessId"] for pid, row in table.items()}) if pid in table]
    return [
        (
            row["Name"].removesuffix(".exe"),
            Sample(row["PrivatePageCount"], row["PeakPageFileUsage"] * 1024, (row["KernelModeTime"] + row["UserModeTime"]) / 1e7),
        )
        for row in rows
    ]


def samples(root: int) -> List[Tuple[str, Sample]]:
    """(module, sample) of every process below `root`."""
    if sys.platform == "win32":
        cmd = ["powershell", "-NoProfile", "-Command", WINDOWS_PROCESSES]
        return parse_windows(subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=60).stdout, root)
    if sys.platform == "darwin":
        ps = subprocess.run(["ps", "-axo", "pid=,ppid=,comm="], capture_output=True, text=True, check=True, timeout=60)
        names, sample = parse_ps(ps.stdout, root), sample_macos
    else:
        names, sample = faults.descendants(root), sample_linux
    found = []
    for pid, name in names.items():
        try:
            found.append((name, sample(pid)))
        except (OSError, ValueError, IndexError):
            continue  # exited while we were reading
    return found


def usage(root: int) -> Dict[str, Dict[str, float]]:
    """{module: memory, highest memory so far and processor time} below `root`."""
    found: Dict[str, Dict[str, float]] = {}
    for name, sample in samples(root):
        row = found.setdefault(name, {"mb": 0.0, "peak_mb": 0.0, "cpu_s": 0.0})
        row["mb"] += sample.memory / MB
        row["peak_mb"] += sample.peak / MB
        row["cpu_s"] += sample.cpu
    return {name: {key: round(value, 2) for key, value in row.items()} for name, row in sorted(found.items())}


def cpu_between(before: Dict[str, Dict[str, float]], after: Dict[str, Dict[str, float]]) -> Dict[str, float]:
    """Processor seconds per process from one step to another, for those there at both."""
    return {name: round(row["cpu_s"] - before[name]["cpu_s"], 2) for name, row in after.items() if name in before}


def server_mb(processes: Dict[str, Dict[str, float]], app: str, key: str = "mb") -> float:
    names = ("aw-tauri",) if app == "tauri" else faults.SERVERS
    rows = [row[key] for name, row in processes.items() if name in names]
    if not rows:
        raise e2e.SetupError(f"no server among the processes: {sorted(processes)}")
    return round(sum(rows), 1)


def limited_mb(processes: Dict[str, Dict[str, float]], app: str) -> float:
    """What the limit is for: the server and the web views of the app."""
    views = [row["mb"] for name, row in processes.items() if name.startswith(("WebKit", "msedgewebview2"))]
    return round(server_mb(processes, app) + sum(views), 1)


def data_roots(home: Path) -> List[Path]:
    """Where the app keeps its files: `home`, or the real profile on Windows."""
    if sys.platform != "win32":
        return [home]
    return [Path(os.environ[key]) / "activitywatch" for key in ("LOCALAPPDATA", "APPDATA") if key in os.environ]


def database_mb(home: Path) -> float:
    """All SQLite files, with what still sits in the write-ahead log."""
    files = [f for root in data_roots(home) for f in root.rglob("*.db*") if f.is_file()]
    if not files:
        raise e2e.SetupError(f"no database below {data_roots(home)}")
    return round(sum(f.stat().st_size for f in files) / MB, 1)


# --- measuring ---------------------------------------------------------------


def check(server: Dict[str, float], limited: Dict[str, float], limit_mb: float) -> List[str]:
    before, last = server[f"pass {PASSES - 1}"], server[f"pass {PASSES}"]
    failures = []
    if last > before * GROWTH:
        failures.append(
            f"the server keeps growing: {before:.0f} MB after pass {PASSES - 1}, {last:.0f} MB after pass {PASSES}, "
            "which asked for nothing new"
        )
    for step in (f"pass {PASSES}", WHOLE):
        if step in limited and limited[step] > limit_mb:
            failures.append(f"{limited[step]:.0f} MB in use after {step}, more than {limit_mb:.0f} MB")
    return failures


def measure(base: str, root: int, app: str, home: Path, args: argparse.Namespace) -> Dict[str, object]:
    """Load, ask and wait on a running app. `root` is its first process."""
    days = past_days(args.days)
    deadline = time.monotonic() + args.max_minutes * 60 - args.idle
    steps: Dict[str, Dict[str, Dict[str, float]]] = {}
    passes: Dict[str, Dict[str, float]] = {}
    report: Dict[str, object] = {"processes": steps, "seconds_per_day": passes}

    def record(step: str) -> None:
        request(f"{base}/info")  # still there?
        steps[step] = usage(root)
        print(f"{step}: server {server_mb(steps[step], app)} MB", file=sys.stderr, flush=True)

    record("start")
    report["load_s"] = round(load(base, days, args.events, deadline), 1)
    report["database_mb"] = database_mb(home)
    record("loaded")
    for n in range(1, PASSES + 1):
        passes[f"pass {n}"] = ask_for_days(base, days, deadline)
        if n == 1:
            # Before the second pass, so that its memory is not taken for growth.
            report["activity_page"] = open_activity_page(base, days[-1], home / "browser")
        record(f"pass {n}")
    limit_mb = LIMITS_MB[app] if args.limit_mb is None else args.limit_mb
    try:
        report["whole_period_s"] = [ask_for_all(base, days, deadline) for _ in range(2)]
        time.sleep(WHOLE_SETTLE)
        record(WHOLE)
        time.sleep(args.idle)
        record("idle")
    except Exception:
        server = {step: server_mb(processes, app) for step, processes in steps.items()}
        limited = {step: limited_mb(processes, app) for step, processes in steps.items()}
        failures = check(server, limited, limit_mb)
        if WHOLE not in steps:
            # The query may still hold memory after the client gives up. Read
            # the processes directly: /info could wait behind that same query.
            try:
                current = limited_mb(usage(root), app)
            except Exception:
                pass  # keep the original error and any already measured failure
            else:
                if current > limit_mb:
                    failures.append(f"{current:.0f} MB in use during {WHOLE}, more than {limit_mb:.0f} MB")
        if failures:
            raise ServerFailed("; ".join(failures)) from None
        raise
    report["idle_s"] = args.idle
    report["idle_cpu_s"] = cpu_between(steps[WHOLE], steps["idle"])
    # The first pass also has the Activity page in it.
    asked = ["loaded", *passes, WHOLE]
    report["query_cpu_s"] = {step: cpu_between(steps[last], steps[step]) for last, step in zip(asked, asked[1:])}
    server = {step: server_mb(processes, app) for step, processes in steps.items()}
    report["server_mb"] = server
    limited = {step: limited_mb(processes, app) for step, processes in steps.items()}
    report["limited_mb"] = limited
    report["server_peak_mb"] = server_mb(steps["idle"], app, "peak_mb")
    report["limit_mb"] = limit_mb
    report["failures"] = check(server, limited, limit_mb)
    return report


def run_bundle(artifact: Path, workdir: Path, args: argparse.Namespace) -> Dict[str, object]:
    if not artifact.exists():
        raise e2e.SetupError(f"artifact not found: {artifact}")
    if e2e.port_in_use(args.port):
        raise e2e.SetupError(f"port {args.port} is already in use; a result would measure the wrong server")
    if workdir.exists() and any(workdir.iterdir()):
        raise e2e.SetupError(f"{workdir} is not empty; use a fresh workdir")
    workdir.mkdir(parents=True, exist_ok=True)
    app = args.app or e2e.detect_app(artifact.name)
    entry = e2e.find_entrypoint(e2e.unpack(artifact, workdir / "unpacked"), app)
    home = workdir / "home"
    env = e2e.isolated_env(home)
    faults.write_login_config(home, app, args.port)
    base = f"http://127.0.0.1:{args.port}/api/0"
    proc = e2e.launch(entry, app, env, workdir / "entrypoint-output.log", gui=True)
    try:
        info = e2e.wait_for_server(proc, base, args.startup_timeout)
        if info is None:
            raise e2e.SetupError(f"server did not answer within {args.startup_timeout:.0f}s")
        time.sleep(args.settle)  # the watchers start after the server
        report = measure(base, proc.pid, app, home, args)
    finally:
        e2e.shutdown(proc, args.shutdown_timeout, appimage=entry.name.endswith(".AppImage"))
    return {"artifact": artifact.name, "app": app, "version": info.get("version"), **report}


def table(report: Dict[str, Any], other: Optional[Dict[str, Any]]) -> str:
    """The main numbers in Markdown, `other` (the last release) in the last column."""

    def rows(r: Dict[str, Any]) -> Dict[str, object]:
        out = {f"server memory, {step} (MB)": mb for step, mb in r["server_mb"].items()}
        if r["limited_mb"] != r["server_mb"]:
            out.update({f"with web views, {step} (MB)": mb for step, mb in r["limited_mb"].items()})
        out["highest server memory (MB)"] = r["server_peak_mb"]
        out.update({f"median per day, {n} (s)": t["median_s"] for n, t in r["seconds_per_day"].items()})
        out.update({f"processor time, {step}, all (s)": round(sum(cpu.values()), 2) for step, cpu in r["query_cpu_s"].items()})
        out["whole period, first and second time (s)"] = " / ".join(map(str, r["whole_period_s"]))
        out["processor time while idle, all (s)"] = round(sum(r["idle_cpu_s"].values()), 2)
        out["database (MB)"] = r["database_mb"]
        return out

    new, old = rows(report), rows(other) if other else {}
    lines = [f"| {report['app']} on {sys.platform} | {report['version']} | {other['version'] if other else 'last release'} |"]
    lines += ["|---|---|---|", *(f"| {name} | {value} | {old.get(name, '')} |" for name, value in new.items())]
    return "\n".join(lines) + "\n"


def run(args: argparse.Namespace) -> Dict[str, object]:
    workdir = Path(args.workdir or tempfile.mkdtemp(prefix="aw-bundle-cost-")).resolve()
    report = run_bundle(Path(args.artifact).resolve(), workdir, args)
    report["passed"] = not report["failures"]
    other = None
    if args.compare_to and Path(args.compare_to).exists():
        other = json.loads(Path(args.compare_to).read_text(encoding="utf-8"))
        if "server_mb" not in other:
            other = None  # it was not measured
    text = table(report, other)
    print(text, file=sys.stderr)
    if args.compare_to and os.environ.get("GITHUB_STEP_SUMMARY"):  # not for the last release itself
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
            summary.write(text + "\n")
    return report


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("artifact", help="release zip, .dmg or .AppImage, or an unpacked bundle directory")
    p.add_argument("--app", choices=sorted(e2e.ENTRYPOINTS), help="default: from the file name")
    p.add_argument("--compare-to", metavar="REPORT", help="JSON report of the last release, to show next to this one")
    p.add_argument("--days", type=int, default=150)
    p.add_argument("--events", type=int, default=2500, help="window events per day")
    p.add_argument("--idle", type=float, default=120, help="seconds to leave it alone at the end")
    p.add_argument("--limit-mb", type=float, help="most the app may take, see LIMITS_MB (default: by app)")
    p.add_argument("--max-minutes", type=float, default=10, help="give up after this long; it normally takes 3 to 5")
    p.add_argument("--port", type=int, default=e2e.STANDARD_PORT)
    p.add_argument("--settle", type=float, default=10, help="seconds for the watchers to start")
    p.add_argument("--startup-timeout", type=float, default=60)
    p.add_argument("--shutdown-timeout", type=float, default=30)
    p.add_argument("--workdir", help="where to unpack and keep logs (default: a temp dir)")
    p.add_argument("--report", help="write the JSON report here")
    return p.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    try:
        report = run(args)
        code = 0 if report["passed"] else 1
    except ServerFailed as e:
        report = {"artifact": args.artifact, "passed": False, "failures": [str(e)]}
        code = 1
    except Exception as e:  # Python's own exit code for a crash is 1, which means "too much memory" here
        if not isinstance(e, e2e.SetupError):
            traceback.print_exc()
        report = {"artifact": args.artifact, "passed": False, "setup_error": str(e) or type(e).__name__}
        code = 2
    text = json.dumps(report, indent=2)
    if args.report:
        Path(args.report).parent.mkdir(parents=True, exist_ok=True)
        Path(args.report).write_text(text + "\n", encoding="utf-8")
    print(text)
    print(f"{('PASS', 'FAIL', 'SETUP ERROR')[code]}: {args.artifact}", file=sys.stderr)
    for failure in [*report.get("failures", []), *filter(None, [report.get("setup_error")])]:  # type: ignore[misc]
        print(f"  - {failure}", file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
