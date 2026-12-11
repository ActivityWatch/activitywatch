"""scripts/notarize.sh must fail the build when notarization or stapling fails."""

import importlib.util
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "notarize.sh"


def _stub(path: Path, body: str) -> None:
    path.write_text("#!/bin/bash\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def _run(
    tmp_path, *, tools=True, submit_output="status: Accepted",
    dmg_output="status: Accepted", stapler_rc=0, with_app=True, with_dmg=True,
    bundle="ActivityWatch", use_make=False, legacy_only=False,
    script=SCRIPT, export_bundle=True,
):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # Stub `xcrun`: accept/reject each artifact independently and record submissions.
    _stub(
        bin_dir / "xcrun",
        f"""
if [ "{int(tools)}" = 0 ]; then exit 1; fi
if [ "{int(legacy_only)}" = 1 ]; then
    case "$1" in
      notarytool) exit 1 ;;
      -f) exit 0 ;;
    esac
fi
case "$1" in
  notarytool)
    case "$2" in
      submit)
        echo "$3" >> "$SUBMISSIONS"
        echo "  id: 1234-abcd"
        case "$3" in
          *.dmg) echo "{dmg_output}" ;;
          *) echo "{submit_output}" ;;
        esac ;;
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
    (work / "dist").mkdir(parents=True)
    if with_app:
        (work / "dist" / f"{bundle}.app").mkdir()
    if with_dmg:
        (work / "dist" / f"{bundle}.dmg").write_text("dmg")
    env = dict(
        os.environ,
        PATH=f"{bin_dir}:{os.environ['PATH']}",
        APPLE_EMAIL="a@example.com",
        APPLE_PASSWORD="pw",
        APPLE_TEAMID="TEAM",
        APP_BUNDLE=bundle,
        SUBMISSIONS=str(tmp_path / "submissions"),
    )
    if not export_bundle:
        env.pop("APP_BUNDLE")
    if use_make:
        (work / "scripts").mkdir()
        (work / "scripts/notarize.sh").symlink_to(SCRIPT)
        # Pass APP_BUNDLE as a make variable, not an already-exported environment variable.
        env.pop("APP_BUNDLE")
        command = ["make", "-f", str(ROOT / "Makefile"), "dist/notarize", f"APP_BUNDLE={bundle}"]
    else:
        command = ["bash", str(script)]
    return subprocess.run(command, cwd=work, env=env, capture_output=True, text=True, timeout=3)


def test_accepted_notarization_succeeds(tmp_path):
    assert _run(tmp_path).returncode == 0


def test_rejected_notarization_fails_build(tmp_path):
    res = _run(tmp_path, submit_output="status: Invalid")
    assert res.returncode != 0, res.stdout


def test_rejected_dmg_notarization_fails_build(tmp_path):
    res = _run(tmp_path, dmg_output="status: Invalid")
    assert (tmp_path / "submissions").read_text().splitlines() == [
        "dist/ActivityWatch.app.zip", "dist/ActivityWatch.dmg",
    ]
    assert "Notarization failed for dist/ActivityWatch.dmg" in res.stderr
    assert res.returncode != 0, res.stdout


def test_stapler_failure_fails_build(tmp_path):
    assert _run(tmp_path, stapler_rc=65).returncode != 0


def test_no_notarization_tool_fails_build(tmp_path):
    assert _run(tmp_path, tools=False).returncode != 0


def test_obsolete_altool_is_not_used_as_a_fallback(tmp_path):
    res = _run(tmp_path, legacy_only=True)
    assert res.returncode != 0
    assert "notarytool is required" in res.stderr
    assert not (tmp_path / "submissions").exists()


@pytest.mark.parametrize("missing", ["app", "dmg"])
def test_missing_artifact_fails_build(tmp_path, missing):
    res = _run(tmp_path, with_app=missing != "app", with_dmg=missing != "dmg")
    assert res.returncode != 0, res.stdout
    assert f"dist/ActivityWatch.{missing}" in res.stderr


@pytest.mark.parametrize("use_make", [False, True])
def test_research_bundle_is_submitted(tmp_path, use_make):
    res = _run(tmp_path, bundle="ActivityWatch-Research", use_make=use_make)
    assert res.returncode == 0, res.stderr
    assert (tmp_path / "submissions").exists(), res.stdout
    assert (tmp_path / "submissions").read_text().splitlines() == [
        "dist/ActivityWatch-Research.app.zip", "dist/ActivityWatch-Research.dmg",
    ]


@pytest.mark.parametrize("target", ["qt", "tauri"])
@pytest.mark.parametrize("export_bundle", [False, True])
def test_patched_research_script_default_and_override(tmp_path, target, export_bundle):
    spec = importlib.util.spec_from_file_location(
        "research_notarize_patcher", ROOT / "scripts/patch_research_edition_profile.py",
    )
    patcher = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = patcher
    spec.loader.exec_module(patcher)
    root = tmp_path / "patched"
    (root / "scripts").mkdir(parents=True)
    script = root / "scripts/notarize.sh"
    script.write_text(SCRIPT.read_text())
    patches = [p for p in patcher.TARGETS[target] if p.path == "scripts/notarize.sh"]
    patcher.apply_patches(root, patches, check=False)
    bundle = "CustomBundle" if export_bundle else "ActivityWatch-Research"
    res = _run(tmp_path, bundle=bundle, script=script, export_bundle=export_bundle)
    assert res.returncode == 0, res.stderr
    assert (tmp_path / "submissions").read_text().splitlines() == [
        f"dist/{bundle}.app.zip", f"dist/{bundle}.dmg",
    ]


def test_release_workflow_passes_bundle_to_notarization():
    workflow = (ROOT / ".github/workflows/release.yml").read_text()
    calls = [line.strip() for line in workflow.splitlines() if "make dist/notarize" in line]
    assert len(calls) == 2
    assert all('APP_BUNDLE="${BUNDLE}"' in line for line in calls)
