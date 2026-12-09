"""scripts/notarize.sh must fail the build when notarization or stapling fails."""

import os
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "notarize.sh"


def _stub(path: Path, body: str) -> None:
    path.write_text("#!/bin/bash\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def _run(tmp_path, *, tools=True, submit_output="status: Accepted", stapler_rc=0, with_dmg=False):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # Stub `xcrun`: `xcrun notarytool` (availability probe) succeeds, `submit` prints the
    # scripted result, `stapler` returns the scripted exit code.
    _stub(
        bin_dir / "xcrun",
        f"""
if [ "{int(tools)}" = 0 ]; then exit 1; fi
case "$1" in
  notarytool)
    case "$2" in
      submit) echo "  id: 1234-abcd"; echo "{submit_output}" ;;
      log) echo "rejection log" ;;
    esac
    exit 0 ;;
  stapler) exit {stapler_rc} ;;
  altool) exit 1 ;;
esac
exit 0
""",
    )
    _stub(bin_dir / "ditto", "touch \"${@: -1}\"\n")  # create the zip
    work = tmp_path / "work"
    (work / "dist" / "ActivityWatch.app").mkdir(parents=True)
    if with_dmg:
        (work / "dist" / "ActivityWatch.dmg").write_text("dmg")
    env = dict(
        os.environ,
        PATH=f"{bin_dir}:{os.environ['PATH']}",
        APPLE_EMAIL="a@example.com",
        APPLE_PASSWORD="pw",
        APPLE_TEAMID="TEAM",
    )
    return subprocess.run(
        ["bash", str(SCRIPT)], cwd=work, env=env, capture_output=True, text=True
    )


def test_accepted_notarization_succeeds(tmp_path):
    assert _run(tmp_path, with_dmg=True).returncode == 0


def test_rejected_notarization_fails_build(tmp_path):
    res = _run(tmp_path, submit_output="status: Invalid")
    assert res.returncode != 0, res.stdout


def test_rejected_dmg_notarization_fails_build(tmp_path):
    res = _run(tmp_path, submit_output="status: Invalid", with_dmg=True)
    assert res.returncode != 0, res.stdout


def test_stapler_failure_fails_build(tmp_path):
    assert _run(tmp_path, stapler_rc=65).returncode != 0


def test_no_notarization_tool_fails_build(tmp_path):
    assert _run(tmp_path, tools=False).returncode != 0
