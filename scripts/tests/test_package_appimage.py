"""Tests for scripts/package/package-appimage.sh (#1644).

Network downloads (wget) and optionally unzip are stubbed; the script's own
error handling (set -euo pipefail), SHA-256 verification (via real sha256sum),
AppRun generation, and output naming run for real.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
PACKAGE_APPIMAGE = SCRIPTS / "package" / "package-appimage.sh"
APPRUN = SCRIPTS / "package" / "AppRun"

FAKE_LINUXDEPLOY = (
    "#!/bin/bash\n"
    'printf "%s\\n" "$*" >> "${TEST_LOG_DIR}/linuxdeploy.calls"\n'
    'echo "fake appimage" > ActivityWatch-x86_64.AppImage\n'
)
FAKE_APPIMAGETOOL = "#!/bin/bash\nexit 0\n"


def _write_lf(path: Path, content: str, *, executable: bool = False) -> None:
    path.write_bytes(content.encode("utf-8"))
    if executable:
        path.chmod(path.stat().st_mode | stat.S_IEXEC)


def _make_dist_zip(dist_dir: Path, name: str = "activitywatch-v0.14.4-linux-x86_64.zip") -> Path:
    zip_path = dist_dir / name
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("activitywatch/aw-qt", "#!/bin/sh\nexit 0\n")
        zf.writestr("activitywatch/aw-qt.desktop", "[Desktop Entry]\nName=ActivityWatch\n")
        zf.writestr("activitywatch/media/logo/logo.png", b"PNG")
    return zip_path


def _make_wget_stub(
    bin_dir: Path,
    payloads: dict[str, Path],
    *,
    fail_on_call: int | None = None,
) -> None:
    """Install a wget stub supporting both `wget <url>` and `wget -O <dest> <url>`."""
    cases = []
    for filename, src in payloads.items():
        # Match by URL basename so both continuous and pinned URLs work.
        cases.append(
            f'  *{filename}) cp "{src.as_posix()}" "$dest" ;;'
        )
    case_block = "\n".join(cases)
    fail_snippet = ""
    if fail_on_call is not None:
        fail_snippet = (
            f'if [[ "$call_num" -eq {fail_on_call} ]]; then\n'
            '  echo "simulated download failure" >&2\n'
            "  exit 8\n"
            "fi\n"
        )
    stub = (
        "#!/bin/bash\n"
        'dest=""\n'
        'url=""\n'
        "while [[ $# -gt 0 ]]; do\n"
        '  case "$1" in\n'
        '    -O) dest="$2"; shift 2 ;;\n'
        '    -q|--quiet|-nv|--no-verbose) shift ;;\n'
        '    *) url="$1"; shift ;;\n'
        "  esac\n"
        "done\n"
        'if [[ -z "$dest" ]]; then dest="$(basename "$url")"; fi\n'
        'printf "%s\\n" "$url" >> "${TEST_LOG_DIR}/wget.calls"\n'
        'call_num=$(wc -l < "${TEST_LOG_DIR}/wget.calls")\n'
        f"{fail_snippet}"
        'case "$url" in\n'
        f"{case_block}\n"
        '  *) echo "unexpected URL: $url" >&2; exit 99 ;;\n'
        "esac\n"
    )
    _write_lf(bin_dir / "wget", stub, executable=True)


def _run_script(
    tmp_path: Path,
    *,
    script: Path = PACKAGE_APPIMAGE,
    fail_wget_call: int | None = None,
    fail_unzip: bool = False,
    linuxdeploy_body: str = FAKE_LINUXDEPLOY,
    appimagetool_body: str = FAKE_APPIMAGETOOL,
    extra_env: dict[str, str] | None = None,
    unset_env: tuple[str, ...] = ("AW_RESEARCH_EDITION",),
) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
    work = tmp_path / "work"
    dist = work / "dist"
    dist.mkdir(parents=True)
    _make_dist_zip(dist)

    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    ld_file = fixtures / "linuxdeploy-x86_64.AppImage"
    at_file = fixtures / "appimagetool-x86_64.AppImage"
    _write_lf(ld_file, linuxdeploy_body, executable=True)
    _write_lf(at_file, appimagetool_body, executable=True)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _make_wget_stub(
        bin_dir,
        {
            "linuxdeploy-x86_64.AppImage": ld_file,
            "appimagetool-x86_64.AppImage": at_file,
        },
        fail_on_call=fail_wget_call,
    )
    if fail_unzip:
        _write_lf(
            bin_dir / "unzip",
            '#!/bin/bash\necho "simulated unzip failure" >&2\nexit 9\n',
            executable=True,
        )

    log_dir = tmp_path / "logs"
    log_dir.mkdir()

    env = dict(os.environ)
    for key in unset_env:
        env.pop(key, None)
    env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
    env["TEST_LOG_DIR"] = log_dir.as_posix()
    if extra_env:
        env.update(extra_env)

    result = subprocess.run(
        ["bash", script.as_posix()],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return result, work, log_dir


def _extract_sha256_vars(script_text: str) -> dict[str, str]:
    found = {}
    for var in ("LINUXDEPLOY_SHA256", "APPIMAGETOOL_SHA256"):
        m = re.search(rf'^{var}="([0-9a-f]{{64}})"$', script_text, re.MULTILINE)
        if m:
            found[var] = m.group(1)
    return found


def _script_with_fixture_hashes(tmp_path: Path) -> Path:
    text = PACKAGE_APPIMAGE.read_text(encoding="utf-8")
    hashes = _extract_sha256_vars(text)
    assert set(hashes) == {"LINUXDEPLOY_SHA256", "APPIMAGETOOL_SHA256"}, (
        "package-appimage.sh must pin LINUXDEPLOY_SHA256 and APPIMAGETOOL_SHA256"
    )
    ld_sha = hashlib.sha256(FAKE_LINUXDEPLOY.encode("utf-8")).hexdigest()
    at_sha = hashlib.sha256(FAKE_APPIMAGETOOL.encode("utf-8")).hexdigest()
    patched = text.replace(hashes["LINUXDEPLOY_SHA256"], ld_sha).replace(
        hashes["APPIMAGETOOL_SHA256"], at_sha
    )
    copy = tmp_path / "package-appimage.sh"
    _write_lf(copy, patched, executable=True)
    shutil.copy(APPRUN, tmp_path)
    return copy


def test_urls_are_pinned_and_checksums_defined() -> None:
    text = PACKAGE_APPIMAGE.read_text(encoding="utf-8")
    code_lines = [
        line for line in text.splitlines() if not line.lstrip().startswith("#")
    ]
    code = "\n".join(code_lines)
    assert "set -euo pipefail" in code
    assert "/releases/download/continuous/" not in code
    assert "/releases/latest/" not in code
    hashes = _extract_sha256_vars(text)
    assert set(hashes) == {"LINUXDEPLOY_SHA256", "APPIMAGETOOL_SHA256"}


def test_missing_zip_aborts_before_download(tmp_path: Path) -> None:
    work = tmp_path / "work"
    (work / "dist").mkdir(parents=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    _make_wget_stub(bin_dir, {})
    env = dict(os.environ)
    env.pop("AW_RESEARCH_EDITION", None)
    env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
    env["TEST_LOG_DIR"] = log_dir.as_posix()
    res = subprocess.run(
        ["bash", PACKAGE_APPIMAGE.as_posix()],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert res.returncode != 0
    assert "no zip archive" in res.stderr
    assert not (log_dir / "wget.calls").exists()


def test_failed_unzip_aborts_before_download(tmp_path: Path) -> None:
    res, work, log_dir = _run_script(tmp_path, fail_unzip=True)
    assert res.returncode != 0
    assert "simulated unzip failure" in res.stderr
    assert not (log_dir / "wget.calls").exists(), "script continued past failed unzip"
    assert not list((work / "dist").glob("*.AppImage"))


def test_failed_wget_aborts_immediately(tmp_path: Path) -> None:
    res, work, log_dir = _run_script(tmp_path, fail_wget_call=1)
    assert res.returncode != 0
    assert "simulated download failure" in res.stderr
    wget_calls = (log_dir / "wget.calls").read_text(encoding="utf-8").splitlines()
    assert len(wget_calls) == 1, f"script continued after failed wget: {wget_calls}"
    assert not (log_dir / "linuxdeploy.calls").exists()
    assert not list((work / "dist").glob("*.AppImage"))


def test_checksum_mismatch_aborts_before_execution(tmp_path: Path) -> None:
    # Run the real unmodified script: the fake binaries do not match the real
    # pinned SHA-256 digests, so sha256sum must reject them before execution.
    res, work, log_dir = _run_script(tmp_path)
    assert res.returncode != 0
    assert (log_dir / "wget.calls").exists()
    assert "SHA-256" in res.stderr
    assert not (log_dir / "linuxdeploy.calls").exists(), (
        "unverified linuxdeploy binary was executed"
    )
    assert not (work / "linuxdeploy-x86_64.AppImage").exists()
    assert not list((work / "dist").glob("*.AppImage"))


def test_appimagetool_checksum_mismatch_aborts_before_execution(tmp_path: Path) -> None:
    # Give linuxdeploy a matching hash but tamper with appimagetool.
    text = PACKAGE_APPIMAGE.read_text(encoding="utf-8")
    hashes = _extract_sha256_vars(text)
    assert set(hashes) == {"LINUXDEPLOY_SHA256", "APPIMAGETOOL_SHA256"}
    ld_sha = hashlib.sha256(FAKE_LINUXDEPLOY.encode("utf-8")).hexdigest()
    copy = tmp_path / "package-appimage.sh"
    _write_lf(copy, text.replace(hashes["LINUXDEPLOY_SHA256"], ld_sha), executable=True)
    shutil.copy(APPRUN, tmp_path)

    res, work, log_dir = _run_script(tmp_path, script=copy)
    assert res.returncode != 0
    assert "SHA-256" in res.stderr
    assert not (log_dir / "linuxdeploy.calls").exists()
    assert not (work / "appimagetool-x86_64.AppImage").exists()
    assert not list((work / "dist").glob("*.AppImage"))


@pytest.mark.parametrize(
    ("extra_env", "expected_name"),
    [
        ({}, "activitywatch-linux-x86_64.AppImage"),
        ({"AW_RESEARCH_EDITION": "false"}, "activitywatch-linux-x86_64.AppImage"),
        ({"AW_RESEARCH_EDITION": "true"}, "activitywatch-research-linux-x86_64.AppImage"),
    ],
)
def test_verified_downloads_build_appimage(
    tmp_path: Path, extra_env: dict[str, str], expected_name: str
) -> None:
    script = _script_with_fixture_hashes(tmp_path)
    res, work, log_dir = _run_script(tmp_path, script=script, extra_env=extra_env)
    assert res.returncode == 0, res.stderr

    wget_calls = (log_dir / "wget.calls").read_text(encoding="utf-8").splitlines()
    assert len(wget_calls) == 2
    assert all("/continuous/" not in url for url in wget_calls)
    assert any("linuxdeploy-x86_64.AppImage" in url for url in wget_calls)
    assert any("appimagetool-x86_64.AppImage" in url for url in wget_calls)

    apprun = work / "activitywatch" / "AppRun"
    assert apprun.is_file()
    expected = APPRUN.read_bytes()
    if extra_env.get("AW_RESEARCH_EDITION") == "true":
        expected = expected.replace(b"app_name=activitywatch\n", b"app_name=activitywatch-research\n")
    assert apprun.read_bytes() == expected
    assert os.access(apprun, os.X_OK)

    out = work / "dist" / expected_name
    assert out.is_file()
    assert out.read_text(encoding="utf-8") == "fake appimage\n"


@pytest.mark.skipif(
    not sys.platform.startswith("linux") or shutil.which("dash") is None or shutil.which("flock") is None,
    reason="needs Linux, dash and flock",
)
@pytest.mark.parametrize("research", [False, True])
@pytest.mark.parametrize("xdg", [False, True])
def test_packaged_launcher_keeps_edition_data_separate(tmp_path: Path, research: bool, xdg: bool) -> None:
    from test_apprun import App

    script = _script_with_fixture_hashes(tmp_path)
    res, work, _ = _run_script(
        tmp_path, script=script, extra_env={"AW_RESEARCH_EDITION": str(research).lower()}
    )
    assert res.returncode == 0, res.stderr
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    app = App(runtime, ["dash"])
    shutil.copy(work / "activitywatch" / "AppRun", app.mount / "AppRun")
    home = runtime / "home"
    home.mkdir()
    data = runtime / "data" if xdg else home / ".local" / "share"
    edition = "activitywatch-research" if research else "activitywatch"
    app.copies = data / edition / "aw-qt" / "appimage"
    # Runtime variables must not override the edition chosen at build time.
    env = {"HOME": str(home), "XDG_DATA_HOME": str(data) if xdg else "",
           "AW_RESEARCH_EDITION": str(not research).lower(), "AW_PROFILE": "default"}
    first, err = app.run(**env)
    assert err == ""
    assert first[0].startswith(f"{app.copies}/")
    assert app.run(**env)[0][0] == first[0]
    assert app.unpacked() == 1
    other = "activitywatch" if research else "activitywatch-research"
    assert not (data / other).exists()
