#!/usr/bin/env python3
"""Boot a packaged Linux bundle under bad timing and require it to recover.

bundle_e2e.py checks a bundle on a machine that behaves. This starts the same
bundle while something is slow, late or stuck, clears the fault, and requires
new window and AFK events within --recover-within seconds. A bucket existing is
not enough: in ActivityWatch/aw-tauri#370 aw-awatcher created its buckets, exited
0 because no window had focus yet, and nothing was recorded for the session.

Each fault gets its own boot, in a fresh home:

- empty-desktop: no window has focus for a while after launch, as at login;
- slow-start: every module (and the server, where it is a separate process)
  starts late, each by its own delay;
- freeze: the server and each watcher are stopped (SIGSTOP) in turn for a
  while and then continued, as in a CPU stall or a suspend.

Delays, durations and order come from --seed, which is in the report; the same
seed gives the same plan (the OS still schedules processes as it likes).
Failures are not retried: an intermittent one is the bug this looks for.

Needs an X11 display with an EWMH window manager and no other windows, plus
xdotool, xmessage and xprop, like bundle_e2e.py --drive-windows. Standard
edition only (research builds do not record the titles this looks for).

Exit codes: 0 pass, 1 the bundle did not recover, 2 setup error.
"""

from __future__ import annotations

import argparse
import contextlib
import http.client
import json
import os
import random
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Sequence, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bundle_e2e as e2e  # noqa: E402

FAULTS = ("empty-desktop", "slow-start", "freeze")
SERVERS = ("aw-server", "aw-server-rust")
WATCHERS = ("aw-watcher-afk", "aw-watcher-window", "aw-awatcher")
# The watchers each app starts in an X11 session.
SESSION_WATCHERS = {"qt": ("aw-watcher-afk", "aw-watcher-window"), "tauri": ("aw-awatcher",)}
MAX_EMPTY = 40.0
MAX_DELAY = 20.0
MAX_FREEZE = 30.0
WINDOW_PREFIX, AFK_PREFIX = "aw-watcher-window_", "aw-watcher-afk_"

# Context for a failure, not a verdict: a watcher that dies and comes back in
# time has recovered.
NOTE_PATTERNS = (*e2e.FAILURE_PATTERNS, r"Module \S+ (exited|crashed)", r"exited successfully")

READ_ERRORS = (http.client.HTTPException, urllib.error.URLError, OSError, ValueError)


def make_plan(seed: int, fault: str, app: str) -> Dict[str, object]:
    """The timings for one fault. Each fault has its own stream, so running a
    subset of them does not change the others."""
    rng = random.Random(f"{seed}:{fault}")
    if fault == "empty-desktop":
        return {"empty_for": round(rng.uniform(5, MAX_EMPTY), 1)}
    if fault == "slow-start":
        # aw-tauri runs the server in its own process, so only Qt can delay it.
        names = WATCHERS if app == "tauri" else (*SERVERS, *WATCHERS)
        return {"delays": {name: round(rng.uniform(0, MAX_DELAY), 1) for name in names}}
    if fault == "freeze":
        targets = ["aw-tauri" if app == "tauri" else "server", *SESSION_WATCHERS[app]]
        rng.shuffle(targets)
        return {"freezes": [{"target": t, "seconds": round(rng.uniform(1, MAX_FREEZE), 1)} for t in targets]}
    raise ValueError(f"unknown fault {fault!r}")


# --- processes ---------------------------------------------------------------


def parse_stat(text: str) -> Tuple[int, str]:
    """(ppid, state) from /proc/PID/stat; the command may hold spaces and parens."""
    fields = text.rpartition(")")[2].split()
    return int(fields[1]), fields[0]


def descendants(root: int) -> Dict[int, str]:
    """{pid: executable name} for every live process below `root`, and `root`."""
    parents: Dict[int, int] = {}
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            try:
                ppid, state = parse_stat((entry / "stat").read_text(errors="replace"))
            except (OSError, ValueError, IndexError):
                continue  # exited while we were reading
            if state != "Z":
                parents[int(entry.name)] = ppid
    found = {root}
    grew = True
    while grew:
        new = {pid for pid, ppid in parents.items() if ppid in found} - found
        found |= new
        grew = bool(new)
    names = {}
    for pid in found:
        try:
            names[pid] = module_name(os.readlink(f"/proc/{pid}/exe"))
        except OSError:
            continue
    return names


def module_name(exe: str) -> str:
    """The module a (possibly wrapped, see delay_module) executable belongs to."""
    name = Path(exe).name
    return name[1 : -len(".real")] if name.startswith(".") and name.endswith(".real") else name


def pids_of(root: int, target: str) -> List[int]:
    wanted = SERVERS if target == "server" else (target,)
    return sorted(pid for pid, name in descendants(root).items() if name in wanted)


@contextlib.contextmanager
def frozen(pids: Sequence[int]) -> Iterator[None]:
    stopped = []
    try:
        for pid in pids:
            os.kill(pid, signal.SIGSTOP)
            stopped.append(pid)
        yield
    finally:
        for pid in stopped:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGCONT)


def delay_module(exe: Path, seconds: float) -> Path:
    """Replace `exe` with a script that sleeps, then becomes the real program.

    Returns a file that exists once the real program has started: the delay
    counts from when the app spawns the module, which is later than launch. The
    real one gets a dotfile name so that module discovery (aw-*) does not list
    it as a second module.
    """
    real = exe.with_name(f".{exe.name}.real")
    started = exe.with_name(f".{exe.name}.started")
    exe.rename(real)
    exe.write_text(
        f"#!/bin/sh\nsleep {seconds:g}\n: > {shlex.quote(str(started))}\n"
        f'exec {shlex.quote(str(real))} "$@"\n',
        encoding="utf-8",
    )
    exe.chmod(0o755)
    return started


def wait_for_files(paths: Sequence[Path], timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while not all(p.exists() for p in paths):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)
    return True


def module_executables(root: Path, names: Sequence[str]) -> Dict[str, Path]:
    found: Dict[str, Path] = {}
    for path in sorted(root.rglob("aw-*")):
        if path.name in names and path.is_file() and not path.is_symlink() and os.access(path, os.X_OK):
            found.setdefault(path.name, path)
    return found


# --- display -----------------------------------------------------------------


def _xprop(*args: str) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(["xprop", *args], capture_output=True, text=True, timeout=10)


def active_window() -> Optional[str]:
    """Title of the focused window, or None on an empty desktop."""
    match = re.search(r"window id # (0x[0-9a-f]+)", _xprop("-root", "_NET_ACTIVE_WINDOW").stdout)
    if not match or int(match.group(1), 16) == 0:
        return None
    if _xprop("-id", match.group(1), "WM_STATE").returncode != 0:
        return None  # closed since; see reset_desktop
    name = subprocess.run(
        ["xdotool", "getwindowname", str(int(match.group(1), 16))], capture_output=True, text=True, timeout=10
    ).stdout.strip()
    return name or "(untitled)"


def reset_desktop() -> None:
    """Make the display look like a fresh login, or fail if a window is open.

    openbox leaves _NET_ACTIVE_WINDOW naming the last window after it closes. A
    watcher starting then sees a dead window rather than none, which is a
    different case from the login this simulates.
    """
    deadline = time.monotonic() + 5
    while (title := active_window()) is not None:
        if time.monotonic() > deadline:
            raise e2e.SetupError(f"the desktop is not empty: {title!r} has focus")
        time.sleep(0.2)  # the previous fault's windows are still closing
    _xprop("-root", "-remove", "_NET_ACTIVE_WINDOW")


@contextlib.contextmanager
def focused_window(title: str) -> Iterator[None]:
    """Map a window called `title`, focus it, and close it on exit."""
    proc = subprocess.Popen(
        ["xmessage", "-title", title, title], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    try:
        deadline = time.monotonic() + 20
        wid = ""
        while not wid:
            if time.monotonic() > deadline:
                raise e2e.SetupError(f"window {title!r} never mapped")
            found = subprocess.run(
                ["xdotool", "search", "--name", f"^{re.escape(title)}$"], capture_output=True, text=True
            ).stdout.split()
            wid = found[0] if found else ""
            time.sleep(0.2)
        # aw-awatcher reads only the EWMH title, which xmessage does not set.
        subprocess.run(
            ["xprop", "-id", wid, "-f", "_NET_WM_NAME", "8u", "-set", "_NET_WM_NAME", title], check=True, timeout=10
        )
        subprocess.run(["xdotool", "windowactivate", "--sync", wid], check=True, timeout=10)
        yield
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def check_display() -> None:
    if sys.platform != "linux" or not os.environ.get("DISPLAY"):
        raise e2e.SetupError("fault injection needs Linux and an X11 DISPLAY")
    for tool in ("xdotool", "xmessage", "xprop"):
        if not shutil.which(tool):
            raise e2e.SetupError(f"fault injection needs {tool} on PATH")
    if "window id" not in _xprop("-root", "_NET_SUPPORTING_WM_CHECK").stdout:
        raise e2e.SetupError("no EWMH window manager on this display")


# --- recovery ----------------------------------------------------------------


def event_end(event: Dict[str, object]) -> float:
    return e2e._iso_to_epoch(str(event["timestamp"])) + float(event.get("duration") or 0)  # type: ignore[arg-type]


def recorded(events: Sequence[Dict[str, object]], since: float, title: Optional[str] = None) -> bool:
    """Whether any event reaches past `since` (and carries `title`, if given)."""
    return any(
        event_end(e) >= since and (title is None or (e.get("data") or {}).get("title") == title)  # type: ignore[union-attr]
        for e in events
    )


def recent_events(base: str, bucket: str, since: float) -> List[Dict[str, object]]:
    start = datetime.fromtimestamp(since - 60).astimezone().isoformat()
    query = urllib.parse.urlencode({"start": start, "limit": 1000})
    return e2e.get_json(f"{base}/buckets/{urllib.parse.quote(bucket)}/events?{query}")


def check_recovery(base: str, title: str, within: float) -> Dict[str, object]:
    """Use the desktop and wait for both watchers to record it."""
    cleared = time.time()
    took: Dict[str, Optional[float]] = {"window": None, "afk": None}
    with focused_window(title):
        focused = time.time()
        while None in took.values() and time.time() - cleared < within:
            e2e._burst_x11(1)  # someone is at the keyboard
            try:
                found = e2e.matching_buckets(list(e2e.get_json(f"{base}/buckets/")), (WINDOW_PREFIX, AFK_PREFIX))
                for kind, prefix, want in (("window", WINDOW_PREFIX, title), ("afk", AFK_PREFIX, None)):
                    if took[kind] is None and any(
                        recorded(recent_events(base, b, focused), focused, want) for b in found[prefix]
                    ):
                        # A poll that began in time can still end too late.
                        elapsed = time.time() - cleared
                        if elapsed <= within:
                            took[kind] = round(elapsed, 1)
            except READ_ERRORS:
                continue  # still recovering; the deadline decides
    return {
        "recovered_after_s": took,
        "failures": [f"no new {kind} events within {within:.0f}s" for kind, s in took.items() if s is None],
    }


def check_steady(base: str) -> List[str]:
    """After recovering, a whole focus interval must be recorded without gaps."""
    buckets = e2e.matching_buckets(list(e2e.get_json(f"{base}/buckets/")), (WINDOW_PREFIX,))
    result = e2e.window_activity(base, buckets, 8, after_restart=True)
    return [f"after recovering: {f}" for f in result["failures"]]  # type: ignore[union-attr]


# --- scenarios ---------------------------------------------------------------


def write_login_config(home: Path, app: str, port: int) -> None:
    """Make this a later login, not the first run.

    aw-tauri opens its dashboard on the first run, so that window has focus and
    the desktop is not empty. Afterwards it starts hidden in the tray.
    """
    if app == "tauri":
        if sys.platform == "win32":
            # The bundle uses the real known folder, not isolated_env's redirected one.
            root = Path(os.environ["LOCALAPPDATA"])
        elif sys.platform == "darwin":
            root = home / "Library" / "Application Support"
        else:
            root = home / ".config"
        config = root / "activitywatch" / "aw-tauri" / "config.toml"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(f"port = {port}\ndiscovery_paths = []\n", encoding="utf-8")


def unpack_writable(artifact: Path, dest: Path, app: str) -> Tuple[Path, Path]:
    """(root, entry point) of an unpacked copy whose modules can be replaced."""
    if artifact.name.endswith(".AppImage"):
        image = e2e.find_entrypoint(e2e.unpack(artifact, dest), app)
        subprocess.run(
            [str(image), "--appimage-extract"], cwd=dest, check=True, stdout=subprocess.DEVNULL, timeout=300
        )
        root = dest / "squashfs-root"
        return root, root / "AppRun"
    if artifact.is_dir():
        shutil.copytree(artifact, dest, symlinks=True)
        root = dest
    else:
        root = e2e.unpack(artifact, dest)
    apprun = root / "AppRun"
    return root, apprun if apprun.is_file() else e2e.find_entrypoint(root, app)


def run_fault(
    fault: str, plan: Dict[str, object], artifact: Path, app: str, port: int, workdir: Path, args: argparse.Namespace
) -> Dict[str, object]:
    check_display()
    reset_desktop()
    if e2e.port_in_use(port):
        raise e2e.SetupError(f"port {port} is already in use; a result would test the wrong server")
    result: Dict[str, object] = {"fault": fault, "plan": plan, "failures": []}
    failures: List[str] = result["failures"]  # type: ignore[assignment]
    delays: Dict[str, float] = plan.get("delays", {})  # type: ignore[assignment]
    # Only slow-start changes the bundle; the others run what users download.
    if delays or artifact.is_dir():
        root, entry = unpack_writable(artifact, workdir / "unpacked", app)
        modules = module_executables(root, list(delays))
        if delays and not modules:
            raise e2e.SetupError(f"no modules to delay under {root}")
        started = {name: delay_module(exe, delays[name]) for name, exe in modules.items()}
        result["delayed"] = sorted(modules)
    else:
        entry = e2e.find_entrypoint(e2e.unpack(artifact, workdir / "unpacked"), app)
    home = workdir / "home"
    env = e2e.isolated_env(home)
    if entry.name == "AppRun":
        # What the AppImage runtime sets. aw-tauri turns on its WebKit workaround
        # only with APPIMAGE set, and aborts on a machine without a GPU otherwise.
        env["APPIMAGE"] = env["ARGV0"] = str(entry)
    write_login_config(home, app, port)
    log = workdir / "entrypoint-output.log"
    base = f"http://127.0.0.1:{port}/api/0"

    with contextlib.ExitStack() as desktop:
        if fault != "empty-desktop":
            desktop.enter_context(focused_window("aw-fault-anchor"))
        start = time.monotonic()
        proc = e2e.launch(entry, app, env, log, gui=True)
        try:
            timeout = args.startup_timeout + max(delays.values(), default=0)
            if e2e.wait_for_server(proc, base, timeout) is None:
                failures.append(f"server did not answer within {timeout:.0f}s (entry point: {proc.poll()})")
                return result
            result["server_up_after_s"] = round(time.monotonic() - start, 1)
            title = f"aw-fault-{fault}-{time.time_ns()}"
            if fault == "empty-desktop":
                # A window the app opens itself ends the fault early. That is
                # real behaviour, so allow it, but say so.
                seen = set()
                while time.monotonic() - start < float(plan["empty_for"]):  # type: ignore[arg-type]
                    seen.add(active_window())
                    time.sleep(0.5)
                result["focused_during_fault"] = sorted(t for t in seen if t is not None)
            elif fault == "slow-start":
                # The fault clears when the last watcher really starts. One that
                # the app never starts then fails the recovery check below.
                watchers = [started[w] for w in SESSION_WATCHERS[app] if w in started]
                result["watchers_started"] = wait_for_files(watchers, timeout)
            else:
                # Freeze a bundle that works, or the fault proves nothing.
                healthy = check_recovery(base, f"{title}-before", args.recover_within)
                if healthy["failures"]:
                    failures.extend(f"before any freeze: {f}" for f in healthy["failures"])  # type: ignore[union-attr]
                    return result
            if fault != "freeze":
                check = check_recovery(base, title, args.recover_within)
                result["recovered_after_s"] = check["recovered_after_s"]
                failures.extend(check["failures"])  # type: ignore[arg-type]
            else:
                result["freezes"] = []
                for i, freeze in enumerate(plan["freezes"]):  # type: ignore[arg-type, var-annotated]
                    target, seconds = freeze["target"], freeze["seconds"]
                    pids = pids_of(proc.pid, target)
                    if not pids:
                        failures.append(f"{target} is not running, cannot freeze it")
                        continue
                    with frozen(pids):
                        time.sleep(seconds)
                    check = check_recovery(base, f"{title}-{i}", args.recover_within)
                    result["freezes"].append({**freeze, "recovered_after_s": check["recovered_after_s"]})  # type: ignore[attr-defined]
                    failures.extend(f"after freezing {target} for {seconds:g}s: {f}" for f in check["failures"])  # type: ignore[union-attr]
            if not failures:
                failures.extend(check_steady(base))
            if proc.poll() is not None:
                failures.append(f"entry point exited with {proc.returncode}")
        except (e2e.SetupError, subprocess.SubprocessError) as e:
            # The display let us down. Keep what earlier freezes already found.
            result["setup_error"] = str(e)
        except READ_ERRORS as e:
            failures.append(f"could not read the server: {e}")
        finally:
            result["running_at_end"] = sorted(set(descendants(proc.pid).values()))
            result["shutdown"] = e2e.shutdown(proc, args.shutdown_timeout, appimage=entry.name.endswith(".AppImage"))
            result["log_notes"] = e2e.scan_logs([log, home], NOTE_PATTERNS)
    return result


def run(args: argparse.Namespace) -> Dict[str, object]:
    artifact = Path(args.artifact).resolve()
    if not artifact.exists():
        raise e2e.SetupError(f"artifact not found: {artifact}")
    app = args.app or e2e.detect_app(artifact.name)
    if e2e.detect_edition(artifact.name) != "standard":
        raise e2e.SetupError("fault injection supports the standard edition only")
    workdir = Path(args.workdir or tempfile.mkdtemp(prefix="aw-bundle-faults-")).resolve()
    report: Dict[str, object] = {
        "artifact": artifact.name, "app": app, "seed": args.seed, "workdir": str(workdir), "results": []
    }
    for fault in args.fault:
        scenario = workdir / fault
        if scenario.exists():
            raise e2e.SetupError(f"{scenario} already exists; use a fresh workdir")
        scenario.mkdir(parents=True)
        plan = make_plan(args.seed, fault, app)
        print(f"seed {args.seed}, {fault}: {json.dumps(plan)}", file=sys.stderr, flush=True)
        try:
            result = run_fault(fault, plan, artifact, app, args.port, scenario, args)
        except (e2e.SetupError, subprocess.SubprocessError, OSError) as e:
            # Keep what the earlier faults found, and still try the later ones.
            result = {"fault": fault, "plan": plan, "failures": [], "setup_error": str(e)}
        report["results"].append(result)  # type: ignore[attr-defined]
    report["passed"] = not any(r["failures"] or "setup_error" in r for r in report["results"])  # type: ignore[attr-defined]
    return report


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("artifact", help="Linux release zip or .AppImage, or an unpacked bundle directory")
    p.add_argument("--app", choices=sorted(e2e.ENTRYPOINTS), help="default: from the file name")
    p.add_argument("--fault", action="append", choices=FAULTS, help="repeatable; default: all")
    p.add_argument("--seed", type=int, help="replay a plan (default: random, printed and reported)")
    p.add_argument("--port", type=int, default=e2e.STANDARD_PORT)
    p.add_argument("--recover-within", type=float, default=30, help="seconds from the fault clearing to new events")
    p.add_argument("--startup-timeout", type=float, default=60)
    p.add_argument("--shutdown-timeout", type=float, default=30)
    p.add_argument("--workdir", help="where to unpack and keep logs (default: a temp dir)")
    p.add_argument("--report", help="write the JSON report here")
    args = p.parse_args(argv)
    args.fault = list(dict.fromkeys(args.fault or FAULTS))
    if args.seed is None:
        args.seed = random.SystemRandom().randrange(2**32)
    return args


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    try:
        report = run(args)
        # A bundle that failed to recover outranks a fault that could not run.
        failed = any(r["failures"] for r in report["results"])  # type: ignore[attr-defined]
        code = 0 if report["passed"] else 1 if failed else 2
    except (e2e.SetupError, subprocess.SubprocessError, OSError) as e:
        report = {"artifact": args.artifact, "seed": args.seed, "passed": False, "setup_error": str(e)}
        code = 2
    text = json.dumps(report, indent=2, sort_keys=True)
    if args.report:
        Path(args.report).parent.mkdir(parents=True, exist_ok=True)
        Path(args.report).write_text(text + "\n", encoding="utf-8")
    print(text)
    print(f"{('PASS', 'FAIL', 'SETUP ERROR')[code]}: {args.artifact} (seed {args.seed})", file=sys.stderr)
    for result in report.get("results", []):  # type: ignore[attr-defined]
        for failure in result["failures"]:
            print(f"  - {result['fault']}: {failure}", file=sys.stderr)
        if "setup_error" in result:
            print(f"  - {result['fault']}: setup error: {result['setup_error']}", file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
