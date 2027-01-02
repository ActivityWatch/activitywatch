#!/usr/bin/env python3
"""Persist an installer opt-out of automatic GitHub update checks.

The Windows Inno installer runs the PowerShell sibling of this script. This
module is the tested spec for the same file shapes:

- Qt bundle: ``%LOCALAPPDATA%\\activitywatch\\aw-server\\settings.json``
  (``newReleaseCheckData.isEnabled = false``). Missing files are created;
  existing files keep every other key.
- Tauri bundle: marker ``disable-update-check`` in aw-tauri's config folder,
  ``%LOCALAPPDATA%\\activitywatch\\aw-tauri`` (v0.14.0 used the Roaming
  ``%APPDATA%`` folder, see :func:`choose_tauri_config_dir`). If
  ``config.toml`` already exists, ``[updates] check`` is set to false
  without rewriting the rest of the file. A missing config is left missing
  so aw-tauri can still write its first-run defaults; the marker is what
  disables the check on that first run (ActivityWatch/aw-tauri#314 plus the
  installer marker).

The web interface keeps its own setting in aw-server-rust's database
(``settings.newReleaseCheckData``), which an installer cannot write while the
server is not running. aw-tauri writes it from the marker at its next start,
before the server listens, so the marker is needed even when ``config.toml``
could be edited here.
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

NEW_RELEASE_CHECK = {
    "isEnabled": False,
    "howOftenToCheck": 86400,
    "timesChecked": 0,
    "nextCheckTime": "1970-01-01T00:00:00.000Z",
}

DISABLE_MARKER_NAME = "disable-update-check"
QT_SETTINGS_REL = Path("activitywatch") / "aw-server" / "settings.json"

# Bare and quoted spellings name the same TOML key.
_UPDATES_KEY = r"""(?:updates|"updates"|'updates')"""
_CHECK_KEY = r"""(?:check|"check"|'check')"""
_TABLE_KEY = r"""(?:[A-Za-z0-9_-]+|"(?:[^"\\\r\n]|\\.)*"|'[^'\r\n]*')"""
_UPDATES_HEADER = re.compile(
    rf"(?m)^[ \t]*\[[ \t]*{_UPDATES_KEY}[ \t]*\][ \t]*(?:#[^\r\n]*)?\r?$"
)
_UPDATES_INLINE = re.compile(rf"(?m)^[ \t]*{_UPDATES_KEY}[ \t]*=[ \t]*\{{")
_UPDATES_DOTTED = re.compile(rf"(?m)^[ \t]*{_UPDATES_KEY}[ \t]*\.")
_CHECK_DOTTED = re.compile(
    rf"(?m)^[ \t]*{_UPDATES_KEY}[ \t]*\.[ \t]*{_CHECK_KEY}[ \t]*=[ \t]*(true|false)\b"
)
_CHECK_IN_SECTION = re.compile(rf"(?m)^([ \t]*{_CHECK_KEY}[ \t]*=[ \t]*)(true|false)\b")
_CHECK_INLINE = re.compile(rf"(?:^|,)([ \t]*{_CHECK_KEY}[ \t]*=[ \t]*)(true|false)\b")
_TABLE_PATH = rf"[ \t]*{_TABLE_KEY}(?:[ \t]*\.[ \t]*{_TABLE_KEY})*[ \t]*"
_NEXT_TABLE = re.compile(
    rf"(?m)^[ \t]*(?:\[{_TABLE_PATH}\]|\[\[{_TABLE_PATH}\]\])[ \t]*(?:#[^\r\n]*)?\r?$"
)
# Consume headers, comments and strings before square brackets. Array elements
# can look exactly like table headers, even with no trailing comma.
_TOML_TOKENS = re.compile(
    _NEXT_TABLE.pattern
    + r'''|#[^\r\n]*|(?P<multi>"""(?:[^"\\]|\\.|"(?!""))*"""(?:"{0,2})|'''
    r"'''[\s\S]*?'''(?:'{0,2}))"
    r"|\"(?:[^\"\\\r\n]|\\.)*\"|'[^'\r\n]*'|(?P<bracket>[\[\]])",
    re.DOTALL,
)
_INLINE_TOKENS = re.compile(
    r"""(?:^|,)[ \t]*(?:"(?:[^"\\\r\n]|\\.)*"|'[^'\r\n]*')[ \t]*=|"""
    r"""(?P<str>"(?:[^"\\\r\n]|\\.)*"|'[^'\r\n]*')"""
)


def _mask_toml_values(text: str) -> str:
    depth = 0

    def mask(match: re.Match) -> str:
        nonlocal depth
        inside_array = depth > 0
        if match.group("bracket") == "[":
            depth += 1
        elif match.group("bracket") == "]":
            depth = max(0, depth - 1)
        if inside_array or depth > 0 or match.group("multi") is not None:
            return re.sub(r"[^\r\n]", " ", match.group())
        return match.group()

    return _TOML_TOKENS.sub(mask, text)


def _mask_inline_strings(text: str) -> str:
    return _INLINE_TOKENS.sub(
        lambda match: " " * len(match.group())
        if match.group("str") is not None
        else match.group(),
        text,
    )


def apply_qt_settings(settings_path: Path) -> dict:
    """Set ``newReleaseCheckData.isEnabled`` false, creating the file if needed."""
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    data: dict
    if settings_path.is_file():
        raw = settings_path.read_text(encoding="utf-8-sig")
        data = json.loads(raw) if raw.strip() else {}
        if not isinstance(data, dict):
            data = {}
    else:
        data = {}

    current = data.get("newReleaseCheckData")
    merged = dict(NEW_RELEASE_CHECK)
    if isinstance(current, dict):
        merged.update(current)
    merged["isEnabled"] = False
    data["newReleaseCheckData"] = merged
    settings_path.write_text(json.dumps(data, indent=4) + "\n", encoding="utf-8")
    return data


def _set_updates_check_false(toml_text: str) -> str:
    """Set ``[updates] check = false`` in a Tauri config body, preserving the rest.

    Only the ``[updates]`` table is edited. Indented keys and trailing comments
    are kept; a missing ``check`` is inserted under the header.
    """
    searchable = _mask_toml_values(toml_text)
    header = _UPDATES_HEADER.search(searchable)
    if header:
        start = header.end()
        nxt = _NEXT_TABLE.search(searchable, start)
        end = nxt.start() if nxt else len(toml_text)
        body = searchable[start:end]
        check = _CHECK_IN_SECTION.search(body)
        if check:
            value_start = start + check.start(2)
            value_end = start + check.end(2)
            return toml_text[:value_start] + "false" + toml_text[value_end:]
        return toml_text[:start] + "\ncheck = false" + toml_text[start:]
    # Root inline and dotted keys belong to another table below its header.
    first_table = _NEXT_TABLE.search(searchable)
    root = searchable[: first_table.start()] if first_table else searchable
    inline = _UPDATES_INLINE.search(root)
    if inline:
        return _set_inline_updates_check_false(toml_text, inline)
    # Dotted keys (updates.check = true) define the table too.
    check = _CHECK_DOTTED.search(root)
    if check:
        return toml_text[: check.start(1)] + "false" + toml_text[check.end(1) :]
    dotted = _UPDATES_DOTTED.search(root)
    if dotted:
        at = dotted.start()
        return toml_text[:at] + "updates.check = false\n" + toml_text[at:]
    if toml_text and not toml_text.endswith("\n"):
        toml_text += "\n"
    return toml_text + "\n[updates]\ncheck = false\n"


def _inline_table_end(text: str, start: int) -> int:
    # The string/key alternatives consume quoted braces before the brace token.
    tokens = re.compile(_INLINE_TOKENS.pattern + r"|(?P<brace>[{}])")
    depth = 0
    for token in tokens.finditer(text, start):
        if token.group("brace") == "{":
            depth += 1
        elif token.group("brace") == "}":
            depth -= 1
            if depth == 0:
                return token.start()
    return -1


def _set_inline_updates_check_false(toml_text: str, match: re.Match) -> str:
    """Patch ``updates = { check = true }`` without defining the table twice."""
    brace = toml_text.find("{", match.start())
    close = _inline_table_end(toml_text, brace) if brace != -1 else -1
    if brace == -1 or close == -1:
        return toml_text  # unparsable shape; leave the file untouched
    inner = toml_text[brace + 1 : close]
    check = _CHECK_INLINE.search(_mask_inline_strings(inner))
    if check:
        value_start = brace + 1 + check.start(2)
        value_end = brace + 1 + check.end(2)
        return toml_text[:value_start] + "false" + toml_text[value_end:]
    if inner.strip():
        return toml_text[: brace + 1] + " check = false," + toml_text[brace + 1 :]
    return toml_text[: brace + 1] + " check = false " + toml_text[brace + 1 :]


TAURI_REL = Path("activitywatch") / "aw-tauri"
# Names aw-server-rust's folder migration leaves behind; they do not count as
# content (``is_marker_name`` in aw_server::dirs).
_MIGRATION_TAGS = (".migrating-", ".migrated-", ".pre-migration-")


def _has_entries(folder: Path) -> bool:
    try:
        return any(
            not any(tag in entry.name for tag in _MIGRATION_TAGS)
            for entry in folder.iterdir()
        )
    except OSError:
        return False


def choose_tauri_config_dir(local_root: Path, roaming_root: Path | None) -> Path:
    """Return the folder aw-tauri will read its config from.

    aw-tauri v0.14.0 kept it under Roaming ``%APPDATA%``; later versions use
    ``%LOCALAPPDATA%`` and move the old folder over at first start. The choice
    mirrors ``choose_module_dir`` in aw-server-rust for a folder without a
    database: the new folder wins if it has any content or the old one is
    empty. A marker written into an empty new folder would therefore make
    aw-tauri skip a user's existing Roaming config, so the opt-out goes where
    the config is.
    """
    target = local_root / TAURI_REL
    if roaming_root is None:
        return target
    misplaced = roaming_root / TAURI_REL
    if _has_entries(misplaced) and not _has_entries(target):
        return misplaced
    return target


def apply_tauri_opt_out(config_dir: Path) -> None:
    """Write the disable marker; patch config.toml only when it already exists."""
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / DISABLE_MARKER_NAME).write_bytes(b"true\n")
    config_path = config_dir / "config.toml"
    if config_path.is_file():
        # write_bytes keeps CRLF intact and works on Python 3.9, which the
        # repository still supports (Path.write_text(newline=...) is 3.10+).
        text = _set_updates_check_false(config_path.read_bytes().decode("utf-8-sig"))
        config_path.write_bytes(text.encode("utf-8"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--bundle",
        choices=("qt", "tauri"),
        required=True,
        help="Which Windows installer is running.",
    )
    parser.add_argument(
        "--localappdata",
        type=Path,
        help="Override %%LOCALAPPDATA%% (Qt settings.json, Tauri config folder).",
    )
    parser.add_argument(
        "--appdata",
        type=Path,
        help="Override %%APPDATA%% (where aw-tauri v0.14.0 kept its config).",
    )
    args = parser.parse_args(argv)

    if args.bundle == "qt":
        root = args.localappdata
        if root is None:
            raise SystemExit("--localappdata is required for --bundle qt")
        apply_qt_settings(root / QT_SETTINGS_REL)
    else:
        root = args.localappdata
        if root is None:
            raise SystemExit("--localappdata is required for --bundle tauri")
        apply_tauri_opt_out(choose_tauri_config_dir(root, args.appdata))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
