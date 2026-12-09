#!/usr/bin/env python3
"""Boot-smoke a packaged ActivityWatch release artifact (Tier 0).

Nothing else in CI launches what we ship: `make test-integration` runs the
server from the source tree. This takes one downloaded release artifact,
unpacks it the way a user would, launches the user entry point (aw-qt or
aw-tauri, never the server directly), and asserts for a while that:

- the server answers /api/0/info within --startup-timeout and never goes down;
- it reports the expected identity (version, testing=false) on the edition's port;
- the entry point stays alive and the watchers create their buckets;
- no crash/restart lines appear in the logs;
- a SIGTERM to the entry point leaves no child process behind (POSIX; for an
  AppImage, the signal goes to the app the AppImage runtime started);
- research builds run the research profile, sanitise exports, refuse the
  per-bucket CSV export, keep their files under activitywatch-research and
  ship the research-study category preset.

The v0.14.0b5-research Linux/Windows zips shipped without the Python
aw-server that aw-qt autostarts, so aw-qt crash-looped on a participant's
machine. That bundle fails the first check here.

Exit codes: 0 pass, 1 an assertion failed, 2 setup/infrastructure error
(unpack failed, port already taken, entry point not found).

Stdlib only, so it runs on any runner without installing the app's deps.
"""

from __future__ import annotations

import argparse
import json
import os
import plistlib
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

STANDARD_PORT = 5600
RESEARCH_PORT = 5667

ENTRYPOINTS = {
    "qt": ("aw-qt", "aw-qt.exe"),
    "tauri": ("aw-tauri", "aw-tauri.exe"),
}

DEFAULT_BUCKET_PREFIXES = ("aw-watcher-afk_", "aw-watcher-window_")

# Lines that mean something crashed or was missing. aw-qt logs the first two
# from its module manager/trayicon; the rest are Python and Rust crashes.
FAILURE_PATTERNS = (
    r"Module \S+ not found",
    r"Module \S+ quit unexpectedly",
    r"Traceback \(most recent call last\)",
    r"panicked at",
)

LOG_SUFFIXES = (".log", ".txt")


class SetupError(Exception):
    """The run could not start, so it says nothing about the artifact."""


def detect_app(name: str) -> str:
    return "tauri" if "activitywatch-tauri" in name else "qt"


def detect_edition(name: str) -> str:
    return "research" if "-research" in name else "standard"


def default_port(edition: str) -> int:
    return RESEARCH_PORT if edition == "research" else STANDARD_PORT


def normalize_version(version: str) -> str:
    """`v0.14.3 (rust)` and `0.14.3` both become `0.14.3`."""
    version = version.strip().split()[0] if version.strip() else ""
    return version[1:] if version.startswith("v") else version


def version_matches(reported: str, expected: str) -> bool:
    return normalize_version(reported) == normalize_version(expected)


def _extract_zip(archive: Path, dest: Path) -> None:
    # zipfile drops exec bits and symlinks (macOS .app frameworks need both),
    # so prefer the system unzip outside Windows.
    if os.name != "nt" and shutil.which("unzip"):
        subprocess.run(["unzip", "-q", str(archive), "-d", str(dest)], check=True)
        return
    with zipfile.ZipFile(archive) as zf:
        for info in zf.infolist():
            zf.extract(info, dest)
            mode = info.external_attr >> 16
            if mode and not info.is_dir():
                os.chmod(dest / info.filename, stat.S_IMODE(mode))


def _extract_tar(tf: tarfile.TarFile, dest: Path) -> None:
    """Extract without letting a member land outside `dest`."""
    if hasattr(tarfile, "data_filter"):  # 3.12, and 3.8.17+/3.9.17+ backports
        try:
            tf.extractall(dest, filter="data")
        except tarfile.FilterError as e:
            raise SetupError(f"unsafe member in archive: {e}") from e
        return
    root = dest.resolve()
    for member in tf.getmembers():
        target = (root / member.name).resolve()
        link_ok = True
        if member.issym() or member.islnk():
            base = root if member.islnk() else target.parent  # hard links are archive-relative
            link_ok = (base / member.linkname).resolve().is_relative_to(root)
        if not target.is_relative_to(root) or not link_ok or member.isdev():
            raise SetupError(f"unsafe path in archive: {member.name}")
    tf.extractall(dest)  # every member validated above


def _extract_dmg(image: Path, dest: Path) -> None:
    """Copy the .app bundles out of a disk image, as a user dragging to Applications would."""
    if sys.platform != "darwin":
        raise SetupError(f"{image.name}: disk images can only be opened on macOS")
    mount = Path(tempfile.mkdtemp(prefix="aw-bundle-e2e-dmg-"))
    subprocess.run(
        ["hdiutil", "attach", "-nobrowse", "-readonly", "-noautoopen", "-mountpoint", str(mount), str(image)],
        check=True,
        stdout=subprocess.DEVNULL,
    )
    try:
        apps = sorted(mount.glob("*.app"))
        if not apps:
            raise SetupError(f"no .app bundle in {image.name}")
        for bundle in apps:
            # ditto keeps symlinks, exec bits and extended attributes, which frameworks need.
            subprocess.run(["ditto", str(bundle), str(dest / bundle.name)], check=True)
    finally:
        subprocess.run(["hdiutil", "detach", str(mount), "-force"], check=False, stdout=subprocess.DEVNULL)


def unpack(artifact: Path, dest: Path) -> Path:
    """Unpack `artifact` under `dest` and return the root to search."""
    name = artifact.name
    if artifact.is_dir():
        return artifact
    dest.mkdir(parents=True, exist_ok=True)
    if name.endswith(".zip"):
        _extract_zip(artifact, dest)
        return dest
    if name.endswith((".tar.gz", ".tgz")):
        with tarfile.open(artifact) as tf:
            _extract_tar(tf, dest)
        return dest
    if name.endswith(".dmg"):
        _extract_dmg(artifact, dest)
        return dest
    if name.endswith(".AppImage"):
        target = dest / name
        shutil.copy2(artifact, target)
        target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP)
        return dest
    raise SetupError(f"unsupported artifact type: {name}")


def app_bundle_executable(bundle: Path) -> Optional[Path]:
    """The executable macOS launches for `bundle` (Info.plist CFBundleExecutable)."""
    try:
        with open(bundle / "Contents" / "Info.plist", "rb") as f:
            name = plistlib.load(f).get("CFBundleExecutable")
    except (OSError, plistlib.InvalidFileException, ValueError):
        return None
    exe = bundle / "Contents" / "MacOS" / str(name) if name else None
    return exe if exe is not None and exe.is_file() else None


def find_entrypoint(root: Path, app: str) -> Path:
    """Return the AppImage, the .app's bundle executable, or the shallowest
    executable named like the app's entry point."""
    appimages = sorted(root.glob("*.AppImage"))
    if appimages:
        return appimages[0]
    # A .app is launched through its bundle executable, which is how module
    # discovery (Contents/Resources) and the bundle identity are resolved.
    for bundle in sorted(root.glob("*.app")):
        exe = app_bundle_executable(bundle)
        if exe is not None:
            return exe
    names = ENTRYPOINTS[app]
    candidates = [
        p
        for p in root.rglob("*")
        if p.name in names and p.is_file() and (os.name == "nt" or os.access(p, os.X_OK))
    ]
    if not candidates:
        raise SetupError(f"no {'/'.join(names)} executable under {root}")
    return min(candidates, key=lambda p: (len(p.parts), str(p)))


def isolated_env(home: Path, base: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Point every per-user dir at `home` so the run cannot touch a real install.

    Windows' known-folder API ignores these variables, so on Windows this is
    best effort; hosted runners are fresh VMs anyway.
    """
    env = dict(os.environ if base is None else base)
    dirs = {
        "HOME": home,
        "USERPROFILE": home,
        "APPDATA": home / "AppData" / "Roaming",
        "LOCALAPPDATA": home / "AppData" / "Local",
        "XDG_CONFIG_HOME": home / ".config",
        "XDG_DATA_HOME": home / ".local" / "share",
        "XDG_CACHE_HOME": home / ".cache",
        "XDG_STATE_HOME": home / ".local" / "state",
    }
    for key, path in dirs.items():
        path.mkdir(parents=True, exist_ok=True)
        env[key] = str(path)
    # Never let a test run replace itself with a published release, and run
    # AppImages without FUSE (hosted runners and containers often lack it).
    env["AW_DISABLE_AUTO_UPDATE"] = "1"
    env["APPIMAGE_EXTRACT_AND_RUN"] = "1"
    return env


def scan_text(text: str, patterns: Sequence[str] = FAILURE_PATTERNS) -> List[str]:
    hits = []
    for line in text.splitlines():
        if any(re.search(p, line) for p in patterns):
            hits.append(line.strip()[:300])
    return hits


def scan_logs(paths: Sequence[Path], patterns: Sequence[str] = FAILURE_PATTERNS) -> Dict[str, List[str]]:
    found: Dict[str, List[str]] = {}
    for root in paths:
        files = [root] if root.is_file() else sorted(root.rglob("*"))
        for f in files:
            if not f.is_file() or not f.name.endswith(LOG_SUFFIXES):
                continue
            hits = scan_text(f.read_text(encoding="utf-8", errors="replace"), patterns)
            if hits:
                found[str(f)] = hits
    return found


def port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def get_json(url: str, timeout: float = 3.0):
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.load(resp)


def matching_buckets(bucket_ids: Sequence[str], prefixes: Sequence[str]) -> Dict[str, List[str]]:
    return {p: sorted(b for b in bucket_ids if b.startswith(p)) for p in prefixes}


def parse_ps_groups(ps_output: str, pgid: int) -> List[int]:
    """PIDs in process group `pgid` from `ps -A -o pid=,pgid=,stat=`, minus zombies.

    Also parses `pid=,ppid=,stat=` output, giving the live children of a PID.
    """
    pids = []
    for line in ps_output.splitlines():
        parts = line.split()
        if len(parts) < 3 or not parts[0].isdigit() or not parts[1].isdigit():
            continue
        if int(parts[1]) == pgid and not parts[2].startswith("Z"):
            pids.append(int(parts[0]))
    return sorted(pids)


def group_members(pgid: int) -> List[int]:
    out = subprocess.run(
        ["ps", "-A", "-o", "pid=,pgid=,stat="], capture_output=True, text=True, check=True
    ).stdout
    return parse_ps_groups(out, pgid)


def children_of(pid: int) -> List[int]:
    out = subprocess.run(
        ["ps", "-A", "-o", "pid=,ppid=,stat="], capture_output=True, text=True, check=True
    ).stdout
    return parse_ps_groups(out, pid)


def parse_ps_names(ps_output: str) -> Dict[int, str]:
    """`{pid: command}` from `ps -o pid=,args=` output."""
    names: Dict[int, str] = {}
    for line in ps_output.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and parts[0].isdigit():
            names[int(parts[0])] = parts[1]
    return names


def process_names(pids: Sequence[int]) -> Dict[int, str]:
    if not pids:
        return {}
    out = subprocess.run(
        ["ps", "-o", "pid=,args=", "-p", ",".join(map(str, pids))], capture_output=True, text=True
    ).stdout
    return parse_ps_names(out)


RESEARCH_PRESET_ID = b"research-study"


def dirs_named(root: Path, name: str) -> List[Path]:
    return sorted(p for p in root.rglob(name) if p.is_dir())


def _file_contains(path: Path, needle: bytes, chunk: int = 1 << 20) -> bool:
    tail = b""
    with open(path, "rb") as f:
        while True:
            block = f.read(chunk)
            if not block:
                return False
            if needle in tail + block:
                return True
            tail = block[-len(needle):]


def bundle_contains(root: Path, needle: bytes) -> bool:
    """Search the web UI's .js first, then any file (it can be embedded in a binary)."""
    files = [f for f in root.rglob("*") if f.is_file()]
    js = [f for f in files if f.suffix == ".js"]
    return any(_file_contains(f, needle) for f in js) or any(
        _file_contains(f, needle) for f in files if f.suffix != ".js"
    )


def http_status(url: str, timeout: float = 10.0) -> Tuple[int, str]:
    """Return (status, content type) for a GET of `url`."""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.status, resp.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("Content-Type", "") if e.headers else ""


def serves_export(status: int, content_type: str) -> bool:
    """A 2xx that is not the web UI's HTML fallback page is a served export."""
    return 200 <= status < 300 and not content_type.lower().startswith("text/html")


def files_under(dirs: Sequence[Path], limit: int = 20) -> List[str]:
    """Up to `limit` files under `dirs`, so a report names what was written where."""
    found: List[str] = []
    for d in dirs:
        for f in sorted(d.rglob("*")):
            if f.is_file():
                found.append(str(f))
                if len(found) >= limit:
                    return found
    return found


def output_tail(path: Path, lines: int = 40) -> List[str]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return text.splitlines()[-lines:]


# Tauri compiles aw-server-rust from the git revision in aw-tauri's Cargo.lock,
# so the export sanitizer patched into the aw-server-rust submodule never
# reaches it, and aw-tauri/awatcher keep using the standard dirs. Tauri was
# scoped out of the Research Edition participant path (#1408), so these checks
# are reported as known gaps on Tauri, not failures: otherwise every -research
# tag would be blocked on an artifact nobody is fixing. The boot, profile and
# research-dir checks still fail as usual.
TAURI_RESEARCH_GAP = "known Tauri research gap (no export sanitizer, #1408 scoped Tauri out)"


def research_checks(
    base: str, root: Path, home: Path, buckets: Dict[str, List[str]], app: str = "qt"
) -> Dict[str, object]:
    """The research setup, not just a running server (ErikBjare/bob#1997)."""
    failures: List[str] = []
    known_gaps: List[str] = []
    details: Dict[str, object] = {}
    # Privacy checks Tauri is known to fail; see TAURI_RESEARCH_GAP.
    privacy = known_gaps if app == "tauri" else failures

    info = get_json(f"{base}/info")
    if info.get("profile") != "research":
        failures.append(f"server profile {info.get('profile')!r}, expected 'research'")

    # The sanitizer must strip the real hostname from exports, and the
    # per-bucket CSV export (which bypasses it) must be refused.
    hostname = socket.gethostname()
    with urllib.request.urlopen(f"{base}/export", timeout=30) as resp:
        export = resp.read()
    details["export_bytes"] = len(export)
    if hostname and hostname.encode() in export:
        privacy.append(f"/api/0/export contains the real hostname {hostname!r}")
    bucket = next((ids[0] for ids in buckets.values() if ids), None)
    if bucket:
        status, content_type = http_status(f"{base}/buckets/{bucket}/export/csv")
        details["csv_export_status"] = status
        details["csv_export_content_type"] = content_type
        if serves_export(status, content_type):
            privacy.append(
                f"per-bucket CSV export of {bucket} returned {status} ({content_type or 'no content type'}), expected refusal"
            )

    # Data, config and logs live under activitywatch-research, never under the
    # standard install's directories. Windows ignores the redirected env vars.
    if os.name != "nt":
        standard_dirs = dirs_named(home, "activitywatch")
        standard = [str(p) for p in standard_dirs]
        details["standard_dirs_written"] = standard
        details["standard_dir_files"] = files_under(standard_dirs)
        if standard:
            privacy.append(f"research run wrote under the standard dirs: {', '.join(standard)}")
        if not dirs_named(home, "activitywatch-research"):
            failures.append("no activitywatch-research data/config/log dir was created")

    # An AppImage's files are inside compressed squashfs, so only check unpacked bundles.
    if any(root.glob("*.AppImage")):
        details["preset_checked"] = False
    else:
        details["preset_checked"] = True
        if not bundle_contains(root, RESEARCH_PRESET_ID):
            failures.append("bundled web UI has no research-study category preset")

    details["failures"] = failures
    details["known_gaps"] = known_gaps
    return details


def launch(entry: Path, app: str, env: Dict[str, str], log_path: Path, gui: bool) -> subprocess.Popen:
    args = [str(entry)]
    if app == "qt":
        args.append("--verbose")
        if not gui:
            args.append("--no-gui")
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    # The child keeps its own copy of the descriptor; ours can close at once.
    with open(log_path, "wb") as out:
        return subprocess.Popen(
            args, cwd=str(entry.parent), env=env, stdout=out, stderr=subprocess.STDOUT, **kwargs
        )


def shutdown(proc: subprocess.Popen, timeout: float, appimage: bool = False) -> Dict[str, object]:
    """SIGTERM the entry point and report what is still running afterwards.

    Children left running (orphaned server or watchers) are a failure. An entry
    point that stopped its children but did not exit itself is only reported.

    An AppImage's entry point is the AppImage runtime, which forks the app,
    waits for it and dies on SIGTERM without passing it on, so signalling it
    would orphan the app whatever the app does. For an AppImage the signal goes
    to the app the runtime started; the runtime then exits when the app does.
    """
    result: Dict[str, object] = {"entry_exit_code": proc.poll()}
    if os.name == "nt":
        # No SIGTERM equivalent for a GUI tree; force-kill and skip the check.
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
        proc.wait(timeout=timeout)
        result["survivors_checked"] = False
        return result
    pgid = proc.pid  # start_new_session made the entry point its group leader
    targets = [proc.pid]
    if appimage and proc.poll() is None:
        targets = children_of(proc.pid) or targets
    result["signalled"] = process_names(targets) or {p: "?" for p in targets}
    if proc.poll() is None:
        for pid in targets:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass  # exited between the lookup and the signal
    deadline = time.monotonic() + timeout
    children: List[int] = []
    while time.monotonic() < deadline:
        proc.poll()  # reap the entry point so it does not linger as a zombie
        children = [p for p in group_members(pgid) if p != proc.pid]
        if proc.returncode is not None and not children:
            break
        time.sleep(0.5)
    result.update(
        entry_exit_code=proc.poll(),
        entry_exited=proc.returncode is not None,
        survivors_checked=True,
        surviving_children=children,
        surviving_commands=process_names(children),
    )
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        pass  # the whole group already exited: nothing left to kill
    proc.wait(timeout=10)
    return result


def run(args: argparse.Namespace) -> Dict[str, object]:
    artifact = Path(args.artifact).resolve()
    if not artifact.exists():
        raise SetupError(f"artifact not found: {artifact}")
    app = args.app or detect_app(artifact.name)
    edition = args.edition or detect_edition(artifact.name)
    port = args.port or default_port(edition)
    workdir = Path(args.workdir or tempfile.mkdtemp(prefix="aw-bundle-e2e-")).resolve()
    workdir.mkdir(parents=True, exist_ok=True)

    report: Dict[str, object] = {
        "artifact": artifact.name,
        "app": app,
        "edition": edition,
        "port": port,
        "workdir": str(workdir),
        "failures": [],
    }
    failures: List[str] = report["failures"]  # type: ignore[assignment]

    if port_in_use(port):
        raise SetupError(f"port {port} is already in use; a result would test the wrong server")

    root = unpack(artifact, workdir / "unpacked")
    entry = find_entrypoint(root, app)
    home = workdir / "home"
    env = isolated_env(home)
    entry_log = workdir / "entrypoint-output.log"
    report["entrypoint"] = str(entry)

    base = f"http://127.0.0.1:{port}/api/0"
    start = time.monotonic()
    proc = launch(entry, app, env, entry_log, gui=not args.no_gui)
    try:
        info = None
        while time.monotonic() - start < args.startup_timeout:
            if proc.poll() is not None:
                break
            try:
                info = get_json(f"{base}/info")
                break
            except (urllib.error.URLError, OSError, ValueError):
                time.sleep(1)
        if info is None:
            failures.append(
                f"server did not answer {base}/info within {args.startup_timeout:.0f}s"
                + (f" (entry point exited {proc.poll()})" if proc.poll() is not None else "")
            )
        else:
            report["server_up_after_s"] = round(time.monotonic() - start, 1)
            report["info"] = info
            if info.get("testing") is not False:
                failures.append(f"server reports testing={info.get('testing')!r}, expected false")
            if args.expect_version and not version_matches(str(info.get("version", "")), args.expect_version):
                failures.append(f"server version {info.get('version')!r} != expected {args.expect_version!r}")

            observe_until = time.monotonic() + args.duration
            down_polls = 0
            buckets: Dict[str, List[str]] = {}
            while time.monotonic() < observe_until:
                time.sleep(args.interval)
                if proc.poll() is not None:
                    failures.append(f"entry point exited with {proc.returncode} during the run")
                    break
                try:
                    get_json(f"{base}/info")
                    buckets = matching_buckets(list(get_json(f"{base}/buckets/")), args.bucket_prefix)
                except (urllib.error.URLError, OSError, ValueError) as e:
                    down_polls += 1
                    report.setdefault("down_errors", []).append(str(e))  # type: ignore[union-attr]
            report["down_polls"] = down_polls
            report["buckets"] = buckets
            if edition == "research" and not down_polls and proc.poll() is None:
                try:
                    research = research_checks(base, root, home, buckets, app)
                except (urllib.error.URLError, OSError, ValueError) as e:
                    research = {"failures": [f"research checks could not query the server: {e}"]}
                report["research"] = research
                failures.extend(research["failures"])  # type: ignore[arg-type]
                gaps: List[str] = list(research.get("known_gaps") or [])  # type: ignore[call-overload]
                if gaps:
                    warnings: List[str] = report.setdefault("warnings", [])  # type: ignore[assignment]
                    warnings.extend(f"{TAURI_RESEARCH_GAP}: {gap}" for gap in gaps)
            if down_polls:
                failures.append(f"server stopped answering on {down_polls} poll(s) after startup")
            missing = [p for p, ids in buckets.items() if not ids] if buckets else list(args.bucket_prefix)
            if missing:
                failures.append(f"no bucket with prefix {', '.join(missing)} after {args.duration:.0f}s")
    finally:
        report["shutdown"] = shutdown(proc, args.shutdown_timeout, appimage=entry.name.endswith(".AppImage"))

    shut = report["shutdown"]
    if isinstance(shut, dict):
        if shut.get("surviving_children"):
            failures.append(
                f"{len(shut['surviving_children'])} child process(es) survived SIGTERM to the entry point"
            )
        if shut.get("survivors_checked") and not shut.get("entry_exited"):
            report.setdefault("warnings", []).append(  # type: ignore[union-attr]
                f"entry point stopped its children but did not exit within {args.shutdown_timeout:.0f}s of SIGTERM"
            )

    log_dirs = [entry_log, home, *[Path(p) for p in args.log_dir]]
    if os.name == "nt" and os.environ.get("LOCALAPPDATA"):
        # Windows resolves user dirs through the known-folder API, not the
        # redirected env vars, so the logs land in the runner's real profile.
        log_dirs += sorted(Path(os.environ["LOCALAPPDATA"]).glob("activitywatch*"))
    report["log_dirs_scanned"] = [str(p) for p in log_dirs]
    log_hits = scan_logs(log_dirs)
    report["log_hits"] = log_hits
    if log_hits:
        failures.append(f"crash/missing-module lines in {len(log_hits)} log file(s)")

    if failures:
        # The entry point's own output usually names the cause (a missing
        # shared library, a crash) when nothing else in the report does.
        report["entrypoint_output_tail"] = output_tail(entry_log)
    report["passed"] = not failures
    return report


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("artifact", help="release zip, .tar.gz, .AppImage, .dmg (macOS only), or an unpacked directory")
    p.add_argument("--app", choices=sorted(ENTRYPOINTS), help="default: from the file name")
    p.add_argument("--edition", choices=["standard", "research"], help="default: from the file name")
    p.add_argument("--port", type=int, help="default: 5600 standard, 5667 research")
    p.add_argument("--expect-version", help="assert /api/0/info version, e.g. v0.14.3")
    p.add_argument("--duration", type=float, default=120, help="seconds to observe after startup")
    p.add_argument("--startup-timeout", type=float, default=60)
    p.add_argument("--interval", type=float, default=10, help="seconds between polls")
    p.add_argument("--shutdown-timeout", type=float, default=30)
    p.add_argument(
        "--bucket-prefix",
        action="append",
        default=None,
        help="require a bucket with this prefix (repeatable; default: afk and window)",
    )
    p.add_argument(
        "--no-gui",
        action="store_true",
        help="run aw-qt --no-gui (it then ignores SIGTERM cleanup; the default tray mode is what users run)",
    )
    p.add_argument("--log-dir", action="append", default=[], help="extra dir to scan for crash lines")
    p.add_argument("--workdir", help="where to unpack and keep logs (default: a temp dir)")
    p.add_argument("--report", help="write the JSON report here")
    args = p.parse_args(argv)
    if args.bucket_prefix is None:
        args.bucket_prefix = list(DEFAULT_BUCKET_PREFIXES)
    return args


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    try:
        report = run(args)
        code = 0 if report["passed"] else 1
    except (SetupError, subprocess.CalledProcessError, OSError) as e:
        report = {"artifact": args.artifact, "passed": False, "setup_error": str(e)}
        code = 2
    text = json.dumps(report, indent=2, sort_keys=True)
    if args.report:
        Path(args.report).write_text(text + "\n", encoding="utf-8")
    print(text)
    verdict = {0: "PASS", 1: "FAIL", 2: "SETUP ERROR"}[code]
    print(f"{verdict}: {args.artifact}", file=sys.stderr)
    for f in report.get("failures", []) or []:
        print(f"  - {f}", file=sys.stderr)
    for w in report.get("warnings", []) or []:
        print(f"  warning: {w}", file=sys.stderr)
    tail = report.get("entrypoint_output_tail") or []
    if tail:
        print("  entry point output (last lines):", file=sys.stderr)
        for line in tail:
            print(f"    | {line}", file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
