"""Installer privacy opt-out: JSON/TOML persistence and ISS wiring."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[1] / "package"
SCRIPT = PACKAGE / "apply_update_check_opt_out.py"
SPEC = importlib.util.spec_from_file_location("apply_update_check_opt_out", SCRIPT)
assert SPEC and SPEC.loader
opt_out = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(opt_out)

ISS_FILES = (
    PACKAGE / "activitywatch-setup.iss",
    PACKAGE / "aw-tauri.iss",
)
PRIVACY = PACKAGE / "privacy-before-install.txt"
PRIVACY_TAURI = PACKAGE / "privacy-before-install-tauri.txt"
PS1 = PACKAGE / "apply-update-check-opt-out.ps1"
CODE_INCLUDE = PACKAGE / "update-check-opt-out.iss"


def test_qt_creates_settings_json(tmp_path: Path):
    settings = tmp_path / "activitywatch" / "aw-server" / "settings.json"
    opt_out.apply_qt_settings(settings)
    data = json.loads(settings.read_text(encoding="utf-8"))
    assert data["newReleaseCheckData"]["isEnabled"] is False
    assert data["newReleaseCheckData"]["howOftenToCheck"] == 86400
    assert data["newReleaseCheckData"]["timesChecked"] == 0


def test_qt_merges_existing_settings_without_dropping_other_keys(tmp_path: Path):
    settings = tmp_path / "activitywatch" / "aw-server" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(
        json.dumps(
            {
                "theme": "dark",
                "newReleaseCheckData": {
                    "isEnabled": True,
                    "howOftenToCheck": 86400,
                    "timesChecked": 3,
                    "nextCheckTime": "2026-01-01T00:00:00.000Z",
                },
            }
        ),
        encoding="utf-8",
    )
    data = opt_out.apply_qt_settings(settings)
    assert data["theme"] == "dark"
    assert data["newReleaseCheckData"]["isEnabled"] is False
    assert data["newReleaseCheckData"]["timesChecked"] == 3
    assert data["newReleaseCheckData"]["nextCheckTime"] == "2026-01-01T00:00:00.000Z"


def test_ps1_replaces_non_object_release_check_data(tmp_path: Path):
    powershell = shutil.which("powershell.exe") or shutil.which("pwsh")
    if not powershell:
        pytest.skip("PowerShell is not installed")
    settings = tmp_path / opt_out.QT_SETTINGS_REL
    settings.parent.mkdir(parents=True)
    settings.write_text(
        '{"theme":"dark","newReleaseCheckData":"old"}', encoding="utf-8"
    )
    subprocess.run(
        [
            powershell,
            "-NoProfile",
            "-File",
            PS1,
            "-Bundle",
            "qt",
            "-LocalAppData",
            tmp_path,
        ],
        check=True,
    )
    data = json.loads(settings.read_text(encoding="utf-8"))
    assert data == {"theme": "dark", "newReleaseCheckData": opt_out.NEW_RELEASE_CHECK}


def test_qt_cli(tmp_path: Path):
    assert opt_out.main(["--bundle", "qt", "--localappdata", str(tmp_path)]) == 0
    settings = tmp_path / opt_out.QT_SETTINGS_REL
    assert json.loads(settings.read_text())["newReleaseCheckData"]["isEnabled"] is False


def test_tauri_writes_marker_and_leaves_missing_config(tmp_path: Path):
    config_dir = tmp_path / "activitywatch" / "aw-tauri"
    opt_out.apply_tauri_opt_out(config_dir)
    assert (config_dir / "disable-update-check").read_text(encoding="utf-8") == "true\n"
    assert not (config_dir / "config.toml").exists()


def test_tauri_sets_check_false_in_existing_config(tmp_path: Path):
    config_dir = tmp_path / "activitywatch" / "aw-tauri"
    config_dir.mkdir(parents=True)
    (config_dir / "config.toml").write_text(
        "port = 5600\n\n[updates]\nauto_download = true\n",
        encoding="utf-8",
    )
    opt_out.apply_tauri_opt_out(config_dir)
    text = (config_dir / "config.toml").read_text(encoding="utf-8")
    assert "check = false" in text
    assert "auto_download = true" in text
    assert "port = 5600" in text


def test_tauri_replaces_existing_check_true(tmp_path: Path):
    config_dir = tmp_path / "activitywatch" / "aw-tauri"
    config_dir.mkdir(parents=True)
    (config_dir / "config.toml").write_text(
        "[updates]\ncheck = true\nauto_download = true\n",
        encoding="utf-8",
    )
    opt_out.apply_tauri_opt_out(config_dir)
    text = (config_dir / "config.toml").read_text(encoding="utf-8")
    assert text.count("check = false") == 1
    assert "check = true" not in text


def test_tauri_replaces_indented_check_with_comment_without_duplicate(tmp_path: Path):
    config_dir = tmp_path / "activitywatch" / "aw-tauri"
    config_dir.mkdir(parents=True)
    (config_dir / "config.toml").write_text(
        "port = 5600\ncheck = true\n\n[updates]\n  check = true # notify me\nauto_download = true\n",
        encoding="utf-8",
    )
    opt_out.apply_tauri_opt_out(config_dir)
    text = (config_dir / "config.toml").read_text(encoding="utf-8")
    assert "  check = false # notify me" in text
    assert text.count("check = false") == 1
    assert "\ncheck = true\n" in text
    assert "auto_download = true" in text
    assert "port = 5600" in text


@pytest.mark.parametrize("iss_path", ISS_FILES, ids=lambda p: p.name)
def test_iss_wires_privacy_page_and_opt_out(iss_path: Path):
    text = iss_path.read_text(encoding="utf-8")
    page = (
        "privacy-before-install-tauri.txt"
        if iss_path.name == "aw-tauri.iss"
        else "privacy-before-install.txt"
    )
    assert f"InfoBeforeFile={page}\n" in text
    assert 'Name: "updatecheck"' in text
    assert "Check for updates automatically" in text
    assert "dontcopy" in text
    assert "apply-update-check-opt-out.ps1" in text
    assert '#include "update-check-opt-out.iss"' in text
    assert "checkedonce" not in text
    # Inno Setup tasks are checked by default (that's why desktopicon carries
    # `Flags: unchecked`). There is no `checked` flag -- passing it makes ISCC
    # fail with `Parameter "Flags" includes an unknown flag` -- so the opt-out
    # task must carry no Flags at all and stay enabled by default.
    updatecheck_line = re.search(r'Name: "updatecheck"[^\n]*', text).group(0)
    assert "Flags:" not in updatecheck_line
    assert "unchecked" not in updatecheck_line
    if iss_path.name == "aw-tauri.iss":
        assert '#define AWUpdateCheckBundle "tauri"' in text
    else:
        assert '#define AWUpdateCheckBundle "qt"' in text


@pytest.mark.parametrize("page", (PRIVACY, PRIVACY_TAURI), ids=lambda p: p.name)
def test_privacy_text_names_github_and_opt_out(page: Path):
    text = page.read_text(encoding="utf-8")
    assert re.search(r"(?<![\w.])github\.com", text)
    assert re.search(r"(?<![\w.])api\.github\.com", text)
    assert text.isascii()  # Inno reads .txt as ANSI without a BOM
    assert "activity data" in text.lower()
    assert "Check for updates automatically" in text
    assert "SignPath" not in text  # no certificate claim before acceptance


def test_tauri_privacy_text_says_the_web_interface_check_stays():
    # An installer cannot write aw-server-rust's database-backed setting, so the
    # page must not promise that the box switches off the web interface's check.
    text = " ".join(PRIVACY_TAURI.read_text(encoding="utf-8").split())
    assert "does NOT switch that one off" in text
    assert "Settings > Check for new releases" in text
    assert "%LOCALAPPDATA%\\activitywatch\\aw-tauri" in text


def test_code_include_runs_on_postinstall_only_when_unchecked():
    text = CODE_INCLUDE.read_text(encoding="utf-8")
    assert "WizardIsTaskSelected('updatecheck')" in text
    assert "ssPostInstall" in text
    assert "apply-update-check-opt-out.ps1" in text
    assert "ExecAsOriginalUser" in text
    assert "Get-Content" not in PS1.read_text(encoding="utf-8")
    assert text.lstrip().startswith("//")
    assert PS1.is_file()


def test_tauri_crlf_config_gets_single_updates_table(tmp_path: Path):
    config_dir = tmp_path / "activitywatch" / "aw-tauri"
    config_dir.mkdir(parents=True)
    config = config_dir / "config.toml"
    config.write_bytes(b"port = 5600\r\n[updates]\r\ncheck = true\r\n")
    opt_out.apply_tauri_opt_out(config_dir)
    assert config.read_bytes() == b"port = 5600\r\n[updates]\r\ncheck = false\r\n"

    config.write_bytes(b"[updates]\r\ninterval = 5\r\n")
    opt_out.apply_tauri_opt_out(config_dir)
    text = config.read_bytes().decode()
    assert text.count("[updates]") == 1
    assert "check = false" in text


def test_ps1_updates_header_regex_accepts_crlf_and_trailing_comment():
    text = PS1.read_text(encoding="utf-8")
    assert "\\r?$" in text
    assert "(?:#[^\\r\\n]*)?" in text


def test_installer_surfaces_opt_out_failure():
    text = CODE_INCLUDE.read_text(encoding="utf-8")
    assert text.count("SuppressibleMsgBox(") == 2


def _opt_out_config(tmp_path: Path, body: str) -> str:
    config_dir = tmp_path / "activitywatch" / "aw-tauri"
    config_dir.mkdir(parents=True)
    (config_dir / "config.toml").write_text(body, encoding="utf-8")
    opt_out.apply_tauri_opt_out(config_dir)
    return (config_dir / "config.toml").read_text(encoding="utf-8")


def test_tauri_header_with_trailing_comment_is_patched_not_duplicated(tmp_path: Path):
    text = _opt_out_config(
        tmp_path, "[updates] # update settings\ncheck = true\nauto_download = true\n"
    )
    assert text.count("[updates]") == 1
    assert "check = false" in text
    assert "check = true" not in text
    assert "auto_download = true" in text


def test_tauri_header_with_inner_whitespace_is_patched(tmp_path: Path):
    text = _opt_out_config(tmp_path, "[ updates ]\ncheck = true\n")
    assert text.count("[ updates ]") == 1
    assert "[updates]" not in text
    assert "check = false" in text
    assert "check = true" not in text


def test_tauri_inline_updates_table_is_patched_in_place(tmp_path: Path):
    text = _opt_out_config(tmp_path, "updates = { check = true, interval = 5 }\n")
    assert "[updates]" not in text
    assert text.count("updates = {") == 1
    assert "check = false" in text
    assert "interval = 5" in text


def test_tauri_inline_updates_table_without_check_gets_one(tmp_path: Path):
    text = _opt_out_config(tmp_path, "updates = { interval = 5 }\n")
    assert "[updates]" not in text
    assert "updates = { check = false, interval = 5 }" in text


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (
            "port = 5600\nupdates.check = true # notify\nupdates.interval = 5\n",
            "port = 5600\nupdates.check = false # notify\nupdates.interval = 5\n",
        ),
        ("updates . check=true", "updates . check=false"),
        (
            "updates.interval = 5\n\n[server]\nport = 1\n",
            "updates.check = false\nupdates.interval = 5\n\n[server]\nport = 1\n",
        ),
        # Below a header the key is server.updates.check, a different setting.
        (
            "[server]\nupdates.check = true\n",
            "[server]\nupdates.check = true\n\n[updates]\ncheck = false\n",
        ),
    ],
    ids=("check", "spaces", "check-missing", "other-table"),
)
def test_tauri_dotted_updates_keys(tmp_path: Path, before: str, after: str):
    assert _opt_out_config(tmp_path, before) == after


@pytest.mark.parametrize("before", ("on", 1, False, None, [], ["a"]), ids=repr)
def test_qt_check_data_that_is_no_object_is_replaced(tmp_path: Path, before: object):
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"theme": "dark", "newReleaseCheckData": before}))
    data = opt_out.apply_qt_settings(settings)
    assert data == {"theme": "dark", "newReleaseCheckData": opt_out.NEW_RELEASE_CHECK}


def test_tauri_crlf_header_with_comment_preserves_line_endings(tmp_path: Path):
    config_dir = tmp_path / "activitywatch" / "aw-tauri"
    config_dir.mkdir(parents=True)
    config = config_dir / "config.toml"
    config.write_bytes(b"[updates] # update settings\r\ncheck = true\r\n")
    opt_out.apply_tauri_opt_out(config_dir)
    assert config.read_bytes() == (b"[updates] # update settings\r\ncheck = false\r\n")


def test_tauri_non_header_bracket_line_does_not_end_the_section(tmp_path: Path):
    """Only a well-formed table header ends the [updates] section."""
    text = _opt_out_config(tmp_path, "[updates]\n[broken\ncheck = true\n")
    assert text.count("check = false") == 1
    assert "check = true" not in text


def test_tauri_array_of_tables_ends_the_updates_section(tmp_path: Path):
    text = _opt_out_config(tmp_path, "[updates]\n\n[[updates.servers]]\ncheck = true\n")
    assert text.startswith("[updates]\ncheck = false\n")
    assert "[[updates.servers]]\ncheck = true" in text
    assert text.count("check = false") == 1


def test_ps1_normalizes_non_object_settings_root():
    text = PS1.read_text(encoding="utf-8")
    assert "PSCustomObject" in text


def test_module_does_not_use_python_310_only_write_text_kwarg():
    """ActivityWatch still supports Python 3.9 (pyproject: python = "^3.9")."""
    import ast

    tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute) or func.attr != "write_text":
            continue
        assert not any(kw.arg == "newline" for kw in node.keywords), (
            "Path.write_text(newline=...) requires Python 3.10"
        )


def _fill(folder: Path, name: str = "config.toml") -> None:
    folder.mkdir(parents=True)
    (folder / name).write_text("port = 5600\n", encoding="utf-8")


def test_tauri_config_dir_is_local_on_a_new_machine(tmp_path: Path):
    local, roaming = tmp_path / "local", tmp_path / "roaming"
    chosen = opt_out.choose_tauri_config_dir(local, roaming)
    assert chosen == local / "activitywatch" / "aw-tauri"


def test_tauri_config_dir_is_local_when_it_already_exists(tmp_path: Path):
    local, roaming = tmp_path / "local", tmp_path / "roaming"
    _fill(local / "activitywatch" / "aw-tauri")
    assert opt_out.choose_tauri_config_dir(local, roaming) == (
        local / "activitywatch" / "aw-tauri"
    )
    # Roaming content does not move it back: aw-tauri keeps preferring Local.
    _fill(roaming / "activitywatch" / "aw-tauri")
    assert opt_out.choose_tauri_config_dir(local, roaming) == (
        local / "activitywatch" / "aw-tauri"
    )


def test_tauri_config_dir_follows_the_v0140_roaming_config(tmp_path: Path):
    local, roaming = tmp_path / "local", tmp_path / "roaming"
    (local / "activitywatch" / "aw-tauri").mkdir(parents=True)  # exists, empty
    _fill(roaming / "activitywatch" / "aw-tauri")
    chosen = opt_out.choose_tauri_config_dir(local, roaming)
    assert chosen == roaming / "activitywatch" / "aw-tauri"


def test_tauri_migration_leftovers_do_not_count_as_content(tmp_path: Path):
    local, roaming = tmp_path / "local", tmp_path / "roaming"
    _fill(local / "activitywatch" / "aw-tauri", "x.migrated-1234")
    _fill(roaming / "activitywatch" / "aw-tauri")
    assert opt_out.choose_tauri_config_dir(local, roaming) == (
        roaming / "activitywatch" / "aw-tauri"
    )


def test_tauri_cli_patches_the_roaming_config_of_an_update(tmp_path: Path):
    local, roaming = tmp_path / "local", tmp_path / "roaming"
    folder = roaming / "activitywatch" / "aw-tauri"
    folder.mkdir(parents=True)
    (folder / "config.toml").write_text("[updates]\ncheck = true\n", encoding="utf-8")
    args = [
        "--bundle",
        "tauri",
        "--localappdata",
        str(local),
        "--appdata",
        str(roaming),
    ]
    assert opt_out.main(args) == 0
    assert "check = false" in (folder / "config.toml").read_text(encoding="utf-8")
    assert (folder / "disable-update-check").is_file()
    # Nothing is created in the new folder: that would hide the old config.
    assert not (local / "activitywatch" / "aw-tauri").exists()


def test_tauri_cli_on_a_new_machine_writes_the_marker_under_local(tmp_path: Path):
    local, roaming = tmp_path / "local", tmp_path / "roaming"
    args = [
        "--bundle",
        "tauri",
        "--localappdata",
        str(local),
        "--appdata",
        str(roaming),
    ]
    assert opt_out.main(args) == 0
    folder = local / "activitywatch" / "aw-tauri"
    assert (folder / "disable-update-check").is_file()
    assert not (folder / "config.toml").exists()
    assert not roaming.exists()


def test_ps1_chooses_the_tauri_folder_like_the_python_spec():
    text = PS1.read_text(encoding="utf-8")
    assert "function Get-TauriConfigDir" in text
    assert "Get-TauriConfigDir $LocalAppData $AppData" in text
    # Same migration leftovers as _MIGRATION_TAGS in the Python spec.
    assert "migrating|migrated|pre-migration" in text


# The installer runs the PowerShell script, not the Python module. On Windows
# these tests run the real script on the same files and compare the results.
# Windows PowerShell 5.1 (powershell.exe) is what Inno Setup starts.
POWERSHELL = shutil.which("powershell.exe")
needs_powershell = pytest.mark.skipif(not POWERSHELL, reason="needs Windows PowerShell")


def _run_ps1(bundle: str, local: Path, roaming: Path) -> None:
    # Same switches as update-check-opt-out.iss, plus explicit folders.
    result = subprocess.run(
        [
            POWERSHELL,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(PS1),
            "-Bundle",
            bundle,
            "-LocalAppData",
            str(local),
            "-AppData",
            str(roaming),
        ],
        capture_output=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")


def _run_python(bundle: str, local: Path, roaming: Path) -> None:
    args = ["--bundle", bundle, "--localappdata", str(local), "--appdata", str(roaming)]
    assert opt_out.main(args) == 0


def _tree(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


QT_SETTINGS = {
    "missing": None,
    "empty": b"",
    "array-root": b"[1, 2]",
    "other-keys": json.dumps(
        {
            "theme": "dark",
            "name": "Bj\u00e4reholt <&'> \u65e5\u672c",
            "always_active_pattern": "",
            "devmode": False,
            "landingpage": None,
            "classes": [{"id": 0, "name": ["Work"], "rule": {"type": "regex"}}],
            "views": [
                {
                    "id": "summary",
                    "elements": [{"type": "top_apps", "size": 3, "props": {"a": []}}],
                }
            ],
            "newReleaseCheckData": {
                "isEnabled": True,
                "howOftenToCheck": 86400,
                "timesChecked": 3,
                "nextCheckTime": "2026-01-01T00:00:00.000Z",
            },
        },
        ensure_ascii=False,
    ).encode("utf-8"),
    "partial-check-data": b'{"newReleaseCheckData": {"isEnabled": true}}',
    "check-data-string": b'{"theme": "dark", "newReleaseCheckData": "on"}',
    "check-data-number": b'{"theme": "dark", "newReleaseCheckData": 1}',
    "check-data-false": b'{"theme": "dark", "newReleaseCheckData": false}',
    "check-data-empty-list": b'{"theme": "dark", "newReleaseCheckData": []}',
    "check-data-list": b'{"theme": "dark", "newReleaseCheckData": [{"isEnabled": true}]}',
}


@needs_powershell
@pytest.mark.parametrize("before", QT_SETTINGS.values(), ids=QT_SETTINGS.keys())
def test_ps1_writes_the_same_qt_settings(tmp_path: Path, before: bytes | None):
    results = []
    for run in (_run_python, _run_ps1):
        local = tmp_path / run.__name__
        settings = local / opt_out.QT_SETTINGS_REL
        if before is not None:
            settings.parent.mkdir(parents=True)
            settings.write_bytes(before)
        run("qt", local, tmp_path / "roaming")
        # Layout and escaping differ between the two; the data must not.
        # utf-8, not utf-8-sig: a byte order mark would break aw-server.
        results.append(json.loads(settings.read_bytes().decode("utf-8")))
    assert results[1] == results[0]


QUOTED_TAURI_CONFIGS = (
    [
        (
            f"{updates}.{check} = true # notify\n",
            f"{updates}.{check} = false # notify\n",
        )
        for updates in ("updates", '"updates"', "'updates'")
        for check in ("check", '"check"', "'check'")
    ]
    + [
        (
            f"[{table}]\nupdates.check = true\n",
            f"[{table}]\nupdates.check = true\n\n[updates]\ncheck = false\n",
        )
        for table in ('"server"', "'server'", 'server."child"', '["server"]')
    ]
    + [
        (
            '[updates]\n["server"]\ncheck = true\n',
            '[updates]\ncheck = false\n["server"]\ncheck = true\n',
        ),
        (
            '["server"]\nupdates = { check = true }\n',
            '["server"]\nupdates = { check = true }\n\n[updates]\ncheck = false\n',
        ),
        ('"updates".interval = 5\n', 'updates.check = false\n"updates".interval = 5\n'),
        ('["updates"]\n"check" = true\n', '["updates"]\n"check" = false\n'),
        ("['updates']\n'check' = true\n", "['updates']\n'check' = false\n"),
        ('updates = { "check" = true }\n', 'updates = { "check" = false }\n'),
        *[
            (
                f'note = {quote}\n["updates"]\ncheck = true\n{quote}\n[updates]\ncheck = true\n',
                f'note = {quote}\n["updates"]\ncheck = true\n{quote}\n[updates]\ncheck = false\n',
            )
            for quote in ('"""', "'''")
        ],
        *[
            (prefix + "updates.check = true\n", prefix + "updates.check = false\n")
            for prefix in (
                "# triple quotes in a comment: \"\"\" and '''\n",
                'note = \'"""\'\n',
                'note = """escaped \\""" and a newline\n["server"]\n"""\n',
            )
        ],
        (
            "updates = { note = ', \"check\" = true', check = true }\n",
            "updates = { note = ', \"check\" = true', check = false }\n",
        ),
        (
            'note = """text"""" # " """\n[updates]\ncheck = true\nnote2 = """another"""\n',
            'note = """text"""" # " """\n[updates]\ncheck = false\nnote2 = """another"""\n',
        ),
        (
            "note = '''text'''' # ' '''\n[updates]\ncheck = true\nnote2 = '''another'''\n",
            "note = '''text'''' # ' '''\n[updates]\ncheck = false\nnote2 = '''another'''\n",
        ),
    ]
)


@pytest.mark.parametrize("before,after", QUOTED_TAURI_CONFIGS)
@pytest.mark.parametrize("backend", ("python", "powershell"))
def test_tauri_quoted_keys_and_headers(
    tmp_path: Path, before: str, after: str, backend: str
):
    if backend == "powershell" and not POWERSHELL:
        pytest.skip("needs Windows PowerShell")
    run = _run_python if backend == "python" else _run_ps1
    local, roaming = tmp_path / "local", tmp_path / "roaming"
    config = local / opt_out.TAURI_REL / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_bytes(before.encode("utf-8"))
    run("tauri", local, roaming)
    assert config.read_bytes().decode("utf-8") == after
    # The installer may run again: never insert a duplicate key on the next run.
    run("tauri", local, roaming)
    assert config.read_bytes().decode("utf-8") == after


# Exercise the installer entry points, not just the TOML replacement helper.
ARRAY_TAURI_CONFIGS = [
    prefix + f"channels = [\n  {element}{comma}\n]\n" + setting
    for prefix, setting in (
        ("[updates]\n", "check = true\n"),
        ("", "updates.check = true\n"),
        ("", "updates.interval = 5\n"),
        ("", "updates = { check = true }\n"),
    )
    for element in ('["stable"]', '[["stable"]\n  ],\n  ["beta"]')
    for comma in (",", "", " # final element")
]


@pytest.mark.parametrize("before", ARRAY_TAURI_CONFIGS)
@pytest.mark.parametrize("backend", ("python", "powershell"))
def test_tauri_array_elements_are_not_table_headers(
    tmp_path: Path, before: str, backend: str
):
    if backend == "powershell" and not POWERSHELL:
        pytest.skip("needs Windows PowerShell")
    run = _run_python if backend == "python" else _run_ps1
    local, roaming = tmp_path / "local", tmp_path / "roaming"
    config = local / opt_out.TAURI_REL / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_bytes(before.encode("utf-8"))
    if "check = true" in before:
        after = before.replace("check = true", "check = false")
    else:
        after = before.replace(
            "updates.interval", "updates.check = false\nupdates.interval"
        )
    for _ in range(2):
        run("tauri", local, roaming)
        assert config.read_bytes() == after.encode("utf-8")
        assert (config.parent / opt_out.DISABLE_MARKER_NAME).read_bytes() == b"true\n"


@pytest.mark.parametrize("backend", ("python", "powershell"))
@pytest.mark.parametrize("newline", ("\n", "\r\n"))
def test_tauri_utf8_bom(tmp_path: Path, backend: str, newline: str):
    if backend == "powershell" and not POWERSHELL:
        pytest.skip("needs Windows PowerShell")
    run = _run_python if backend == "python" else _run_ps1
    local, roaming = tmp_path / "local", tmp_path / "roaming"
    config = local / opt_out.TAURI_REL / "config.toml"
    config.parent.mkdir(parents=True)
    before = f"[updates]{newline}check = true{newline}"
    config.write_bytes(b"\xef\xbb\xbf" + before.encode("utf-8"))
    for _ in range(2):
        run("tauri", local, roaming)
        assert config.read_bytes() == before.replace("true", "false").encode("utf-8")


@pytest.mark.parametrize("backend", ("python", "powershell"))
@pytest.mark.parametrize("note", ('note = "}"', "note = '}'", '"}" = "{"'))
def test_tauri_inline_quoted_braces(tmp_path: Path, backend: str, note: str):
    if backend == "powershell" and not POWERSHELL:
        pytest.skip("needs Windows PowerShell")
    run = _run_python if backend == "python" else _run_ps1
    local, roaming = tmp_path / "local", tmp_path / "roaming"
    config = local / opt_out.TAURI_REL / "config.toml"
    config.parent.mkdir(parents=True)
    before = f"updates = {{ {note}, check = true }}\n"
    config.write_bytes(before.encode("utf-8"))
    run("tauri", local, roaming)
    assert config.read_bytes() == before.replace(
        "check = true", "check = false"
    ).encode("utf-8")


@pytest.mark.parametrize("backend", ("python", "powershell"))
def test_qt_utf8_bom(tmp_path: Path, backend: str):
    if backend == "powershell" and not POWERSHELL:
        pytest.skip("needs Windows PowerShell")
    run = _run_python if backend == "python" else _run_ps1
    local, roaming = tmp_path / "local", tmp_path / "roaming"
    settings = local / opt_out.QT_SETTINGS_REL
    settings.parent.mkdir(parents=True)
    settings.write_bytes(
        b'\xef\xbb\xbf{"newReleaseCheckData":{"isEnabled":true},"port":5601}\r\n'
    )
    run("qt", local, roaming)
    saved = json.loads(settings.read_text(encoding="utf-8"))
    assert saved["newReleaseCheckData"]["isEnabled"] is False
    assert saved["port"] == 5601


TAURI_CONFIGS = {
    "missing": None,
    "empty": "",
    "no-updates-table": "port = 5600\n",
    "no-final-newline": "port = 5600",
    "check-true": "[updates]\ncheck = true\nauto_download = true\n",
    "check-missing": "port = 5600\n\n[updates]\nauto_download = true\n",
    "indented-with-comment": (
        "port = 5600\ncheck = true\n\n[updates]\n  check = true # notify me\n"
    ),
    "crlf": "port = 5600\r\n[updates]\r\ncheck = true\r\n",
    "crlf-check-missing": "[updates]\r\ninterval = 5\r\n",
    "header-comment": "[updates] # update settings\r\ncheck = true\r\n",
    "header-whitespace": "[ updates ]\ncheck = true\n",
    "inline-table": "updates = { check = true, interval = 5 }\n",
    "inline-table-check-missing": "updates = { interval = 5 }\n",
    "inline-table-empty": "updates = {}\n",
    "dotted": "port = 5600\r\nupdates.check = true # notify\r\nupdates.interval = 5\r\n",
    "dotted-spaces": "updates . check=true",
    "dotted-check-missing": "port = 1\nupdates.interval = 5\n\n[server]\nport = 1\n",
    "dotted-in-other-table": "[server]\nupdates.check = true\n",
    "broken-header": "[updates]\n[broken\ncheck = true\n",
    "array-of-tables": "[updates]\n\n[[updates.servers]]\ncheck = true\n",
    "non-ascii": "# Bj\u00e4reholt \u65e5\u672c\n[updates]\ncheck = true\n",
    **{f"quoted-{i}": before for i, (before, _) in enumerate(QUOTED_TAURI_CONFIGS)},
}


@needs_powershell
@pytest.mark.parametrize("folder", ("local", "roaming"))
@pytest.mark.parametrize("before", TAURI_CONFIGS.values(), ids=TAURI_CONFIGS.keys())
def test_ps1_writes_the_same_tauri_files(
    tmp_path: Path, before: str | None, folder: str
):
    results = []
    for run in (_run_python, _run_ps1):
        root = tmp_path / run.__name__
        root.mkdir()
        if before is not None:
            config = root / folder / opt_out.TAURI_REL / "config.toml"
            config.parent.mkdir(parents=True)
            config.write_bytes(before.encode("utf-8"))
        run("tauri", root / "local", root / "roaming")
        results.append(_tree(root))
    assert results[1] == results[0]
    assert any(name.endswith("disable-update-check") for name in results[1])


def _set_listable(folder: Path, listable: bool) -> None:
    if os.name == "nt":
        everyone = "*S-1-1-0"
        change = ["/remove:d", everyone] if listable else ["/deny", f"{everyone}:(RD)"]
        subprocess.run(
            ["icacls", str(folder), *change], check=True, capture_output=True
        )
    else:
        folder.chmod(0o700 if listable else 0)


@needs_powershell
def test_ps1_treats_an_unreadable_folder_as_empty_like_python(tmp_path: Path):
    results = []
    for run in (_run_python, _run_ps1):
        root = tmp_path / run.__name__
        old_config = root / "roaming" / opt_out.TAURI_REL
        _fill(old_config)
        _set_listable(old_config, False)
        try:
            with pytest.raises(PermissionError):
                os.listdir(old_config)
            run("tauri", root / "local", root / "roaming")
        finally:
            _set_listable(old_config, True)
        results.append(_tree(root))
    assert results[1] == results[0]
    marker = Path("local") / opt_out.TAURI_REL / opt_out.DISABLE_MARKER_NAME
    assert marker.as_posix() in results[1]
