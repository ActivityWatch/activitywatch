#!/usr/bin/env python3
"""Persist an installer opt-out of automatic GitHub update checks.

The Windows Inno installer runs the PowerShell sibling of this script. This
module is the tested spec for the same file shapes:

- Qt bundle: ``%LOCALAPPDATA%\\activitywatch\\aw-server\\settings.json``
  (``newReleaseCheckData.isEnabled = false``). Missing files are created;
  existing files keep every other key.
- Tauri bundle: marker
  ``%APPDATA%\\activitywatch\\aw-tauri\\disable-update-check``. If
  ``config.toml`` already exists, ``[updates] check`` is set to false
  without rewriting the rest of the file. A missing config is left missing
  so aw-tauri can still write its first-run defaults; the marker is what
  disables the check on that first run (ActivityWatch/aw-tauri#314 plus the
  installer marker).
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

_UPDATES_HEADER = re.compile(
    r"(?im)^[ \t]*\[[ \t]*updates[ \t]*\][ \t]*(?:#[^\r\n]*)?\r?$"
)
_UPDATES_INLINE = re.compile(r"(?im)^[ \t]*updates[ \t]*=[ \t]*\{")
_CHECK_IN_SECTION = re.compile(r"(?im)^([ \t]*check\s*=\s*)(true|false)\b")
_CHECK_INLINE = re.compile(r"\b(check[ \t]*=[ \t]*)(true|false)\b")
_NEXT_TABLE = re.compile(r"(?im)^[ \t]*\[\[?[ \t]*[A-Za-z0-9_.-]+[ \t]*\]")


def apply_qt_settings(settings_path: Path) -> dict:
    """Set ``newReleaseCheckData.isEnabled`` false, creating the file if needed."""
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    data: dict
    if settings_path.is_file():
        raw = settings_path.read_text(encoding="utf-8")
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
    header = _UPDATES_HEADER.search(toml_text)
    if header:
        start = header.end()
        nxt = _NEXT_TABLE.search(toml_text, start)
        end = nxt.start() if nxt else len(toml_text)
        body = toml_text[start:end]
        check = _CHECK_IN_SECTION.search(body)
        if check:
            value_start = start + check.start(2)
            value_end = start + check.end(2)
            return toml_text[:value_start] + "false" + toml_text[value_end:]
        return toml_text[:start] + "\ncheck = false" + toml_text[start:]
    inline = _UPDATES_INLINE.search(toml_text)
    if inline:
        return _set_inline_updates_check_false(toml_text, inline)
    if toml_text and not toml_text.endswith("\n"):
        toml_text += "\n"
    return toml_text + "\n[updates]\ncheck = false\n"


def _set_inline_updates_check_false(toml_text: str, match: re.Match) -> str:
    """Patch ``updates = { check = true }`` without defining the table twice."""
    brace = toml_text.find("{", match.start())
    close = toml_text.find("}", brace + 1) if brace != -1 else -1
    if brace == -1 or close == -1:
        return toml_text  # unparsable shape; leave the file untouched
    inner = toml_text[brace + 1 : close]
    check = _CHECK_INLINE.search(inner)
    if check:
        value_start = brace + 1 + check.start(2)
        value_end = brace + 1 + check.end(2)
        return toml_text[:value_start] + "false" + toml_text[value_end:]
    if inner.strip():
        return toml_text[: brace + 1] + " check = false," + toml_text[brace + 1 :]
    return toml_text[: brace + 1] + " check = false " + toml_text[brace + 1 :]


def apply_tauri_opt_out(config_dir: Path) -> None:
    """Write the disable marker; patch config.toml only when it already exists."""
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / DISABLE_MARKER_NAME).write_text("true\n", encoding="utf-8")
    config_path = config_dir / "config.toml"
    if config_path.is_file():
        # write_bytes keeps CRLF intact and works on Python 3.9, which the
        # repository still supports (Path.write_text(newline=...) is 3.10+).
        text = _set_updates_check_false(config_path.read_bytes().decode("utf-8"))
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
        help="Override %%LOCALAPPDATA%% (Qt settings.json parent root).",
    )
    parser.add_argument(
        "--appdata",
        type=Path,
        help="Override %%APPDATA%% (Tauri config dir parent root).",
    )
    args = parser.parse_args(argv)

    if args.bundle == "qt":
        root = args.localappdata
        if root is None:
            raise SystemExit("--localappdata is required for --bundle qt")
        apply_qt_settings(root / QT_SETTINGS_REL)
    else:
        root = args.appdata
        if root is None:
            raise SystemExit("--appdata is required for --bundle tauri")
        apply_tauri_opt_out(root / "activitywatch" / "aw-tauri")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
