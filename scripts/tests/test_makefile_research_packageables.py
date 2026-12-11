"""Research Edition bundles ship one server: aw-server-rust.

aw-server-rust is the only server with the export sanitizer, and research
aw-qt autostarts it (#1596). A bundled Python aw-server would still be listed in
aw-qt's tray Modules menu, so the package loop must leave it out of research
builds. Standard builds keep it.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
PROBE = 'packageables-probe: ; @echo "[$(PACKAGEABLES)]"'

pytestmark = [
    pytest.mark.skipif(shutil.which("make") is None, reason="needs GNU make"),
    # PACKAGEABLES only lists submodules whose Makefile has a `package` target.
    pytest.mark.skipif(
        not (ROOT / "aw-server" / "Makefile").exists()
        or not (ROOT / "aw-server-rust" / "Makefile").exists(),
        reason="needs the aw-server and aw-server-rust submodules checked out",
    ),
]


def _make(*args: str, research: bool) -> subprocess.CompletedProcess[str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k
        not in (
            "AW_RESEARCH_EDITION",
            "TAURI_BUILD",
            "SKIP_SERVER_RUST",
            "MAKEFLAGS",
            "MAKEOVERRIDES",
            "MFLAGS",
            "MAKELEVEL",
        )
    }
    if research:
        env["AW_RESEARCH_EDITION"] = "true"
    return subprocess.run(
        [
            "make",
            "-s",
            "--no-print-directory",
            *args,
            "--eval",
            PROBE,
            "packageables-probe",
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )


def _packageables(research: bool) -> list[str]:
    out = _make(research=research)
    assert out.returncode == 0, out.stderr
    return out.stdout.strip().splitlines()[-1].strip("[]").split()


def test_standard_build_packages_both_servers() -> None:
    modules = _packageables(research=False)
    assert "aw-server" in modules
    assert "aw-server-rust" in modules


def test_research_build_packages_only_aw_server_rust() -> None:
    modules = _packageables(research=True)
    assert "aw-server" not in modules
    assert "aw-server-rust" in modules


def test_probe_ignores_parent_make_overrides(monkeypatch) -> None:
    monkeypatch.setenv("MAKEFLAGS", " -- AW_RESEARCH_EDITION=true TAURI_BUILD=true")
    monkeypatch.setenv("MAKEOVERRIDES", "AW_RESEARCH_EDITION=true TAURI_BUILD=true")
    test_standard_build_packages_both_servers()
    test_research_build_packages_only_aw_server_rust()


def test_research_build_refuses_to_skip_the_rust_server() -> None:
    out = _make("SKIP_SERVER_RUST=true", research=True)
    assert out.returncode != 0
    assert "Research Edition needs aw-server-rust" in out.stderr
