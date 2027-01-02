#!/usr/bin/env python3
"""Update an installed ActivityWatch (Tauri) on Windows the way its own updater does.

Installs the given setup.exe, makes the installed program differ from the one in the
installer, and starts it. Then it does what tauri-plugin-updater does after a download:
start the installer with NSIS switches and end the app. Passes when the program has been
replaced and ActivityWatch answers again, with nobody clicking anything.

It writes to the real user profile, so run it only on a machine that is thrown away.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path

# WindowsUpdateInstallMode::Passive in tauri-plugin-updater 2.x, in this order.
UPDATER_ARGS = ["/P", "/UPDATE", "/R", "/ARGS"]


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def server_answers(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=3) as response:
            return response.status == 200
    except (urllib.error.URLError, OSError):
        return False


def wait_for(what: str, check: Callable[[], bool], timeout: float) -> None:
    started = time.monotonic()
    while time.monotonic() - started < timeout:
        if check():
            print(f"ok: {what} ({time.monotonic() - started:.0f}s)", flush=True)
            return
        time.sleep(1)
    raise SystemExit(f"FAILED: {what}, not within {timeout:.0f}s")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("installer", type=Path)
    parser.add_argument("--workdir", type=Path, required=True)
    parser.add_argument("--port", type=int, default=5600)
    args = parser.parse_args()
    if os.name != "nt":
        raise SystemExit("this check runs only on Windows")

    installer = args.installer.resolve()
    args.workdir.mkdir(parents=True, exist_ok=True)
    workdir = args.workdir.resolve()
    url = f"http://127.0.0.1:{args.port}/api/0/info"
    # Not the default directory, so the update has to find the previous one.
    app_dir = workdir / "app"
    exe = app_dir / "aw-tauri.exe"

    subprocess.run(
        [str(installer), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/CURRENTUSER",
         f"/DIR={app_dir}", f"/LOG={workdir / 'install.log'}"],
        check=True,
        timeout=300,
    )
    shipped = digest(exe)
    with exe.open("ab") as f:
        f.write(b"older version")  # bytes after the end of a PE file are ignored
    if server_answers(url):
        raise SystemExit(f"FAILED: something already answers on port {args.port}")

    app = subprocess.Popen([str(exe)], cwd=app_dir)
    try:
        wait_for("the installed app answers", lambda: server_answers(url), 120)
        updater = subprocess.Popen(
            [str(installer), *UPDATER_ARGS, f"/LOG={workdir / 'update.log'}"]
        )
        app.kill()
        app.wait(timeout=30)
        wait_for("the updater finished", lambda: updater.poll() is not None, 300)
        if digest(exe) != shipped:
            raise SystemExit("FAILED: the program was not replaced")
        print("ok: the program was replaced", flush=True)
        wait_for("ActivityWatch runs again", lambda: server_answers(url), 120)
    finally:
        # The installer runs itself a second time, with a log in the temp folder.
        logs = [workdir / "update.log", *Path(tempfile.gettempdir()).glob("Setup Log *.txt")]
        for log in logs:
            if log.exists():
                print(f"--- {log.name}")
                print(log.read_text(encoding="utf-8-sig", errors="replace")[-4000:])
        for image in (installer.name, "aw-tauri.exe"):
            subprocess.run(["taskkill", "/F", "/T", "/IM", image], check=False)


if __name__ == "__main__":
    main()
