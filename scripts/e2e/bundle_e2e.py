#!/usr/bin/env python3
"""Boot-smoke a packaged ActivityWatch release artifact (Tier 0).

Nothing else in CI launches what we ship: `make test-integration` runs the
server from the source tree. This takes one downloaded release artifact,
unpacks it the way a user would, launches the user entry point (aw-qt or
aw-tauri, never the server directly), and asserts for a while that:

- the server answers /api/0/info within --startup-limit at every start and never
  goes down (it is waited for until --startup-timeout, so the report has the time);
- it reports the expected identity (version, testing=false) on the edition's port;
- the entry point stays alive and the watchers create their buckets;
- no crash/restart lines appear in the logs;
- a SIGTERM to the entry point leaves no child process behind (POSIX; for an
  AppImage, the signal goes to the app the AppImage runtime started);
- with --restart-check, a second launch of the same install serves every
  watcher event the first run had committed (no data lost on shutdown);
- with --check-activity-day, the bundled dashboard counts 18 active minutes
  from 20 raw minutes, including two away, before and after restart. Run on
  a disposable Linux desktop with a fresh workdir and a Chromium browser;
- research builds neither import nor change an existing standard install
  (Linux and macOS);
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
import base64
import functools
import hashlib
import http.client
import http.server
import json
import os
import plistlib
import re
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections import defaultdict
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Callable, Dict, Iterable, Iterator, List, NamedTuple, Optional, Sequence, Set, Tuple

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


# aw-server-rust reports prereleases in semver form (`0.14.4-beta.3`), while
# tags and the Python server use the PEP 440 form (`0.14.4b3`).
_SEMVER_PRERELEASE = re.compile(r"^(\d+\.\d+\.\d+)-(alpha|beta|rc)\.(\d+)")
_PEP440_PRERELEASE = {"alpha": "a", "beta": "b", "rc": "rc"}


def normalize_version(version: str) -> str:
    """`v0.14.3 (rust)` and `0.14.3` both become `0.14.3`; `0.14.4-beta.3` becomes `0.14.4b3`."""
    version = version.strip().split()[0] if version.strip() else ""
    version = version[1:] if version.startswith("v") else version
    return _SEMVER_PRERELEASE.sub(
        lambda m: f"{m[1]}{_PEP440_PRERELEASE[m[2]]}{m[3]}", version
    )


def version_matches(reported: str, expected: str, edition: str = "standard") -> bool:
    """Compare a server's reported version with the release version.

    A research bundle may report its edition suffix: aw-tauri compiles the
    original tag (`v0.14.4-research`) into the embedded server, while the Qt
    bundle's servers report the plain version. The caller may pass either the
    full tag or the stripped one, so for research bundles both sides drop the
    suffix. A standard bundle must match exactly, so a research build shipped
    as standard still fails.
    """
    got, want = normalize_version(reported), normalize_version(expected)
    if edition == "research":
        got, want = _strip_research(got), _strip_research(want)
    return got == want


def _strip_research(version: str) -> str:
    return version[: -len("-research")] if version.endswith("-research") else version


def _extract_zip(archive: Path, dest: Path) -> None:
    # zipfile drops exec bits and symlinks (macOS .app frameworks need both),
    # so prefer the system unzip outside Windows.
    if os.name != "nt" and shutil.which("unzip"):
        subprocess.run(["unzip", "-q", str(archive), "-d", str(dest)], check=True)
        return
    with zipfile.ZipFile(archive) as zf:
        for info in zf.infolist():
            # chmod the path extract() actually wrote: it strips ".." and
            # absolute components that info.filename still carries.
            written = zf.extract(info, dest)
            mode = info.external_attr >> 16
            if mode and not info.is_dir():
                os.chmod(written, stat.S_IMODE(mode))


def _extract_tar(tf: tarfile.TarFile, dest: Path) -> None:
    """Extract without letting a member land outside `dest` (the stdlib "data" filter)."""
    if not hasattr(tarfile, "data_filter"):  # 3.12, and 3.8.17+/3.9.17+ backports
        raise SetupError("tar extraction needs Python with tarfile extraction filters (3.9.17+ or 3.12)")
    try:
        tf.extractall(dest, filter="data")
    except tarfile.FilterError as e:
        raise SetupError(f"unsafe member in archive: {e}") from e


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


def _install_inno(installer: Path, dest: Path) -> None:
    """Run an Inno Setup installer silently, per user, into `dest` (as the Windows download does).

    The installers declare `PrivilegesRequired=lowest`, so this needs no elevation. It
    still writes the uninstall entry and Start Menu shortcut under the runner's real
    profile; that is harmless on an ephemeral runner but not on a developer machine.
    """
    if os.name != "nt":
        raise SetupError(f"{installer.name}: Inno Setup installers can only run on Windows")
    log = dest.parent / f"{installer.stem}-install.log"
    app_dir = dest / "installed"

    def _log_tail() -> str:
        try:
            text = log.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            return ""  # no install log (it never started): report the failure alone
        lines = [line for line in text.splitlines() if line.strip()]
        return " | ".join(lines[-5:])

    try:
        proc = subprocess.run(
            [
                str(installer),
                "/VERYSILENT",
                "/SUPPRESSMSGBOXES",
                "/NORESTART",
                "/SP-",
                "/CURRENTUSER",
                "/NOICONS",
                f"/DIR={app_dir}",
                f"/LOG={log}",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=300,
        )
    except subprocess.TimeoutExpired as exc:
        tail = _log_tail()
        raise SetupError(
            f"{installer.name}: installer timed out after {exc.timeout:g}s; {tail or 'no install log'}"
        ) from exc
    if proc.returncode != 0 or not app_dir.is_dir():
        tail = _log_tail()
        raise SetupError(f"{installer.name}: installer exited {proc.returncode}; {tail or 'no install log'}")


APT_KILL_AFTER_S = 10  # an apt that ignores TERM for this long gets KILL


def _apt_install(package: Path, *options: str, limit: int, attempts: int = 1) -> None:
    """Run `apt-get install` on `package`; start over after a stall until `attempts` are used up."""
    sudo = [] if os.geteuid() == 0 else ["sudo", "-n"]
    # `timeout` runs under sudo: a timeout here could only kill sudo, and apt
    # would live on and keep the package lock.
    cmd = [*sudo, "timeout", f"--kill-after={APT_KILL_AFTER_S}", str(limit), "apt-get", "install", *options, "-y", str(package.resolve())]
    for attempt in range(1, attempts + 1):
        started = time.monotonic()
        # One stream, in order: on a stall, stdout has the line apt stopped at.
        proc = subprocess.run(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace"
        )
        if proc.returncode == 0:
            return
        step = " ".join(["apt-get install", *options])
        tail = " | ".join([line for line in proc.stdout.splitlines() if line.strip()][-6:]) or "no output"
        # 124: stopped with TERM. Killed (-9, or 137 through a shell or sudo): either
        # `timeout` did it, whose KILL also hits itself, or the OOM killer did, sooner.
        killed = proc.returncode in (137, -9)
        if proc.returncode != 124 and not (killed and time.monotonic() - started >= limit):
            raise SetupError(f"{package.name}: {step} exited {proc.returncode}; {tail}")
        stalled = f"{package.name}: {step} timed out after {limit}s (attempt {attempt} of {attempts}); {tail}"
        print(stalled, file=sys.stderr, flush=True)
    raise SetupError(stalled)


def _install_deb(package: Path, dest: Path) -> None:
    """`apt-get install` a .deb system-wide, then link its entry point under `dest`.

    aw-tauri finds its modules under /usr/lib/aw-tauri, so the package has to be
    installed where a user's would be. That changes the host, so it is refused
    unless AW_E2E_ALLOW_SYSTEM_INSTALL=1 (set on the release E2E's throwaway runners).
    """
    if sys.platform != "linux" or not shutil.which("apt-get"):
        raise SetupError(f"{package.name}: .deb packages can only be installed on Debian/Ubuntu")
    if os.environ.get("AW_E2E_ALLOW_SYSTEM_INSTALL") != "1":
        raise SetupError(f"{package.name}: installing a .deb changes the host; set AW_E2E_ALLOW_SYSTEM_INSTALL=1 on a throwaway machine")
    name = subprocess.run(
        ["dpkg-deb", "-f", str(package), "Package"], capture_output=True, text=True, check=True
    ).stdout.strip()
    # Mirrors stall now and then, so the download gets more than one try. The
    # install itself gets one: a package that hangs there would hang for users.
    _apt_install(package, "--download-only", limit=90, attempts=3)
    _apt_install(package, limit=300)
    # Keep a payload copy for static checks (notably the research web UI
    # preset). Launch still uses the installed entry point and system modules.
    subprocess.run(["dpkg-deb", "--extract", str(package), str(dest / "payload")], check=True)
    listing = subprocess.run(["dpkg", "-L", name], capture_output=True, text=True, check=True).stdout.splitlines()
    link_dir = dest / "installed"
    link_dir.mkdir(parents=True, exist_ok=True)
    entry_names = {n for names in ENTRYPOINTS.values() for n in names}
    found = [Path(f) for f in listing if Path(f).name in entry_names and Path(f).is_file()]
    if not found:
        raise SetupError(f"{package.name}: installed package {name} lists no {'/'.join(sorted(entry_names))} executable")
    for exe in found:
        (link_dir / exe.name).symlink_to(exe)


def unpack(artifact: Path, dest: Path) -> Path:
    """Unpack `artifact` under `dest` and return the root to search."""
    name = artifact.name
    if artifact.is_dir():
        return artifact
    dest.mkdir(parents=True, exist_ok=True)
    if any(dest.iterdir()):
        # Extraction only adds or overwrites, so a module dropped from this build would still launch.
        raise SetupError(f"{dest} is not empty; use a fresh --workdir")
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
    if name.endswith("-setup.exe"):
        _install_inno(artifact, dest)
        return dest
    if name.endswith(".deb"):
        _install_deb(artifact, dest)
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


def groups_members(pgids: Sequence[int]) -> List[int]:
    """Live PIDs in any of the process groups `pgids` (one ps call)."""
    out = subprocess.run(
        ["ps", "-A", "-o", "pid=,pgid=,stat="], capture_output=True, text=True, check=True
    ).stdout
    return sorted({p for g in pgids for p in parse_ps_groups(out, g)})


def parse_ps_pgids(ps_output: str) -> Dict[int, int]:
    """`{pid: pgid}` from `ps -o pid=,pgid=` output."""
    pgids: Dict[int, int] = {}
    for line in ps_output.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            pgids[int(parts[0])] = int(parts[1])
    return pgids


def process_groups(pids: Sequence[int]) -> Dict[int, int]:
    if not pids:
        return {}
    out = subprocess.run(
        ["ps", "-o", "pid=,pgid=", "-p", ",".join(map(str, pids))], capture_output=True, text=True
    ).stdout
    return parse_ps_pgids(out)


def pid_exists(pid: int) -> bool:
    """True while `pid` exists at all, zombies included.

    aw-qt's QLockFile treats a PID that kill(pid, 0) still finds as a running
    instance, so a restart has to wait until this is False.
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by someone else
    return True


def wait_gone(pids: Sequence[int], timeout: float) -> List[int]:
    """Wait up to `timeout` seconds for every PID to disappear; return those left."""
    deadline = time.monotonic() + timeout
    left = [p for p in pids if pid_exists(p)]
    while left and time.monotonic() < deadline:
        time.sleep(0.1)
        left = [p for p in left if pid_exists(p)]
    return left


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


# A research participant may already run ActivityWatch. The research build must
# not import that history (it would end up in the study export) or touch it.
SENTINEL_BUCKET = "aw-e2e-standard-sentinel"


def seed_standard_install(home: Path, platform: str = sys.platform) -> None:
    """Put a Python aw-server database with one event where a standard install has it.

    This is the file aw-server-rust's legacy import reads.
    """
    if platform == "darwin":
        data = home / "Library" / "Application Support"
    else:
        data = home / ".local" / "share"
    server = data / "activitywatch" / "aw-server"
    server.mkdir(parents=True, exist_ok=True)
    db_path = server / "peewee-sqlite.v2.db"
    if db_path.exists():
        # Do not overwrite evidence or reuse history that a previous research
        # launch may already have imported. A new run needs a fresh seed.
        raise SetupError(f"standard-install seed already exists at {db_path}; use a fresh --workdir")
    db = sqlite3.connect(str(db_path))
    try:
        with db:
            db.execute(
                "CREATE TABLE bucketmodel (key INTEGER PRIMARY KEY, id TEXT, created TEXT,"
                " name TEXT, type TEXT, client TEXT, hostname TEXT)"
            )
            db.execute(
                "CREATE TABLE eventmodel (id INTEGER PRIMARY KEY, bucket_id INTEGER,"
                " timestamp TEXT, duration REAL, datastr TEXT)"
            )
            db.execute(
                "INSERT INTO bucketmodel VALUES (1, ?, '2026-01-01T00:00:00+00:00', NULL,"
                " 'currentwindow', 'aw-e2e', 'aw-e2e-host')",
                (SENTINEL_BUCKET,),
            )
            db.execute(
                "INSERT INTO eventmodel VALUES (1, 1, '2026-01-01T00:00:00+00:00', 5.0, ?)",
                (json.dumps({"app": "aw-e2e", "title": "private history"}),),
            )
    finally:
        db.close()


def snapshot_standard_dirs(home: Path) -> Dict[str, str]:
    """Every dir and file under the standard install's dirs, with file hashes."""
    snapshot: Dict[str, str] = {}
    for top in dirs_named(home, "activitywatch"):
        for path in [top, *top.rglob("*")]:
            digest = "dir" if path.is_dir() else hashlib.sha256(path.read_bytes()).hexdigest()
            snapshot[path.relative_to(home).as_posix()] = digest
    return snapshot


def snapshot_changes(before: Dict[str, str], after: Dict[str, str]) -> List[str]:
    changes = []
    for path in sorted(set(before) | set(after)):
        if before.get(path) != after.get(path):
            verb = "created" if path not in before else "removed" if path not in after else "modified"
            changes.append(f"{verb} {path}")
    return changes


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


def output_tail(path: Path, lines: int = 40) -> List[str]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return text.splitlines()[-lines:]


BROWSER_NAMES = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome", "msedge")
BROWSER_PATHS = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
)


def find_browser() -> Optional[str]:
    """A Chromium-family browser: $AW_E2E_BROWSER, then PATH, then the usual install paths."""
    override = os.environ.get("AW_E2E_BROWSER")
    if override:
        return override if Path(override).exists() or shutil.which(override) else None
    for name in BROWSER_NAMES:
        found = shutil.which(name)
        if found:
            return found
    return next((p for p in BROWSER_PATHS if Path(p).exists()), None)


class _VisibleText(HTMLParser):
    """Text a user would see: no script, style or <noscript> fallback."""

    HIDDEN = {"script", "style", "noscript", "title"}

    def __init__(self) -> None:
        super().__init__()
        self.parts: List[str] = []
        self._hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.HIDDEN:
            self._hidden += 1

    def handle_endtag(self, tag):
        if tag in self.HIDDEN and self._hidden:
            self._hidden -= 1

    def handle_data(self, data):
        if not self._hidden and data.strip():
            self.parts.append(data.strip())


def visible_text(dom: str) -> str:
    parser = _VisibleText()
    parser.feed(dom)
    return " ".join(parser.parts)


def check_web_ui_dom(dom: str, bucket_ids: Sequence[str]) -> List[str]:
    """The rendered Buckets page must show the app shell and every bucket the watchers made.

    Visible text only: the server's static HTML already contains the <noscript>
    fallback and the bundle's script URLs, so a page whose JavaScript never ran
    would otherwise look fine.

    The bucket ids identify the page, not its heading: aw-webui#1198 renamed
    the "Buckets" heading and menu entry to "Data", and a check anchored on the
    word "Buckets" then failed every bundle (both servers, every OS) with a
    false "JavaScript did not run" while the page listed every bucket.
    """
    text = visible_text(dom)
    failures = []
    if "Timeline" not in text:
        failures.append("web UI did not render its app shell or navigation menu (the bundled JavaScript did not run)")
    missing = [b for b in bucket_ids if b not in text]
    if missing:
        failures.append(f"web UI Buckets page does not list: {', '.join(missing)}")
    return failures


DAY_HOST = "journey-e2e"
DAY_DATE = "2025-01-15"


def activity_fixture() -> Iterator[Tuple[str, Dict[str, str], List[dict]]]:
    """Twenty local minutes. Two AFK minutes fall inside the five-minute Browser session."""
    for watcher, kind, rows in [
        ("window", "currentwindow", [(0, 600, "Editor"), (10, 300, "Browser"), (15, 300, "Editor")]),
        ("afk", "afkstatus", [(0, 660, "not-afk"), (11, 120, "afk"), (13, 420, "not-afk")]),
    ]:
        client = f"aw-watcher-{watcher}"
        events = []
        for minute, duration, value in rows:
            # Browser day boundaries are local. Include the offset on the wire.
            start = datetime.fromisoformat(DAY_DATE).replace(hour=14, minute=minute).astimezone()
            data = {"app": value, "title": f"{value} task"} if watcher == "window" else {"status": value}
            events.append({"timestamp": start.isoformat(), "duration": duration, "data": data})
        yield f"{client}_{DAY_HOST}", {"client": client, "type": kind, "hostname": DAY_HOST}, events


def seed_activity_day(base: str) -> None:
    present = get_json(f"{base}/buckets/")
    if any(b.endswith(f"_{DAY_HOST}") or meta.get("hostname") == DAY_HOST for b, meta in present.items()):
        raise SetupError(f"refusing to overwrite an existing {DAY_HOST} device")
    for bucket, metadata, events in activity_fixture():
        for suffix, payload in [("", metadata), ("/events", events)]:
            req = urllib.request.Request(
                f"{base}/buckets/{bucket}{suffix}", json.dumps(payload).encode(), {"Content-Type": "application/json"}
            )
            with urllib.request.urlopen(req, timeout=10):
                pass


def check_activity_dom(dom: str) -> List[str]:
    # Distinct window titles keep a correct title chart from masking a broken app chart.
    text = " ".join(visible_text(dom).split())
    expected = [f"Host: {DAY_HOST}", "Time active: 18m 0s", "Editor 15m 0s", "Browser 3m 0s"]
    return [f"Activity day missing {label!r}" for label in expected if f" {label} " not in f" {text} "]


def check_activity_export(export: dict) -> List[str]:
    failures = []
    for bucket, _, events in activity_fixture():
        try:
            raw = export["buckets"][bucket]["events"]
            matches = sorted(map(event_key, raw)) == sorted(map(event_key, events))
        except (KeyError, TypeError, ValueError):
            matches = False
        if not matches:
            failures.append(f"raw export differs from the seeded events for {bucket}")
    return failures


def activity_day_check(base: str, workdir: Path) -> Dict[str, object]:
    """Read both surfaces without reseeding, including on the second launch."""
    report = web_ui_check(base.removesuffix("/api/0"), [], workdir, activity_day=True)
    # An export failure must not discard the completed browser check or prevent a restart.
    try:
        failures = check_activity_export(get_json(f"{base}/export", timeout=30))
    except (http.client.HTTPException, urllib.error.URLError, OSError, ValueError) as exc:
        failures = [f"could not read Activity export: {exc}"]
    report["export_failures"] = failures
    report["failures"].extend(failures)  # type: ignore[union-attr]
    return report


def render_web_ui(
    browser: str, server_url: str, bucket_ids: Sequence[str], profile: Path, budget_ms: int, timeout: float,
    *, activity_day: bool = False,
) -> Tuple[List[str], str, str]:
    """One headless render: (failures, the browser's stderr tail, the page's visible text)."""
    route = f"activity/{DAY_HOST}/day/{DAY_DATE}" if activity_day else "buckets"
    profile.mkdir(parents=True, exist_ok=True)
    cmd = [
        browser,
        "--headless=new",
        "--no-sandbox",
        "--disable-gpu",
        f"--user-data-dir={profile}",
        f"--virtual-time-budget={budget_ms}",
        "--dump-dom",
        f"{server_url}/#/{route}",
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        err = exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return [f"browser did not finish rendering the web UI in {timeout:.0f}s"], err.strip()[-1000:], ""
    except OSError as exc:
        raise SetupError(f"could not run the browser {browser}: {exc}") from exc
    err = (result.stderr or "").strip()[-1000:]
    if result.returncode != 0 or not result.stdout.strip():
        return [f"browser exited {result.returncode} without a page: {err[-300:]}"], err, ""
    failures = check_activity_dom(result.stdout) if activity_day else check_web_ui_dom(result.stdout, bucket_ids)
    return failures, err, visible_text(result.stdout)[:1000 if activity_day else 500]


def web_ui_check(
    server_url: str,
    bucket_ids: Sequence[str],
    workdir: Path,
    browser: Optional[str] = None,
    budget_ms: int = 15000,
    timeout: float = 90,
    attempts: int = 2,
    *, activity_day: bool = False,
) -> Dict[str, object]:
    """Open the bundled web UI in a real headless browser and read the page it renders.

    A failed render is retried once in a fresh profile, in case a cold browser
    on a fresh CI runner blanks or stalls on its first launch; each failed
    attempt's failures, stderr and visible page text stay in the report.
    """
    browser = browser or find_browser()
    if not browser:
        raise SetupError("checking the web UI needs a Chromium-family browser on PATH (or $AW_E2E_BROWSER)")
    report: Dict[str, object] = {"browser": browser}
    earlier: List[Dict[str, object]] = []
    failures: List[str] = []
    for attempt in range(1, max(1, attempts) + 1):
        profile = workdir / ("browser-profile" if attempt == 1 else f"browser-profile-{attempt}")
        failures, err, page_text = render_web_ui(
            browser, server_url, bucket_ids, profile, budget_ms, timeout, activity_day=activity_day
        )
        if not failures:
            break
        earlier.append({"attempt": attempt, "failures": failures, "stderr_tail": err, "page_text": page_text})
    if earlier and not failures:
        report["retried"] = earlier
    elif earlier:
        report["attempts"] = earlier
    report["failures"] = failures
    return report


# aw-tauri/awatcher still create some standard dirs. Tauri was scoped out of the
# Research Edition participant path (#1408), so on Tauri that one is a known gap,
# not a failure. Every other research check fails on Tauri as it does on Qt.
TAURI_RESEARCH_GAP = "known Tauri research gap (#1408 scoped Tauri out)"


def research_checks(
    base: str, root: Path, home: Path, buckets: Dict[str, List[str]]
) -> Dict[str, object]:
    """The research setup, not just a running server (ErikBjare/bob#1997)."""
    failures: List[str] = []
    details: Dict[str, object] = {}

    info = get_json(f"{base}/info")
    if info.get("profile") != "research":
        failures.append(f"server profile {info.get('profile')!r}, expected 'research'")

    # The sanitizer must strip the real hostname from exports, and the
    # per-bucket CSV export (which bypasses it) must be refused.
    hostname = socket.gethostname()
    try:
        with urllib.request.urlopen(f"{base}/export", timeout=30) as resp:
            export = resp.read()
    except urllib.error.HTTPError as e:
        if e.code != 409:
            raise
        # The sanitizer refuses a database with raw titles: no leak, but the
        # participant can't export either.
        export = e.read()
        failures.append(f"/api/0/export was refused (409): {export.decode(errors='replace')[:300]}")
    details["export_bytes"] = len(export)
    if hostname and hostname.encode() in export:
        failures.append(f"/api/0/export contains the real hostname {hostname!r}")
    bucket = next((ids[0] for ids in buckets.values() if ids), None)
    if bucket:
        status, content_type = http_status(f"{base}/buckets/{bucket}/export/csv")
        details["csv_export_status"] = status
        details["csv_export_content_type"] = content_type
        if serves_export(status, content_type):
            failures.append(
                f"per-bucket CSV export of {bucket} returned {status} ({content_type or 'no content type'}), expected refusal"
            )

    # Data, config and logs live under activitywatch-research. The standard
    # install's dirs are compared after shutdown, in run(). Windows ignores the
    # redirected env vars.
    if os.name != "nt":
        if SENTINEL_BUCKET in get_json(f"{base}/buckets/"):
            failures.append("research server imported the standard install's history")
        databases = [
            directory / "aw-server-rust" / "sqlite.db"
            for directory in dirs_named(home, "activitywatch-research")
        ]
        if not any(path.is_file() and path.stat().st_size > 0 for path in databases):
            failures.append("no aw-server-rust database was created under activitywatch-research")

    # An AppImage's files are inside compressed squashfs, so only check unpacked bundles.
    if any(root.glob("*.AppImage")):
        details["preset_checked"] = False
    else:
        details["preset_checked"] = True
        if not bundle_contains(root, RESEARCH_PRESET_ID):
            failures.append("bundled web UI has no research-study category preset")

    details["failures"] = failures
    return details


# --- Tier 1: simulated activity -------------------------------------------
#
# The Linux driver opens one xmessage window per title (no pty needed, unlike
# xterm, so it also works in sandboxes) and focuses them in turn with
# xdotool, logging when each focus took effect. aw-watcher-window reads
# _NET_ACTIVE_WINDOW, so the X display needs an EWMH window manager (openbox
# in CI). The assertions compare the window bucket's events against the
# driver's own log, never against sleeps.

ACTIVITY_TITLES = ("aw-e2e-alpha", "aw-e2e-beta", "aw-e2e-gamma")
# Focused first and not checked: a newly launched app's first window title
# reaches the watcher late (about 3 s on macOS, past the boundary slack), which
# is a startup property of the driver app, not lost tracking.
WARMUP_TITLE = "aw-e2e-warmup"
RAW_TITLE_LEAK = "research build recorded raw window titles"


def _iso_to_epoch(ts: str) -> float:
    ts = ts.replace("Z", "+00:00")
    # The server emits up to nanosecond precision; fromisoformat takes micro.
    ts = re.sub(r"(\.\d{6})\d+", r"\1", ts)
    return datetime.fromisoformat(ts).timestamp()


def drive_windows_x11(titles: Sequence[str], dwell: float, rounds: int = 2) -> List[Dict[str, object]]:
    """Focus each titled window for `dwell` seconds, `rounds` times over.

    Returns the driver log: one {"title", "at"} entry per focus, `at` in epoch
    seconds, taken after xdotool confirmed the activation (--sync).
    """
    if os.name == "nt" or sys.platform == "darwin" or not os.environ.get("DISPLAY"):
        raise SetupError("the window driver needs an X11 DISPLAY")
    for tool in ("xdotool", "xmessage", "xprop"):
        if not shutil.which(tool):
            raise SetupError(f"the window driver needs {tool} on PATH")
    procs = [
        subprocess.Popen(
            ["xmessage", "-title", t, "-timeout", str(int(dwell * len(titles) * rounds + 60)), t],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for t in titles
    ]
    log: List[Dict[str, object]] = []
    try:
        wids: Dict[str, str] = {}
        deadline = time.monotonic() + 20
        while len(wids) < len(titles) and time.monotonic() < deadline:
            for t in titles:
                if t in wids:
                    continue
                out = subprocess.run(
                    ["xdotool", "search", "--name", f"^{re.escape(t)}$"], capture_output=True, text=True
                ).stdout.split()
                if out:
                    wids[t] = out[0]
            time.sleep(0.5)
        if len(wids) < len(titles):
            raise SetupError(f"windows never mapped: {sorted(set(titles) - set(wids))}")
        # xmessage sets only the legacy WM_NAME. Desktop toolkits also set the
        # EWMH _NET_WM_NAME, which is the only title aw-awatcher (Tauri) reads.
        for t, wid in wids.items():
            subprocess.run(
                ["xprop", "-id", wid, "-f", "_NET_WM_NAME", "8u", "-set", "_NET_WM_NAME", t],
                check=True,
                timeout=10,
            )
        for _ in range(rounds):
            for t in titles:
                try:
                    subprocess.run(["xdotool", "windowactivate", "--sync", wids[t]], check=True, timeout=10)
                except subprocess.TimeoutExpired as e:
                    raise SetupError(f"window manager did not activate {t!r} within 10s") from e
                log.append({"title": t, "at": time.time()})
                time.sleep(dwell)
        log.append({"title": None, "at": time.time()})  # end marker
    finally:
        for proc in procs:
            proc.terminate()
        for proc in procs:
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
    return log


def drive_windows_macos(titles: Sequence[str], dwell: float, rounds: int = 2) -> List[Dict[str, object]]:
    """Use AppKit-owned windows: Apple Events would prompt for runner consent."""
    script = Path(__file__).with_name("macos_windows.swift")
    try:
        # AppKit activation needs an application bundle, not swift's interpreter.
        with tempfile.TemporaryDirectory(prefix="aw-e2e-driver-") as temp:
            contents = Path(temp) / "WindowDriver.app" / "Contents"
            executable = contents / "MacOS" / "WindowDriver"
            executable.parent.mkdir(parents=True)
            with (contents / "Info.plist").open("wb") as stream:
                plistlib.dump({"CFBundleExecutable": "WindowDriver", "CFBundleIdentifier": "net.activitywatch.e2e.windows",
                               "CFBundleName": "WindowDriver", "CFBundlePackageType": "APPL"}, stream)
            subprocess.run(["swiftc", str(script), "-o", str(executable)],
                           capture_output=True, text=True, check=True, timeout=60)
            stdout, stderr = Path(temp) / "driver.json", Path(temp) / "driver.err"
            subprocess.run(
                ["open", "-W", "-n", "--stdout", str(stdout), "--stderr", str(stderr),
                 str(contents.parent), "--args", str(dwell), str(rounds), *titles],
                capture_output=True, text=True, check=True,
                timeout=30 + (dwell + 10) * len(titles) * rounds,
            )
            result = subprocess.CompletedProcess([], 0, stdout=stdout.read_text() if stdout.exists() else "")
            if stderr.exists() and stderr.read_text().strip() and not result.stdout.strip():
                raise SetupError(f"macOS AppKit window driver failed: {stderr.read_text()}")
    except (OSError, subprocess.SubprocessError) as exc:
        detail = getattr(exc, "stderr", None) or str(exc)
        raise SetupError(f"macOS AppKit window driver failed: {detail}") from exc
    return _parse_driver_log(result.stdout, titles, rounds, "macOS")


def _parse_driver_log(stdout: str, titles: Sequence[str], rounds: int, label: str) -> List[Dict[str, object]]:
    """Validate a native driver's JSON focus log: full sequence, increasing times."""
    try:
        log = json.loads(stdout)
        expected = list(titles) * rounds + [None]
        if [row["title"] for row in log] != expected:
            raise ValueError("incomplete focus sequence")
        times = [float(row["at"]) for row in log]
        if any(end <= start for start, end in zip(times, times[1:])):
            raise ValueError("focus timestamps are not increasing")
    except (ValueError, KeyError, TypeError) as exc:
        raise SetupError(f"{label} window driver returned an invalid log: {exc}") from exc
    return log


def drive_windows_windows(titles: Sequence[str], dwell: float, rounds: int = 2) -> List[Dict[str, object]]:
    """WinForms windows focused from PowerShell; each focus is confirmed via GetForegroundWindow."""
    script = Path(__file__).with_name("windows_windows.ps1")
    shell = shutil.which("powershell") or shutil.which("pwsh")
    if not shell:
        raise SetupError("the Windows window driver needs powershell on PATH")
    try:
        result = subprocess.run(
            [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script), str(dwell), str(rounds), *titles],
            capture_output=True, text=True, timeout=60 + (dwell + 10) * len(titles) * rounds,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        partial = getattr(exc, "stderr", None) or b""
        if isinstance(partial, bytes):
            partial = partial.decode(errors="replace")
        raise SetupError(f"Windows window driver failed: {exc} {partial.strip()[-500:]}") from exc
    if result.returncode != 0:
        raise SetupError(f"Windows window driver exited {result.returncode}: {result.stderr.strip()[:500]}")
    return _parse_driver_log(result.stdout, titles, rounds, "Windows")


def check_window_events(
    events: Sequence[Dict[str, object]],
    driver_log: Sequence[Dict[str, object]],
    slack: float = 2.0,
    titles_recorded: bool = True,
) -> List[str]:
    """Compare window-bucket events with the driver log.

    Every focus interval's interior [at + slack, next at - slack] must be
    covered by the union of events carrying that title. Events must have
    non-negative durations, and no two events may overlap beyond `slack`.
    `slack` covers the watcher's 1s poll plus rounding at focus boundaries;
    it does not excuse gaps inside a stable focus interval.

    Research builds discard raw titles (they record "excluded" or a study
    category), so with `titles_recorded=False` any event covers an interval and
    no event may carry one of the driven titles: that would be a privacy leak.
    """
    failures: List[str] = []
    spans = []
    for e in events:
        try:
            start = _iso_to_epoch(str(e["timestamp"]))
            duration = float(e.get("duration", 0))  # type: ignore[arg-type]
        except (KeyError, TypeError, ValueError):
            failures.append(f"unparseable window event: {e!r}")
            continue
        if duration < 0:
            failures.append(f"negative duration {duration} at {e['timestamp']}")
        data = e.get("data") or {}
        title = data.get("title") if isinstance(data, dict) else None
        spans.append((start, start + max(duration, 0.0), title))
    spans.sort(key=lambda s: s[0])
    for (s1, e1, t1), (s2, _e2, t2) in zip(spans, spans[1:]):
        if e1 - s2 > slack:
            failures.append(f"events overlap by {e1 - s2:.1f}s: {t1!r} and {t2!r}")
    for step, nxt in zip(driver_log, driver_log[1:]):
        title, lo, hi = step["title"], float(step["at"]), float(nxt["at"])  # type: ignore[arg-type]
        if title is None:
            continue
        covered_until = lo + slack
        required_until = hi - slack
        if required_until <= covered_until:
            failures.append(f"{title!r} focus is too short to check with {slack:.1f}s boundary slack")
            continue
        for start, end, recorded_title in spans:
            if (titles_recorded and recorded_title != title) or end <= covered_until:
                continue
            if start > covered_until + 1e-6:
                break
            covered_until = end
            if covered_until >= required_until:
                break
        if covered_until < required_until:
            what = repr(title) if titles_recorded else "any"
            failures.append(f"incomplete {what} window coverage during the {title!r} focus at {lo:.0f}-{hi:.0f}")
    if not titles_recorded:
        driven = {step["title"] for step in driver_log if step["title"] is not None}
        leaked = sorted({str(t) for _s, _e, t in spans if t in driven})
        if leaked:
            failures.append(f"{RAW_TITLE_LEAK}: {', '.join(leaked)}")
    return failures


def window_activity(
    base: str, buckets: Dict[str, List[str]], dwell: float, edition: str = "standard", app: str = "qt",
    *, after_restart: bool = False,
) -> Dict[str, object]:
    """Tier 1: drive window focus changes and check the window bucket saw them."""
    window_ids = buckets.get("aw-watcher-window_") or []
    if not window_ids:
        return {"failures": ["no window bucket to check simulated activity against"]}
    driver = {"darwin": drive_windows_macos, "win32": drive_windows_windows}.get(sys.platform, drive_windows_x11)
    if after_restart:
        # A Tauri watcher can exit 0 immediately after creating its buckets
        # (ActivityWatch/aw-tauri#370). Old events still pass the persistence check.
        driver_log = driver((WARMUP_TITLE, f"aw-e2e-restart-{time.time_ns()}"), dwell, rounds=1)
    else:
        driver_log = driver((WARMUP_TITLE, *ACTIVITY_TITLES), dwell)
    if driver_log and driver_log[0].get("title") == WARMUP_TITLE:
        driver_log = [{**driver_log[0], "title": None, "warmup": True}, *driver_log[1:]]

    def check(events, log):
        return check_window_events(events, log, titles_recorded=edition != "research")

    events, failures = poll_checked_events(base, window_ids[0], driver_log, check)
    titles = sorted({str((e.get("data") or {}).get("title")) for e in events})
    return {
        "driver_log": driver_log,
        "event_count": len(events),
        "titles_seen": titles,
        # The events themselves, so a failed coverage check shows which span was
        # missing (the macOS legs flake on one interval in a few runs).
        "events": [
            {"timestamp": e.get("timestamp"), "duration": e.get("duration"),
             "title": (e.get("data") or {}).get("title"), "app": (e.get("data") or {}).get("app")}
            for e in events
        ],
        "failures": failures,
    }


def poll_checked_events(base: str, bucket_id: str, driver_log, check, wait: float = 30):
    """Read the bucket's events since the driver started until `check` passes.

    aw-client pre-merges queued heartbeats and commits a state only once it has
    lasted commit_interval (or changed), so the last phase lands seconds late.
    Returns (events, failures) from the last read.
    """
    since = datetime.fromtimestamp(float(driver_log[0]["at"]) - 5).astimezone().isoformat()
    query = urllib.parse.urlencode({"start": since, "limit": 1000})
    url = f"{base}/buckets/{urllib.parse.quote(bucket_id)}/events?{query}"
    deadline = time.monotonic() + wait
    while True:
        events = get_json(url, timeout=10)
        failures = check(events, driver_log)
        if not failures or time.monotonic() >= deadline:
            return events, failures
        time.sleep(2)


WEB_PAGE_TITLES = ("aw-e2e-web-alpha", "aw-e2e-web-beta", "aw-e2e-web-gamma")
WEB_BUCKET_PREFIX = "aw-watcher-web-"
WEB_WARMUP_TITLE = "aw-e2e-web-warmup"
# The harness creates this file in the page root to release the warm-up page.
WEB_START_FILE = "start"


def warmup_page(next_page: str, tick: float = 0.5) -> str:
    """A page that retitles itself every `tick` seconds until WEB_START_FILE exists, then opens `next_page`.

    The browser's first page usually loads before a freshly installed
    aw-watcher-web's service worker registers its tab listeners, so only the
    extension's one-shot initial heartbeat can record it. aw-watcher-web 0.6.0
    sometimes never sends that heartbeat: it reads `enabled`, then subscribes
    to storage changes, and can miss the install-time enable in between
    (reproduced in about 1 of 4 starts under CPU contention; CI lost the first
    page that way). Every retitle is a tab update the extension heartbeats, so
    this page is recorded as soon as the extension is listening, enabled and
    knows the server's hostname, whatever order its startup took.
    """
    return (
        f"<!doctype html><html><head><title>{WEB_WARMUP_TITLE}</title></head><body><h1>{WEB_WARMUP_TITLE}</h1>"
        "<script>let n = 0; setInterval(async () => {"
        f" document.title = '{WEB_WARMUP_TITLE} ' + (++n);"
        f" try {{ if ((await fetch('{WEB_START_FILE}', {{cache: 'no-store'}})).ok) location.href = '{next_page}' }}"
        " catch (e) {}"
        f" }}, {int(tick * 1000)})</script></body></html>\n"
    )


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass


def serve_pages(
    root: Path, titles: Sequence[str], dwell: float = 0,
    visits: Optional[Dict[str, float]] = None, warmup: bool = False,
) -> Tuple[http.server.ThreadingHTTPServer, Dict[str, str]]:
    """Serve one static page per title on an ephemeral localhost port; returns (server, {title: url}).

    With `dwell`, each page navigates to the next after `dwell` seconds, in the
    same tab: a URL change in the active tab is what the extension records.
    With `warmup`, the first entry of the result is a warmup_page that opens
    the first title once WEB_START_FILE exists in `root`.
    """
    root.mkdir(parents=True, exist_ok=True)
    (root / WEB_START_FILE).unlink(missing_ok=True)
    if warmup:
        (root / f"{WEB_WARMUP_TITLE}.html").write_text(warmup_page(f"{titles[0]}.html"))
    for i, title in enumerate(titles):
        nxt = titles[i + 1] if i + 1 < len(titles) else None
        script = (
            f"<script>setTimeout(() => {{ location.href = '{nxt}.html' }}, {int(dwell * 1000)})</script>"
            if dwell and nxt
            else ""
        )
        (root / f"{title}.html").write_text(
            f"<!doctype html><html><head><title>{title}</title></head><body><h1>{title}</h1>{script}</body></html>\n"
        )
    class Handler(_QuietHandler):
        def do_GET(self):
            super().do_GET()
            if visits is not None and self.path in {f"/{title}.html" for title in titles}:
                visits.setdefault(self.path, time.time())

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Handler, directory=str(root)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    served = ((WEB_WARMUP_TITLE,) if warmup else ()) + tuple(titles)
    return server, {t: f"http://127.0.0.1:{port}/{t}.html" for t in served}


# The Chrome Web Store ID of aw-watcher-web. aw-server-rust's CORS allows only
# this chrome-extension:// origin, and an unpacked load gets a path-derived ID
# unless its manifest carries the store key.
WEB_EXTENSION_ID = "nglaklhklhcoonedhgnpgddginnjdadi"


def extension_id(public_key: bytes) -> str:
    return "".join("abcdefghijklmnop"[int(c, 16)] for c in hashlib.sha256(public_key).hexdigest()[:32])


def _proto_fields(buf: bytes):
    """Yield (field_number, value) for the varint and length-delimited fields of a protobuf message."""
    i = 0

    def varint():
        nonlocal i
        shift = result = 0
        while True:
            b = buf[i]
            i += 1
            result |= (b & 0x7F) << shift
            if not b & 0x80:
                return result
            shift += 7

    while i < len(buf):
        tag = varint()
        field, wire = tag >> 3, tag & 7
        if wire == 0:
            yield field, varint()
        elif wire == 2:
            n = varint()
            yield field, buf[i : i + n]
            i += n
        else:
            raise ValueError(f"unsupported protobuf wire type {wire}")


def crx_public_key(crx: bytes, ext_id: str = WEB_EXTENSION_ID) -> bytes:
    """The developer public key in a CRX3 package: the signing key whose hash is the extension ID."""
    if crx[:4] != b"Cr24" or int.from_bytes(crx[4:8], "little") != 3:
        raise ValueError("not a CRX3 package")
    header = crx[12 : 12 + int.from_bytes(crx[8:12], "little")]
    for field, proof in _proto_fields(header):
        if field in (2, 3):  # sha256_with_rsa, sha256_with_ecdsa
            key = next((v for f, v in _proto_fields(proof) if f == 1), b"")
            if key and extension_id(key) == ext_id:
                return key
    raise ValueError(f"no signing key for {ext_id} in the CRX header")


def keyed_extension(extension: Path, dest: Path, key: Optional[bytes]) -> Path:
    """Copy the unpacked extension, adding the store key to its manifest so it loads under the store ID."""
    if key is None:
        return extension
    shutil.copytree(extension, dest, dirs_exist_ok=True)
    manifest = json.loads((dest / "manifest.json").read_text())
    manifest["key"] = base64.b64encode(key).decode()
    (dest / "manifest.json").write_text(json.dumps(manifest, indent=2))
    return dest


def extension_browser_args(browser: str, extension: Path, profile: Path) -> List[str]:
    return [
        browser,
        f"--user-data-dir={profile}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-default-apps",
        "--disable-gpu",
        "--no-sandbox",
        f"--disable-extensions-except={extension}",
        f"--load-extension={extension}",
        # Copies console messages, including the extension service worker's
        # ("Sending heartbeat ...", "Ignoring heartbeat ..."), into browser-output.log.
        "--enable-logging=stderr",
        "--v=0",
    ]


class Warmup(NamedTuple):
    url: str  # the warmup_page, opened at launch
    ready: Callable[[], bool]  # whether the extension has recorded it
    start: Path  # WEB_START_FILE in the page root; creating it releases the page


class WarmupTimeout(Exception):
    pass


def drive_web_extension(
    browser: str, extension: Path, workdir: Path, urls: Dict[str, str], dwell: float,
    visits: Dict[str, float], startup_timeout: float = 60, warmup: Optional[Warmup] = None,
) -> List[Dict[str, object]]:
    """Open the first page in one headful profile with the extension loaded; the pages chain themselves.

    The launch installs the extension (Chromium builds enable collection on
    install). With `warmup`, the browser opens the warm-up page instead and the
    measured pages start only once `warmup.ready()` says the extension recorded
    it (WarmupTimeout after `startup_timeout`), so no measured page races the
    extension's startup. Each page navigates to the next after `dwell` seconds
    in the same tab (see serve_pages). Wait for observed page requests, with a
    separate startup deadline, then leave the last page open for its dwell time.
    The browser is stopped before returning.
    """
    args = extension_browser_args(browser, extension, workdir / "extension-browser-profile")
    log_path = workdir / "browser-output.log"
    items = list(urls.items())
    with open(log_path, "ab") as log:
        proc = subprocess.Popen(args + [warmup.url if warmup else items[0][1]], stdout=log, stderr=subprocess.STDOUT)
        try:
            if warmup:
                deadline = time.monotonic() + startup_timeout
                while not warmup.ready():
                    if proc.poll() is not None:
                        raise SetupError(f"browser exited {proc.returncode} during the extension drive; see {log_path}")
                    if time.monotonic() >= deadline:
                        raise WarmupTimeout(
                            f"the extension recorded no event for the warm-up page within {startup_timeout:.0f}s "
                            "(did the browser load the extension? branded Chrome ignores --load-extension; "
                            f"its console is in {log_path})"
                        )
                    time.sleep(0.5)
                warmup.start.touch()
            deadline = time.monotonic() + startup_timeout
            started = False
            paths = [urllib.parse.urlparse(url).path for _, url in items]
            while True:
                if proc.poll() is not None:
                    raise SetupError(f"browser exited {proc.returncode} during the extension drive; see {log_path}")
                if not started and paths[0] in visits:
                    started = True
                    deadline = time.monotonic() + dwell * len(items) + 30
                if all(path in visits for path in paths):
                    break
                if time.monotonic() >= deadline:
                    phase = "page navigation" if started else "startup"
                    raise SetupError(f"browser {phase} timed out during the extension drive; see {log_path}")
                time.sleep(0.25)
            time.sleep(dwell + 2)
            if proc.poll() is not None:
                raise SetupError(f"browser exited {proc.returncode} during the extension drive; see {log_path}")
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
    return [{"title": t, "url": u, "at": visits[urllib.parse.urlparse(u).path]} for t, u in items]


def check_web_events(events: Sequence[Dict[str, object]], driver_log: Sequence[Dict[str, object]]) -> List[str]:
    """Every driven page must appear in the web bucket with its URL and title, and no duration may be negative."""
    failures: List[str] = []
    seen = set()
    for e in events:
        data = e.get("data") or {}
        if isinstance(data, dict):
            seen.add((data.get("url"), data.get("title")))
        try:
            if float(e.get("duration", 0)) < 0:  # type: ignore[arg-type]
                failures.append(f"negative duration {e.get('duration')} at {e.get('timestamp')}")
        except (TypeError, ValueError):
            failures.append(f"unparseable web event: {e!r}")
    for step in driver_log:
        if (step["url"], step["title"]) not in seen:
            failures.append(f"no web event for {step['title']!r} ({step['url']})")
    return failures


def web_bucket_with_url(base: str, hostname: Optional[str], url: str) -> Optional[str]:
    """The aw-watcher-web bucket for `hostname` that holds an event for `url`, if any.

    aw-watcher-web suffixes its bucket with the hostname it fetches from the
    server's /info. A heartbeat sent before that lookup finishes lands in a
    bucket without the suffix (reproduced with aw-watcher-web 0.6.0 right
    after install), so only the suffixed bucket counts: an event there means
    later heartbeats go there too.
    """
    for b in sorted(get_json(f"{base}/buckets/")):
        if not b.startswith(WEB_BUCKET_PREFIX) or (hostname and not b.endswith(f"_{hostname}")):
            continue
        events = get_json(f"{base}/buckets/{urllib.parse.quote(b)}/events?limit=100")
        if any(isinstance(e.get("data"), dict) and e["data"].get("url") == url for e in events):
            return b
    return None


def web_extension_activity(
    base: str, extension: Path, workdir: Path, dwell: float, wait: float = 60
) -> Dict[str, object]:
    """Tier 1 (Linux): load the browser extension against the bundled server and check its bucket.

    This covers what no other leg does: a browser extension's requests (a
    chrome-extension:// origin) being accepted by the bundled server.
    """
    browser = os.environ.get("AW_E2E_EXTENSION_BROWSER") or find_browser()
    if not browser:
        raise SetupError("--drive-web-extension needs $AW_E2E_EXTENSION_BROWSER or a Chromium-family browser on PATH")
    if not (extension / "manifest.json").is_file():
        raise SetupError(f"--drive-web-extension needs an unpacked extension directory with manifest.json: {extension}")
    key = None
    crx = os.environ.get("AW_E2E_EXTENSION_CRX")
    if crx:
        try:
            key = crx_public_key(Path(crx).read_bytes())
        except (ValueError, IndexError) as e:
            raise SetupError(f"invalid store CRX {crx}: {e}") from e
    extension = keyed_extension(extension, workdir / "web-extension", key)
    report: Dict[str, object] = {"browser": browser, "store_id_key": key is not None, "driver_log": []}
    hostname = get_json(f"{base}/info").get("hostname")
    visits: Dict[str, float] = {}
    root = workdir / "web-pages"
    server, urls = serve_pages(root, WEB_PAGE_TITLES, dwell, visits, warmup=True)
    warmup_url = urls.pop(WEB_WARMUP_TITLE)
    found: List[str] = []

    def ready() -> bool:
        bucket = web_bucket_with_url(base, hostname, warmup_url)
        found[:] = [bucket] if bucket else []
        return bucket is not None

    try:
        driver_log = drive_web_extension(
            browser, extension, workdir, urls, dwell, visits,
            startup_timeout=wait, warmup=Warmup(warmup_url, ready, root / WEB_START_FILE),
        )
    except WarmupTimeout as e:
        report["failures"] = [str(e)]
        return report
    finally:
        server.shutdown()
        server.server_close()
    report["driver_log"] = driver_log
    report["bucket"] = bucket = found[0]
    # A bucket without the hostname suffix is aw-watcher-web's first heartbeat
    # racing its hostname lookup after install; recorded, not failed (upstream).
    others = sorted(b for b in get_json(f"{base}/buckets/") if b.startswith(WEB_BUCKET_PREFIX) and b != bucket)
    if others:
        report["other_buckets"] = others
    events, failures = poll_checked_events(base, bucket, driver_log, check_web_events, wait=wait)
    report["event_count"] = len(events)
    report["events"] = [
        {"timestamp": e.get("timestamp"), "duration": e.get("duration"),
         "url": (e.get("data") or {}).get("url"), "title": (e.get("data") or {}).get("title")}
        for e in events
    ]
    report["failures"] = failures
    return report


# aw-tauri starts the Python watchers under the "default" profile, so their
# config root is activitywatch-default (measured on hosted macOS/Windows runners).
AFK_CONFIG_ROOTS = ("activitywatch", "activitywatch-research", "activitywatch-default")


def afk_config_paths_under(local_appdata: Path) -> List[Path]:
    """aw-watcher-afk's config files under a Windows %LOCALAPPDATA%."""
    return [local_appdata / root / root / "aw-watcher-afk" / "aw-watcher-afk.toml" for root in AFK_CONFIG_ROOTS]


FileBackup = List[Tuple[Path, Optional[bytes], List[Path]]]


def backup_files(paths: Sequence[Path]) -> FileBackup:
    """Record each file's content (None: absent) and the dirs a write would create."""
    backup: FileBackup = []
    for path in paths:
        missing = [d for d in path.parents if not d.exists()]
        backup.append((path, path.read_bytes() if path.is_file() else None, missing))
    return backup


def restore_files(backup: FileBackup) -> List[str]:
    """Undo writes recorded by backup_files(); return what could not be restored."""
    errors = []
    for path, content, missing in reversed(backup):
        try:
            if content is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(content)
            for directory in missing:  # deepest first
                if directory.exists() and not any(directory.iterdir()):
                    directory.rmdir()
        except OSError as e:
            errors.append(f"{path}: {e}")
    return errors


def write_afk_config(
    home: Path, timeout: float, poll_time: float = 1, local_appdata: Optional[Path] = None
) -> List[Path]:
    """Shorten the AFK timeout (default 180s) in the isolated home.

    Written before launch for aw-watcher-afk (Qt bundles, both editions' config
    roots) and for aw-awatcher (Linux Tauri bundles, which read only their own
    awatcher config). The user-visible defaults are not what this exercises, the
    detection logic is.
    """
    text = f"[aw-watcher-afk]\ntimeout = {timeout:g}\npoll_time = {poll_time:g}\n"
    written = []
    for root in AFK_CONFIG_ROOTS:
        path = home / ".config" / root / "aw-watcher-afk" / "aw-watcher-afk.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        written.append(path)
    # Windows: the Python watchers resolve their config dir from the redirected
    # %LOCALAPPDATA% (home/AppData/Local; measured on a hosted runner, where the
    # default file under the real dir was ignored). Other modules use the real
    # known folder, which is written only when the caller passes it as
    # `local_appdata`: run() does that and restores the files afterwards.
    local_dirs = [home / "AppData" / "Local"] if os.name == "nt" else []
    if local_appdata is not None:
        local_dirs.append(local_appdata)
    for base in local_dirs:
        for path in afk_config_paths_under(base):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            written.append(path)
    if sys.platform == "darwin":
        for root in AFK_CONFIG_ROOTS:
            path = home / "Library" / "Application Support" / root / "aw-watcher-afk" / "aw-watcher-afk.toml"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            written.append(path)
    awatcher = home / ".config" / "awatcher" / "config.toml"
    awatcher.parent.mkdir(parents=True, exist_ok=True)
    awatcher.write_text(
        f"[awatcher]\nidle-timeout-seconds = {timeout:g}\npoll-time-idle-seconds = {poll_time:g}\n",
        encoding="utf-8",
    )
    written.append(awatcher)
    return written


def _afk_schedule(burst: Callable[[float], None], timeout: float, active: float, margin: float) -> List[Dict[str, object]]:
    """Input for `active`s, idle past `timeout`, input again; return the phase log.

    The log has {"title": "not-afk"|"afk"|None, "at"} per phase, in the same
    shape check_events() reads.
    """
    log: List[Dict[str, object]] = []
    log.append({"title": "not-afk", "at": time.time()})
    burst(active)
    log.append({"title": "afk", "at": time.time()})
    time.sleep(timeout + margin)
    log.append({"title": "not-afk", "at": time.time()})
    burst(active)
    log.append({"title": None, "at": time.time()})
    return log


def _burst_x11(active: float) -> None:
    end = time.monotonic() + active
    x = 100
    while time.monotonic() < end:
        x = 300 if x == 100 else 100
        subprocess.run(["xdotool", "mousemove", str(x), str(x)], check=True, timeout=10)
        time.sleep(0.5)


def _burst_windows(active: float) -> None:
    """Relative pointer moves through mouse_event, which count as user input.

    SetCursorPos does not update GetLastInputInfo; injected input does.
    """
    import ctypes

    mouse_event = ctypes.windll.user32.mouse_event  # type: ignore[attr-defined]
    move = 0x0001  # MOUSEEVENTF_MOVE
    end = time.monotonic() + active
    dx = 40
    while time.monotonic() < end:
        dx = -dx
        mouse_event(move, dx, dx, 0, 0)
        time.sleep(0.5)


def drive_afk_macos(timeout: float, active: float = 10, margin: float = 15) -> List[Dict[str, object]]:
    """The same schedule with real mouse-moved events posted to the HID tap."""
    if sys.platform != "darwin":
        raise SetupError("the macOS AFK driver only runs on macOS")
    script = Path(__file__).with_name("macos_pointer.swift")
    with tempfile.TemporaryDirectory(prefix="aw-e2e-pointer-") as temp:
        binary = Path(temp) / "macos_pointer"
        try:
            subprocess.run(["swiftc", str(script), "-o", str(binary)], capture_output=True, text=True, check=True, timeout=120)
        except (OSError, subprocess.SubprocessError) as exc:
            raise SetupError(f"macOS pointer driver failed to build: {getattr(exc, 'stderr', None) or exc}") from exc

        def burst(seconds: float) -> None:
            subprocess.run([str(binary), str(seconds)], check=True, timeout=seconds + 30)

        return _afk_schedule(burst, timeout, active, margin)


def drive_afk_x11(timeout: float, active: float = 10, margin: float = 15) -> List[Dict[str, object]]:
    """Move the pointer for `active`s, idle past `timeout`, then move again."""
    if not os.environ.get("DISPLAY") or not shutil.which("xdotool"):
        raise SetupError("the AFK driver needs xdotool and an X11 DISPLAY")
    return _afk_schedule(_burst_x11, timeout, active, margin)


def drive_afk_windows(timeout: float, active: float = 10, margin: float = 15) -> List[Dict[str, object]]:
    """The same schedule with injected pointer moves on the interactive Windows session."""
    if os.name != "nt":
        raise SetupError("the Windows AFK driver only runs on Windows")
    return _afk_schedule(_burst_windows, timeout, active, margin)


def check_afk_events(
    events: Sequence[Dict[str, object]], driver_log: Sequence[Dict[str, object]], timeout: float, slack: float = 5.0
) -> List[str]:
    """Each driver phase must be covered by an afk-bucket event of that status.

    The watcher only declares afk once `timeout` has passed, and then backdates
    the afk event to the last input, so an idle phase is checked on its tail.
    """
    failures: List[str] = []
    spans = []
    for e in events:
        try:
            start = _iso_to_epoch(str(e["timestamp"]))
            duration = float(e.get("duration", 0))  # type: ignore[arg-type]
        except (KeyError, TypeError, ValueError):
            failures.append(f"unparseable afk event: {e!r}")
            continue
        data = e.get("data") or {}
        status = data.get("status") if isinstance(data, dict) else None
        spans.append((start, start + max(duration, 0.0), status))
    for step, nxt in zip(driver_log, driver_log[1:]):
        status, lo, hi = step["title"], float(step["at"]), float(nxt["at"])  # type: ignore[arg-type]
        if status is None:
            continue
        if status == "afk":
            lo = lo + timeout + slack
        if hi - lo < 1:
            failures.append(f"{status!r} phase too short to check ({hi - lo:.1f}s)")
            continue
        mid_lo, mid_hi = lo + 1, hi - 1
        # Touching the interior is not enough: a watcher that records an instant of
        # the right status and stops would pass. Require a second of overlap. Not the
        # whole interior, because the afk watcher polls every 5s, so an event can start
        # that long after the input that caused it.
        overlap = sum(max(0.0, min(e, mid_hi) - max(s, mid_lo)) for s, e, t in spans if t == status)
        if overlap < min(1.0, mid_hi - mid_lo):
            failures.append(f"no {status!r} afk event covering {lo:.0f}-{hi:.0f}")
            continue
        # Allow the watcher's polling delay after input resumes, just as we do
        # for matching events. Continuous contradictory statuses still fail.
        contradiction_lo = max(mid_lo, lo + slack) if status == "not-afk" else mid_lo
        opposite = "afk" if status == "not-afk" else "not-afk"
        if any(min(e, mid_hi) > max(s, contradiction_lo) for s, e, t in spans if t == opposite):
            failures.append(f"contradictory {opposite!r} afk event during {status!r} phase {lo:.0f}-{hi:.0f}")
    return failures


def afk_activity(base: str, buckets: Dict[str, List[str]], timeout: float) -> Dict[str, object]:
    """Tier 1: drive input then idle, and check the afk bucket followed it."""
    afk_ids = buckets.get("aw-watcher-afk_") or []
    if not afk_ids:
        return {"failures": ["no afk bucket to check simulated input against"]}
    driver = {"win32": drive_afk_windows, "darwin": drive_afk_macos}.get(sys.platform, drive_afk_x11)
    driver_log = driver(timeout)
    events, failures = poll_checked_events(
        base, afk_ids[0], driver_log, lambda ev, log: check_afk_events(ev, log, timeout)
    )
    return {
        "driver_log": driver_log,
        "events": [
            {"timestamp": e.get("timestamp"), "duration": e.get("duration"), "status": (e.get("data") or {}).get("status")}
            for e in events
        ],
        "failures": failures,
    }


# aw-server-rust checks its 15 s commit interval after handling a datastore
# request, not on a timer. A forced kill loses the open batch.
RESTART_SETTLE = 20


def settle_writes(base: str, seconds: float) -> None:
    time.sleep(seconds)
    # /info never touches the datastore. The first bucket read triggers the
    # interval check but its response precedes commit; a second read crosses
    # that commit boundary on the single worker before we stop the process.
    get_json(f"{base}/buckets/")
    get_json(f"{base}/buckets/")


def wait_for_server(proc: subprocess.Popen, base: str, timeout: float) -> Optional[Dict[str, object]]:
    """Poll /info until it answers; None if the entry point exits or time runs out."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return None
        try:
            return get_json(f"{base}/info")
        except (urllib.error.URLError, OSError, ValueError):
            time.sleep(1)
    return None


def slow_start(seconds: float, limit: float) -> List[str]:
    """A start that works, but keeps the user waiting."""
    if seconds <= limit:
        return []
    return [f"server needed {seconds:.1f}s to answer, more than {limit:.0f}s"]


PersistedEvent = Tuple[float, str, float]


def event_key(event: Dict[str, object]) -> PersistedEvent:
    return (
        round(_iso_to_epoch(str(event["timestamp"])), 3),
        json.dumps(event.get("data"), sort_keys=True),
        float(event.get("duration", 0)),  # type: ignore[arg-type]
    )


def persisted_events(base: str, bucket_ids: Sequence[str]) -> Dict[str, List[PersistedEvent]]:
    # No limit parameter: both servers then return every event.
    return {
        b: sorted(event_key(e) for e in get_json(f"{base}/buckets/{urllib.parse.quote(b)}/events", timeout=10))
        for b in bucket_ids
    }


def check_persisted(
    before: Dict[str, List[PersistedEvent]], after: Dict[str, List[PersistedEvent]]
) -> List[str]:
    if not any(before.values()):
        return ["restart check had no events to compare: the snapshot before shutdown was empty"]
    failures = []
    for bucket_id, keys in sorted(before.items()):
        if bucket_id not in after:
            failures.append(f"bucket {bucket_id} is gone after a restart")
            continue
        old = defaultdict(list)
        new = defaultdict(list)
        for start, data, duration in keys:
            old[start, data].append(duration)
        for start, data, duration in after[bucket_id]:
            new[start, data].append(duration)
        missing = sum(max(0, len(durations) - len(new[key])) for key, durations in old.items())
        if missing:
            failures.append(
                f"{missing} of {len(keys)} event(s) in {bucket_id} are gone after a restart"
            )
        # Heartbeats can grow, but recorded time must never shrink. Pair equal
        # identities largest-first so duplicate events cannot reuse one match.
        shrunk = sum(
            after_duration + 1e-6 < before_duration
            for key, durations in old.items()
            for before_duration, after_duration in zip(
                sorted(durations, reverse=True), sorted(new[key], reverse=True)
            )
        )
        if shrunk:
            failures.append(f"{shrunk} event(s) in {bucket_id} lost duration after a restart")
    return failures


# How long a restart waits for its watchers to connect again. The app spawns
# them a few seconds after its server answers.
RESTART_MODULE_WAIT = 30
# aw-client logs this once a watcher reaches the server; each watcher start
# opens a new timestamped log file.
WATCHER_READY_LINE = "Connection to aw-server established"


def watcher_logs(root: Path, names: Sequence[str]) -> Dict[str, Set[Path]]:
    """Log files under `root` in which each watcher reports reaching the server."""
    found: Dict[str, Set[Path]] = {name: set() for name in names}
    for name in names:
        for f in root.rglob(f"{name}*.log"):
            try:
                if f.is_file() and WATCHER_READY_LINE in f.read_text(encoding="utf-8", errors="replace"):
                    found[name].add(f)
            except OSError:
                continue
    return found


def wait_for_watchers(
    root: Path,
    before: Dict[str, Set[Path]],
    timeout: float,
    names: Optional[Iterable[str]] = None,
) -> List[str]:
    """Wait until every watcher that connected in the first run connects again.

    A restart that stops the app right after its server answers kills the
    watchers while the app is still spawning them; their stdio pipes break and
    the crash scan reads a Traceback the user would never see. Waiting for a
    new log file with the connection line also checks the modules really run
    again. Only watchers with a first-run log are waited for: the browser has
    none, and Windows' known-folder logs can sit outside the isolated home.
    `names` waits for exactly those watchers instead, with or without an earlier
    log: a distribution switch shares one HOME, so the logs in it don't say
    which watchers the destination runs.
    """
    pending = {name for name, logs in before.items() if (logs if names is None else name in names)}
    deadline = time.monotonic() + timeout
    while pending:
        now = watcher_logs(root, sorted(pending))
        pending = {name for name in pending if not (now[name] - before[name])}
        remaining = deadline - time.monotonic()
        if not pending or remaining <= 0:
            break
        time.sleep(min(1.0, remaining))
    return [f"{name} did not connect to the server within {timeout:.0f}s of a restart" for name in sorted(pending)]


def restart_check(
    entry: Path,
    app: str,
    env: Dict[str, str],
    log_path: Path,
    port: int,
    before: Dict[str, List[PersistedEvent]],
    args: argparse.Namespace,
    previous: Optional[Dict[str, object]] = None,
) -> Dict[str, object]:
    """Launch the same install again and require the events snapshotted before shutdown.

    `previous` is the first run's shutdown() result. The restart waits for
    every process it signalled or killed to be gone: aw-qt refuses to start
    while its single-instance lock names a live PID, and that would read as a
    restart failure rather than the shutdown problem it is.
    """
    result: Dict[str, object] = {
        "buckets": len(before),
        "events_before": sum(len(v) for v in before.values()),
        "failures": [],
    }
    failures: List[str] = result["failures"]  # type: ignore[assignment]
    old_pids = sorted(
        {
            int(p)
            for key in ("signalled", "killed", "still_running")
            for p in ((previous or {}).get(key) or {})  # type: ignore[union-attr]
        }
    )
    left = wait_gone(old_pids, args.shutdown_timeout)
    if left:
        names = process_names(left)
        failures.append(
            f"previous instance still running {args.shutdown_timeout:.0f}s after SIGTERM and SIGKILL ("
            + ", ".join(f"PID {p}: {names.get(p, '?')}" for p in left)
            + "); cannot restart"
        )
        return result
    deadline = time.monotonic() + args.shutdown_timeout
    while port_in_use(port) and time.monotonic() < deadline:
        time.sleep(0.5)
    if port_in_use(port):
        failures.append(f"port {port} still answers {args.shutdown_timeout:.0f}s after shutdown; cannot restart")
        return result
    base = f"http://127.0.0.1:{port}/api/0"
    home = Path(env.get("HOME") or log_path.parent)
    prefixes = getattr(args, "bucket_prefix", None) or DEFAULT_BUCKET_PREFIXES
    watchers = watcher_logs(home, sorted({p.rstrip("_") for p in prefixes}))
    start = time.monotonic()
    proc = launch(entry, app, env, log_path, gui=not args.no_gui)
    try:
        if wait_for_server(proc, base, args.startup_timeout) is None:
            failures.append(
                f"server did not answer within {args.startup_timeout:.0f}s of a restart"
                + (f" (entry point exited {proc.poll()})" if proc.poll() is not None else "")
            )
            return result
        result["server_up_after_s"] = round(time.monotonic() - start, 1)
        failures.extend(f"after a restart: {f}" for f in slow_start(result["server_up_after_s"], args.startup_limit))  # type: ignore[arg-type]
        present = set(get_json(f"{base}/buckets/"))
        if args.edition == "research" and os.name != "nt" and SENTINEL_BUCKET in present:
            failures.append("research server imported the standard install's history after a restart")
        failures.extend(check_persisted(before, persisted_events(base, [b for b in before if b in present])))
        failures.extend(wait_for_watchers(home, watchers, args.restart_module_wait))
        if getattr(args, "check_activity_day", False):
            day = activity_day_check(base, log_path.parent / "day-restart")
            result["activity_day"] = day
            failures.extend(day["failures"])  # type: ignore[arg-type]
            if args.drive_windows:
                # The pre-seed snapshot excludes the synthetic window bucket.
                real = matching_buckets(list(before), ["aw-watcher-window_"])
                fresh = window_activity(base, real, args.drive_windows, after_restart=True)
                result["activity"] = fresh
                failures.extend(fresh["failures"])  # type: ignore[arg-type]
    except SetupError as e:
        # Keep earlier persistence and export results if the display driver fails.
        result["setup_error"] = str(e)
    except (http.client.HTTPException, urllib.error.URLError, OSError, ValueError) as e:
        failures.append(f"could not read the restarted server: {e}")
    finally:
        result["shutdown"] = shutdown(proc, args.shutdown_timeout, appimage=entry.name.endswith(".AppImage"))
    return result


def autostart_entries(home: Path) -> List[Path]:
    """Return enabled ActivityWatch XDG autostart .desktop files under `home`."""
    autostart_dir = home / ".config" / "autostart"
    if not autostart_dir.is_dir():
        return []
    entries: List[Path] = []
    for desktop in sorted(autostart_dir.glob("*.desktop")):
        if not desktop.is_file():
            continue
        try:
            text = desktop.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if any(
            line.strip().lower() in ("hidden=true", "x-gnome-autostart-enabled=false")
            for line in text.splitlines()
        ):
            continue
        haystack = (desktop.name + "\n" + text).lower()
        if any(token in haystack for token in ("activitywatch", "aw-qt", "aw-tauri")):
            entries.append(desktop)
    return entries


def port_listener_pids(port: int) -> Optional[List[int]]:
    """Return sorted distinct PIDs listening on TCP `port`, or None if unsupported."""
    if sys.platform != "linux":
        return None
    ss = shutil.which("ss")
    if not ss:
        return None
    proc = subprocess.run(
        [ss, "-H", "-ltnp", f"sport = :{port}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    pids = sorted({int(m) for m in re.findall(r"pid=(\d+)", proc.stdout)})
    if pids or not proc.stdout.strip():
        return pids
    return None


def switch_leg_watchers(app: str, seen: Iterable[str], prefixes: Sequence[str]) -> Set[str]:
    """Watchers that must connect when `app` starts after a switch.

    `seen` are those it connected in an earlier run in this HOME. On Linux,
    aw-qt always starts aw-watcher-afk and aw-watcher-window, so they are
    expected even on its first run here. aw-tauri may start aw-awatcher
    instead, which writes no aw-watcher-* log, so only `seen` counts for it.
    On other platforms the logs can sit outside the isolated home.
    """
    expected = set(seen)
    if app == "qt" and sys.platform.startswith("linux"):
        expected |= {p.rstrip("_") for p in prefixes if p in DEFAULT_BUCKET_PREFIXES}
    return expected


def _run_switch_leg(
    entry: Path,
    app: str,
    env: Dict[str, str],
    log_path: Path,
    port: int,
    before: Dict[str, List[PersistedEvent]],
    require_persisted: bool,
    args: argparse.Namespace,
    previous: Optional[Dict[str, object]],
    label: str,
    expect_watchers: Iterable[str] = (),
) -> Dict[str, object]:
    """Launch `entry` in the same isolated HOME and verify switch invariants.

    `expect_watchers` names the watchers this leg has to connect (see
    `switch_leg_watchers`).
    """
    result: Dict[str, object] = {
        "label": label,
        "app": app,
        "buckets": len(before),
        "events_before": sum(len(v) for v in before.values()),
        "failures": [],
    }
    failures: List[str] = result["failures"]  # type: ignore[assignment]
    old_pids = sorted(
        {
            int(p)
            for key in ("signalled", "killed", "still_running")
            for p in ((previous or {}).get(key) or {})  # type: ignore[union-attr]
        }
    )
    left = wait_gone(old_pids, args.shutdown_timeout)
    if left:
        names = process_names(left)
        failures.append(
            f"[{label}] previous instance still running {args.shutdown_timeout:.0f}s after SIGTERM and SIGKILL ("
            + ", ".join(f"PID {p}: {names.get(p, '?')}" for p in left)
            + "); cannot switch"
        )
        return result
    deadline = time.monotonic() + args.shutdown_timeout
    while port_in_use(port) and time.monotonic() < deadline:
        time.sleep(0.5)
    if port_in_use(port):
        failures.append(f"[{label}] port {port} still answers {args.shutdown_timeout:.0f}s after shutdown; cannot switch")
        return result
    base = f"http://127.0.0.1:{port}/api/0"
    home = Path(env.get("HOME") or log_path.parent)
    prefixes = getattr(args, "bucket_prefix", None) or DEFAULT_BUCKET_PREFIXES
    watchers = watcher_logs(home, sorted({p.rstrip("_") for p in prefixes}))
    start = time.monotonic()
    proc = launch(entry, app, env, log_path, gui=not args.no_gui)
    try:
        info = wait_for_server(proc, base, args.startup_timeout)
        if info is None:
            failures.append(
                f"[{label}] server did not answer within {args.startup_timeout:.0f}s"
                + (f" (entry point exited {proc.poll()})" if proc.poll() is not None else "")
            )
            return result
        result["server_up_after_s"] = round(time.monotonic() - start, 1)
        failures.extend(f"[{label}] {f}" for f in slow_start(result["server_up_after_s"], args.startup_limit))  # type: ignore[arg-type]
        result["info"] = info
        if info.get("testing") is not False:
            failures.append(f"[{label}] server reports testing={info.get('testing')!r}, expected false")
        if args.expect_version and not version_matches(
            str(info.get("version", "")), args.expect_version, args.edition
        ):
            failures.append(f"[{label}] server version {info.get('version')!r} != expected {args.expect_version!r}")
        listener_pids = port_listener_pids(port)
        if listener_pids is not None:
            result["port_listener_pids"] = listener_pids
            if len(listener_pids) > 1:
                names = process_names(listener_pids)
                failures.append(
                    f"[{label}] multiple processes listening on port {port}: "
                    + ", ".join(f"PID {p}: {names.get(p, '?')}" for p in listener_pids)
                )
        entries = autostart_entries(home)
        result["autostart_entries"] = [p.name for p in entries]
        if len(entries) > 1:
            failures.append(
                f"[{label}] duplicate autostart entries for profile ({len(entries)}): "
                + ", ".join(p.name for p in entries)
            )
        present = set(get_json(f"{base}/buckets/"))
        if args.edition == "research" and os.name != "nt" and SENTINEL_BUCKET in present:
            failures.append(f"[{label}] research server imported the standard install's history")
        if require_persisted:
            for msg in check_persisted(before, persisted_events(base, [b for b in before if b in present])):
                failures.append(f"[{label}] {msg}")
        for msg in wait_for_watchers(home, watchers, args.restart_module_wait, names=set(expect_watchers)):
            failures.append(f"[{label}] {msg}")
    except (urllib.error.URLError, OSError, ValueError) as e:
        failures.append(f"[{label}] could not read the switched server: {e}")
    finally:
        result["shutdown"] = shutdown(proc, args.shutdown_timeout, appimage=entry.name.endswith(".AppImage"))
    return result


def distribution_switch_check(
    first_entry: Path,
    first_app: str,
    switch_entry: Path,
    switch_app: str,
    env: Dict[str, str],
    workdir: Path,
    port: int,
    before: Dict[str, List[PersistedEvent]],
    args: argparse.Namespace,
    previous: Optional[Dict[str, object]] = None,
    standard_before: Optional[Dict[str, str]] = None,
) -> Dict[str, object]:
    """Switch from `first_entry` to `switch_entry` in the same HOME, then switch back.

    With `standard_before` (a snapshot of the standard install's dirs taken
    before the switch), the changes each leg made to those dirs are reported
    under `standard_install_changes`, so a write is attributed to the
    distribution that launched it.
    """
    forward_log = workdir / "entrypoint-switch-forward-output.log"
    back_log = workdir / "entrypoint-switch-back-output.log"
    home = Path(env.get("HOME") or workdir)
    prefixes = getattr(args, "bucket_prefix", None) or DEFAULT_BUCKET_PREFIXES
    # Watchers the first distribution connected before the switch: the way back
    # must see them connect again.
    first_watchers = {
        name for name, logs in watcher_logs(home, sorted({p.rstrip("_") for p in prefixes})).items() if logs
    }
    forward = _run_switch_leg(
        switch_entry,
        switch_app,
        env,
        forward_log,
        port,
        before,
        # Qt -> Tauri must import Qt-era events; Tauri -> Qt does not require
        # importing aw-server-rust history into Python aw-server.
        require_persisted=(first_app, switch_app) != ("tauri", "qt"),
        args=args,
        previous=previous,
        label=f"{first_app}->{switch_app}",
        expect_watchers=switch_leg_watchers(switch_app, (), prefixes),
    )
    standard_changes: Dict[str, List[str]] = {}
    standard_mid: Optional[Dict[str, str]] = None
    if standard_before is not None:
        standard_mid = snapshot_standard_dirs(home)
        standard_changes["forward"] = snapshot_changes(standard_before, standard_mid)
    back = _run_switch_leg(
        first_entry,
        first_app,
        env,
        back_log,
        port,
        before,
        require_persisted=True,
        args=args,
        previous=forward.get("shutdown"),  # type: ignore[arg-type]
        label=f"{switch_app}->{first_app}",
        expect_watchers=switch_leg_watchers(first_app, first_watchers, prefixes),
    )
    if standard_mid is not None:
        standard_changes["back"] = snapshot_changes(standard_mid, snapshot_standard_dirs(home))
    failures: List[str] = [
        *(forward.get("failures") or []),  # type: ignore[misc]
        *(back.get("failures") or []),  # type: ignore[misc]
    ]
    return {
        "from_app": first_app,
        "to_app": switch_app,
        "forward": forward,
        "back": back,
        "failures": failures,
        **({"standard_install_changes": standard_changes} if standard_mid is not None else {}),
    }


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
    point that stopped its children but did not exit itself is a failure too: a
    regression there leaves aw-qt's single-instance lock held and blocks later
    starts.

    An AppImage's entry point is the AppImage runtime, which forks the app,
    waits for it and dies on SIGTERM without passing it on, so signalling it
    would orphan the app whatever the app does. For an AppImage the signal goes
    to the app the runtime started; the runtime then exits when the app does.

    aw-qt calls setpgrp() at startup. Launched directly it already leads the
    group start_new_session made, but under the AppImage runtime it moves into
    a group of its own, with its modules. So the groups of the signalled
    processes are watched and killed too, not only the entry point's.

    Whatever is still running at the deadline is SIGKILLed, and this returns
    only once those processes are gone (or lists them in `still_running`), so
    a restart cannot race an old instance that still holds aw-qt's lock.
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
    groups = sorted({pgid, *process_groups(targets).values()})
    result["process_groups"] = groups
    # The signalled app counts as the entry point: it not exiting is reported
    # like the entry point not exiting, not as a surviving child.
    app = {proc.pid, *targets}
    if proc.poll() is None:
        for pid in targets:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass  # exited between the lookup and the signal
    deadline = time.monotonic() + timeout
    children: List[int] = []
    while True:
        proc.poll()  # reap the entry point so it does not linger as a zombie
        children = [p for p in groups_members(groups) if p not in app]
        app_alive = proc.returncode is None or any(p != proc.pid and pid_exists(p) for p in targets)
        if not app_alive and not children:
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(0.5)
    result.update(
        entry_exit_code=proc.poll(),
        entry_exited=not app_alive,
        survivors_checked=True,
        surviving_children=children,
        surviving_commands=process_names(children),
    )
    leftover = sorted({*groups_members(groups), *(p for p in targets if p != proc.pid and pid_exists(p))})
    if leftover:
        result["killed"] = process_names(leftover) or {p: "?" for p in leftover}
    for group in groups:
        try:
            os.killpg(group, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass  # the whole group already exited: nothing left to kill
    for pid in leftover:
        try:
            os.kill(pid, signal.SIGKILL)  # a process that left the groups we know of
        except ProcessLookupError:
            # The process exited between the liveness check and this kill, so
            # there is nothing left to signal; that is the outcome we wanted.
            pass
    proc.wait(timeout=10)
    still = wait_gone([p for p in leftover if p != proc.pid], 10)
    result["still_running"] = process_names(still) or {p: "?" for p in still}
    return result


def shutdown_failures(label: str, result: Dict[str, object], timeout: float) -> List[str]:
    """Failures for one shutdown() result: leftovers, a hang, or a surviving process."""
    failures: List[str] = []
    if result.get("surviving_children"):
        failures.append(
            f"{len(result['surviving_children'])} child process(es) survived SIGTERM to the entry point{label}"
        )
    if result.get("survivors_checked") and not result.get("entry_exited"):
        failures.append(
            f"entry point stopped its children but did not exit within {timeout:.0f}s of SIGTERM{label}"
            + (f" (SIGKILLed {', '.join(map(str, result['killed'].values()))})" if result.get("killed") else "")
        )
    if result.get("still_running"):
        failures.append(
            f"{len(result['still_running'])} process(es) still running after SIGKILL{label}: "
            + ", ".join(f"PID {p}: {c}" for p, c in result["still_running"].items())
        )
    return failures


def run(args: argparse.Namespace) -> Dict[str, object]:
    # Files the run writes outside its isolated home, restored however it ends.
    backup: FileBackup = []
    try:
        return _run(args, backup)
    finally:
        errors = restore_files(backup)
        if errors:
            print(f"bundle_e2e: could not restore {', '.join(errors)}", file=sys.stderr)


def _run(args: argparse.Namespace, backup: FileBackup) -> Dict[str, object]:
    artifact = Path(args.artifact).resolve()
    if not artifact.exists():
        raise SetupError(f"artifact not found: {artifact}")
    switch_artifact: Optional[Path] = None
    if args.switch_to:
        switch_artifact = Path(args.switch_to).resolve()
        if not switch_artifact.exists():
            raise SetupError(f"--switch-to artifact not found: {switch_artifact}")
    app = args.app or detect_app(artifact.name)
    edition = args.edition or detect_edition(artifact.name)
    port = args.port or default_port(edition)
    if args.drive_web_extension and port != 5600:
        # aw-watcher-web talks to 127.0.0.1:5600 out of the box; another port needs its settings page.
        raise SetupError(f"--drive-web-extension needs the server on port 5600, not {port}")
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

    if args.check_activity_day:
        if sys.platform != "linux" or edition != "standard" or (workdir / "home").exists():
            raise SetupError("--check-activity-day needs a fresh workdir and a standard Linux bundle")

    root = unpack(artifact, workdir / "unpacked")
    entry = find_entrypoint(root, app)
    switch_entry: Optional[Path] = None
    switch_app: Optional[str] = None
    if switch_artifact is not None:
        switch_app = args.switch_app or detect_app(switch_artifact.name)
        switch_root = unpack(switch_artifact, workdir / "unpacked-switch")
        switch_entry = find_entrypoint(switch_root, switch_app)
    home = workdir / "home"
    env = isolated_env(home)
    # Windows' known folders ignore the redirected env, so there is no isolated
    # standard install to seed there. Snapshot after write_afk_config, which
    # also writes under the standard dirs.
    standard_before: Optional[Dict[str, str]] = None
    if args.drive_afk:
        # Windows modules that use the real known folder need the config there
        # too; back it up first so a local run leaves the user's file intact.
        real_local = Path(os.environ["LOCALAPPDATA"]) if os.name == "nt" and os.environ.get("LOCALAPPDATA") else None
        if real_local is not None:
            backup.extend(backup_files(afk_config_paths_under(real_local)))
        write_afk_config(home, args.drive_afk, local_appdata=real_local)
    if edition == "research" and os.name != "nt":
        seed_standard_install(home)
        standard_before = snapshot_standard_dirs(home)
    entry_log = workdir / "entrypoint-output.log"
    report["entrypoint"] = str(entry)

    base = f"http://127.0.0.1:{port}/api/0"
    start = time.monotonic()
    proc = launch(entry, app, env, entry_log, gui=not args.no_gui)
    snapshot: Optional[Dict[str, List[PersistedEvent]]] = None
    try:
        info = wait_for_server(proc, base, args.startup_timeout)
        if info is None:
            failures.append(
                f"server did not answer {base}/info within {args.startup_timeout:.0f}s"
                + (f" (entry point exited {proc.poll()})" if proc.poll() is not None else "")
            )
        else:
            report["server_up_after_s"] = round(time.monotonic() - start, 1)
            slow = slow_start(report["server_up_after_s"], args.startup_limit)  # type: ignore[arg-type]
            failures.extend(slow)
            report["info"] = info
            if info.get("testing") is not False:
                failures.append(f"server reports testing={info.get('testing')!r}, expected false")
            if args.expect_version and not version_matches(
                str(info.get("version", "")), args.expect_version, edition
            ):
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
            if args.drive_windows and not down_polls and proc.poll() is None:
                report["activity"] = window_activity(base, buckets, args.drive_windows, edition)
                failures.extend(report["activity"]["failures"])  # type: ignore[index]
            if args.check_web_ui and not down_polls and proc.poll() is None:
                ids = [b for found in buckets.values() for b in found]
                report["web_ui"] = web_ui_check(f"http://127.0.0.1:{port}", ids, workdir)
                failures.extend(report["web_ui"]["failures"])  # type: ignore[index]
            if args.drive_afk and not down_polls and proc.poll() is None:
                report["afk_activity"] = afk_activity(base, buckets, args.drive_afk)
                failures.extend(report["afk_activity"]["failures"])  # type: ignore[index]
            if args.drive_web_extension and not down_polls and proc.poll() is None:
                report["web_extension"] = web_extension_activity(
                    base, Path(args.drive_web_extension).resolve(), workdir, args.web_dwell
                )
                failures.extend(report["web_extension"]["failures"])  # type: ignore[index]
            if edition == "research" and not down_polls and proc.poll() is None:
                try:
                    research = research_checks(base, root, home, buckets)
                except (urllib.error.URLError, OSError, ValueError) as e:
                    research = {"failures": [f"research checks could not query the server: {e}"]}
                report["research"] = research
                failures.extend(research["failures"])  # type: ignore[arg-type]
            if (args.restart_check or args.switch_to) and not down_polls and proc.poll() is None:
                try:
                    # Refresh after all drivers: the browser creates its bucket
                    # after the initial AFK/window observation loop.
                    snapshot = persisted_events(base, sorted(get_json(f"{base}/buckets/")))
                    # Only real watcher events can satisfy the nonempty restart snapshot.
                    if args.check_activity_day and failures == slow:
                        try:
                            seed_activity_day(base)
                        except (urllib.error.URLError, OSError, ValueError) as exc:
                            failures.append(f"could not seed Activity day: {exc}")
                        else:
                            day = activity_day_check(base, workdir / "day-first")
                            report["activity_day"] = day
                            failures.extend(day["failures"])  # type: ignore[arg-type]
                    settle_writes(base, args.restart_settle)
                except (urllib.error.URLError, OSError, ValueError) as e:
                    failures.append(f"restart check failed before shutdown: {e}")
            if args.require_qt_tray:
                initialized = (
                    "Initialized aw-qt and trayicon successfully"
                    in entry_log.read_text(encoding="utf-8", errors="replace")
                )
                # Include startup events, before the Tier 1 focus driver starts.
                systray_events = 0
                for bucket_id in buckets.get("aw-watcher-window_", []):
                    try:
                        events = get_json(
                            f"{base}/buckets/{urllib.parse.quote(bucket_id)}/events?limit=-1"
                        )
                    except (OSError, ValueError) as exc:
                        failures.append(f"could not check Systray window events: {exc}")
                        continue
                    systray_events += sum(
                        (event.get("data") or {}).get("title") == "Systray"
                        for event in events
                    )
                report["qt_tray"] = {
                    "initialized": initialized,
                    "systray_window_events": systray_events,
                }
                if not initialized:
                    failures.append(
                        "aw-qt did not initialize its system tray successfully"
                    )
                if systray_events:
                    failures.append("window watcher recorded the Systray error dialog")
            if proc.poll() is not None and (
                args.drive_windows
                or args.check_web_ui
                or args.drive_afk
                or args.drive_web_extension
                or args.restart_check
                or args.switch_to
            ):
                failures.append(f"entry point exited with {proc.poll()} during Tier 1 checks")
            if down_polls:
                failures.append(f"server stopped answering on {down_polls} poll(s) after startup")
            missing = [p for p, ids in buckets.items() if not ids] if buckets else list(args.bucket_prefix)
            if missing:
                failures.append(f"no bucket with prefix {', '.join(missing)} after {args.duration:.0f}s")
    except (urllib.error.URLError, OSError, ValueError) as e:
        failures.append(f"could not complete running-server checks: {e}")
    finally:
        report["shutdown"] = shutdown(proc, args.shutdown_timeout, appimage=entry.name.endswith(".AppImage"))

    restart_log = workdir / "entrypoint-restart-output.log"
    switch_forward_log = workdir / "entrypoint-switch-forward-output.log"
    switch_back_log = workdir / "entrypoint-switch-back-output.log"
    if snapshot is not None and args.restart_check:
        # Pass the resolved edition (which may have come from the artifact name).
        restart_args = argparse.Namespace(**vars(args))
        restart_args.edition = edition
        restart_args.check_activity_day = "activity_day" in report
        restart = restart_check(
            entry, app, env, restart_log, port, snapshot, restart_args, previous=report.get("shutdown")  # type: ignore[arg-type]
        )
        report["restart"] = restart
        failures.extend(restart["failures"])  # type: ignore[arg-type]
        if "setup_error" in restart:
            report["setup_error"] = restart["setup_error"]

    if snapshot is not None and switch_entry is not None and switch_app is not None:
        switch_args = argparse.Namespace(**vars(args))
        switch_args.edition = edition
        # Writes up to here belong to the first distribution; the switch legs
        # attribute their own.
        standard_pre_switch = snapshot_standard_dirs(home) if standard_before is not None else None
        previous_shut = (
            (report.get("restart") or {}).get("shutdown")  # type: ignore[union-attr]
            if args.restart_check
            else report.get("shutdown")
        )
        switch_report = distribution_switch_check(
            entry,
            app,
            switch_entry,
            switch_app,
            env,
            workdir,
            port,
            snapshot,
            switch_args,
            previous=previous_shut,  # type: ignore[arg-type]
            standard_before=standard_pre_switch,
        )
        report["distribution_switch"] = switch_report
        failures.extend(switch_report["failures"])  # type: ignore[index]
        for leg_key in ("forward", "back"):
            leg_shut = (switch_report.get(leg_key) or {}).get("shutdown")  # type: ignore[union-attr]
            if isinstance(leg_shut, dict) and leg_shut.get("surviving_children"):
                failures.append(
                    f"{len(leg_shut['surviving_children'])} child process(es) survived SIGTERM after distribution switch ({leg_key})"
                )

    # Compared after shutdown (and the restart) so that writes on exit, and a
    # second start's legacy import, count too.
    if standard_before is not None:
        # Attributed per launcher: only Tauri's writes are the known gap, so a
        # Qt write stays a failure even when a Tauri switch leg ran in the same HOME.
        switch_changes = (report.get("distribution_switch") or {}).get("standard_install_changes")  # type: ignore[union-attr]
        if switch_changes is None:
            stages = [(app, snapshot_changes(standard_before, snapshot_standard_dirs(home)))]
        else:
            stages = [
                (app, snapshot_changes(standard_before, standard_pre_switch)),  # type: ignore[arg-type]
                (switch_app, switch_changes["forward"]),
                (app, switch_changes["back"]),
            ]
        report["standard_install_changes"] = [c for _, changes in stages for c in changes]
        for launcher, changes in stages:
            if not changes:
                continue
            message = f"research run changed the standard install: {', '.join(changes[:10])}"
            if launcher == "tauri":
                report.setdefault("warnings", []).append(f"{TAURI_RESEARCH_GAP}: {message}")  # type: ignore[union-attr]
            else:
                failures.append(message)

    shut = report["shutdown"]
    if isinstance(shut, dict):
        failures.extend(shutdown_failures("", shut, args.shutdown_timeout))
    switch_report = report.get("distribution_switch") or {}
    for label, result in (
        (" after the restart", (report.get("restart") or {}).get("shutdown")),  # type: ignore[union-attr]
        (" after distribution switch (forward)", (switch_report.get("forward") or {}).get("shutdown")),  # type: ignore[union-attr]
        (" after distribution switch (back)", (switch_report.get("back") or {}).get("shutdown")),  # type: ignore[union-attr]
    ):
        if isinstance(result, dict):
            failures.extend(shutdown_failures(label, result, args.shutdown_timeout))

    log_dirs = [entry_log, home, *[Path(p) for p in args.log_dir]]
    for extra_log in (switch_back_log, switch_forward_log, restart_log):
        if extra_log.exists():
            log_dirs.insert(1, extra_log)
    if os.name == "nt" and os.environ.get("LOCALAPPDATA"):
        # Windows resolves user dirs through the known-folder API, not the
        # redirected env vars, so the logs land in the runner's real profile.
        # Scan only this edition's dir: the job boots several bundles in turn,
        # and another edition's crash lines must not count against this one.
        profile = Path(os.environ["LOCALAPPDATA"]) / (
            "activitywatch-research" if edition == "research" else "activitywatch"
        )
        if profile.is_dir():
            log_dirs.append(profile)
    report["log_dirs_scanned"] = [str(p) for p in log_dirs]
    log_hits = scan_logs(log_dirs)
    report["log_hits"] = log_hits
    if log_hits:
        failures.append(f"crash/missing-module lines in {len(log_hits)} log file(s)")

    if failures:
        # The entry point's own output usually names the cause (a missing
        # shared library, a crash) when nothing else in the report does.
        report["entrypoint_output_tail"] = output_tail(entry_log)
        if restart_log.exists():
            report["restart_output_tail"] = output_tail(restart_log)
    report["passed"] = not failures and "setup_error" not in report
    return report


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("artifact", help="release zip, .tar.gz, .AppImage, .dmg (macOS only), -setup.exe (Windows only), .deb (Debian/Ubuntu, needs AW_E2E_ALLOW_SYSTEM_INSTALL=1), or an unpacked directory")
    p.add_argument("--app", choices=sorted(ENTRYPOINTS), help="default: from the file name")
    p.add_argument("--edition", choices=["standard", "research"], help="default: from the file name")
    p.add_argument("--port", type=int, help="default: 5600 standard, 5667 research")
    p.add_argument("--expect-version", help="assert /api/0/info version, e.g. v0.14.3")
    p.add_argument("--duration", type=float, default=120, help="seconds to observe after startup")
    p.add_argument("--startup-timeout", type=float, default=60, help="seconds to wait for the server")
    # The slowest healthy start in 25 release builds (December 2026) took 11.1s.
    # A 35s name lookup on macOS and a 25s wait for a desktop service passed
    # unnoticed for as long as only the timeout counted.
    p.add_argument("--startup-limit", type=float, default=20, help="fail when the server needs longer than this to answer")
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
    p.add_argument(
        "--require-qt-tray",
        action="store_true",
        help="require aw-qt's successful tray initialization log and no Systray error-dialog window events",
    )
    p.add_argument(
        "--drive-windows",
        type=float,
        metavar="DWELL",
        help="Tier 1: focus three titled windows twice for DWELL seconds and require matching events. "
        "Linux needs xdotool, xmessage and an EWMH window manager; macOS uses the Swift/AppKit driver; Windows uses the PowerShell/WinForms driver.",
    )
    p.add_argument(
        "--drive-afk",
        type=float,
        metavar="TIMEOUT",
        help="Tier 1 (Linux/X11, Windows and macOS): set aw-watcher-afk's timeout to TIMEOUT seconds, then move the pointer, "
        "idle past the timeout and move again, and require not-afk/afk/not-afk events (Linux needs xdotool)",
    )
    p.add_argument(
        "--check-web-ui",
        action="store_true",
        help="open the bundled web UI in a headless Chromium-family browser and require the Buckets page "
        "to list the watcher buckets (needs chrome/chromium/edge on PATH, or $AW_E2E_BROWSER)",
    )
    p.add_argument(
        "--drive-web-extension",
        metavar="EXTENSION_DIR",
        help="Tier 1 (standard edition, needs a display): load this unpacked aw-watcher-web build in a "
        "Chromium-family browser ($AW_E2E_EXTENSION_BROWSER; branded Chrome ignores --load-extension), "
        "open local pages and require each in the aw-watcher-web bucket",
    )
    p.add_argument(
        "--check-activity-day",
        action="store_true",
        help="seed 20 minutes in a fresh standard Linux profile and check the bundled Activity chart "
        "and raw export before and after restart (implies --restart-check, needs Chromium). "
        "With --drive-windows also require a new window event after restart.",
    )
    p.add_argument(
        "--restart-check",
        action="store_true",
        help="snapshot every watcher event, wait --restart-settle seconds, shut down, launch the same "
        "install again and require every snapshotted event back (data lost or a database broken on shutdown)",
    )
    p.add_argument(
        "--restart-settle",
        type=float,
        default=RESTART_SETTLE,
        help="seconds between the snapshot and shutdown; longer than aw-server-rust's 15 s commit interval",
    )
    p.add_argument(
        "--restart-module-wait",
        type=float,
        default=RESTART_MODULE_WAIT,
        help="seconds a restart waits for every watcher that connected in the first run to connect again",
    )
    p.add_argument(
        "--switch-to",
        metavar="ARTIFACT",
        help="Tier 1 (Linux): after the first run shuts down, launch this other-distribution artifact in the same "
        "isolated HOME, assert persisted events, single port listener and at most one autostart entry, then switch "
        "back to the first artifact and assert again",
    )
    p.add_argument(
        "--switch-app",
        choices=sorted(ENTRYPOINTS),
        help="override app type for --switch-to (default: from the file name)",
    )
    p.add_argument("--web-dwell", type=float, default=8, help="seconds per page for --drive-web-extension")
    p.add_argument("--log-dir", action="append", default=[], help="extra dir to scan for crash lines")
    p.add_argument("--workdir", help="where to unpack and keep logs (default: a temp dir)")
    p.add_argument("--report", help="write the JSON report here")
    args = p.parse_args(argv)
    if args.check_activity_day:
        args.restart_check = True
    if args.require_qt_tray and (
        args.no_gui or (args.app or detect_app(args.artifact)) != "qt"
    ):
        p.error("--require-qt-tray needs a Qt bundle without --no-gui")
    if args.bucket_prefix is None:
        args.bucket_prefix = list(DEFAULT_BUCKET_PREFIXES)
    # Tray validation must inspect window events even with custom bucket prefixes.
    if args.require_qt_tray and "aw-watcher-window_" not in args.bucket_prefix:
        args.bucket_prefix.append("aw-watcher-window_")
    return args


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    try:
        report = run(args)
        # A known assertion failure takes precedence over a later setup problem.
        code = 0 if report["passed"] else 1 if report.get("failures") else 2
    except (SetupError, subprocess.SubprocessError, OSError, zipfile.BadZipFile, tarfile.TarError) as e:
        report = {"artifact": args.artifact, "passed": False, "setup_error": str(e)}
        code = 2
    text = json.dumps(report, indent=2, sort_keys=True)
    if args.report:
        report_path = Path(args.report)
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(text + "\n", encoding="utf-8")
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
