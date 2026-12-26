"""scripts/notarize.sh must fail the build when notarization or stapling fails."""

import importlib.util
import os
import re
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
    script=SCRIPT, export_bundle=True, target=None,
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
        command = ["make", "-f", str(ROOT / "Makefile"), f"dist/notarize{f'-{target}' if target else ''}", f"APP_BUNDLE={bundle}"]
    else:
        command = ["bash", str(script), *([target] if target else [])]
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


@pytest.mark.parametrize("use_make", [False, True])
@pytest.mark.parametrize("target,submitted", [("app", "app.zip"), ("dmg", "dmg")])
def test_one_artifact_is_notarized_without_the_other(tmp_path, use_make, target, submitted):
    """The app is notarized before the DMG that will contain it exists."""
    res = _run(
        tmp_path, target=target, use_make=use_make,
        with_app=target == "app", with_dmg=target == "dmg",
    )
    assert res.returncode == 0, res.stderr
    assert (tmp_path / "submissions").read_text().splitlines() == [f"dist/ActivityWatch.{submitted}"]


@pytest.mark.parametrize("target", ["app", "dmg"])
def test_missing_requested_artifact_fails_build(tmp_path, target):
    res = _run(tmp_path, target=target, with_app=target != "app", with_dmg=target != "dmg")
    assert res.returncode != 0, res.stdout
    assert f"dist/ActivityWatch.{target}" in res.stderr


def test_unknown_target_fails_build(tmp_path):
    res = _run(tmp_path, target="zip")
    assert res.returncode != 0
    assert not (tmp_path / "submissions").exists()


def test_release_workflow_staples_app_before_packing_dmg():
    workflow = (ROOT / ".github/workflows/release.yml").read_text()
    steps = re.findall(r'make "?dist/(notarize-app|notarize-dmg|\$\{BUNDLE\}\.(?:app|dmg))', workflow)
    assert steps == ["${BUNDLE}.app", "notarize-app", "${BUNDLE}.dmg", "notarize-dmg"] * 2


@pytest.mark.parametrize("tauri", ["true", "false"])
def test_building_dmg_keeps_the_stapled_app(tmp_path, tauri):
    """The app is a prerequisite of the DMG; rebuilding it would drop the ticket."""
    icon = tmp_path / "aw-qt/media/logo/logo.icns"
    icon.parent.mkdir(parents=True)
    (icon.parent / "logo.png").write_text("png")
    icon.write_text("icns")
    app = tmp_path / "dist/ActivityWatch.app"
    command = [
        "make", "-n", "-f", str(ROOT / "Makefile"), "dist/ActivityWatch.dmg", f"TAURI_BUILD={tauri}",
    ]

    def plan():
        res = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, timeout=10)
        assert res.returncode == 0, res.stderr
        return res.stdout

    builder = "build_app_tauri.sh" if tauri == "true" else "pyinstaller --clean"
    assert builder in plan()  # without an app, the DMG target builds it
    app.mkdir(parents=True)
    assert builder not in plan()
    assert "dmgbuild -s" in plan()


def test_release_workflow_passes_bundle_to_notarization():
    workflow = (ROOT / ".github/workflows/release.yml").read_text()
    calls = [line.strip() for line in workflow.splitlines() if "make dist/notarize" in line]
    assert len(calls) == 4
    assert all('APP_BUNDLE="${BUNDLE}"' in line for line in calls)
