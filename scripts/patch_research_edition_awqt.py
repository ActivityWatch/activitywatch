#!/usr/bin/env python3
"""Patch aw-qt's default config for Research Edition builds.

Two changes to the ``[aw-qt]`` section of aw_qt/config.py's default_config:

1. ``autostart_on_first_run`` false -> true, so participant machines register
   start-at-login on first launch (aw-qt#131) without any setup steps. The user
   can still disable it from the tray afterwards; aw-qt never re-enables once
   its marker is written.

2. ``autostart_modules`` starts ``aw-server-rust`` instead of the Python
   ``aw-server``. The Research Edition export sanitizer
   (``patch_research_edition_export.py``) exists only in aw-server-rust, so a
   participant whose aw-qt starts the Python server exports real hostnames and
   skips the raw-title/URL check. It also keeps the participant path working
   when a bundle ships without the Python server (v0.14.0b5-research Linux and
   Windows zips: aw-qt logged "Module aw-server not found" and both watchers
   crash-looped).

The ``[aw-qt-testing]`` section is left unchanged.

Run as part of the CI build for research edition:
    python3 scripts/patch_research_edition_awqt.py <path/to/aw_qt/config.py>

Fails closed if either default is absent or ambiguous: bump the aw-qt pin or
update this table rather than shipping a research build that silently loses
reboot-survival or runs the unsanitized server.
"""
import pathlib
import sys

SECTION = "[aw-qt]\n"
NEXT_SECTION = "\n[aw-qt-testing]"

# (old, new, what is lost if missing) -- each must occur exactly once in the
# [aw-qt] section.
PATCHES = [
    (
        "autostart_on_first_run = false",
        "autostart_on_first_run = true",
        "first-run autostart (aw-qt#131)",
    ),
    (
        'autostart_modules = ["aw-server", "aw-watcher-afk", "aw-watcher-window"]',
        'autostart_modules = ["aw-server-rust", "aw-watcher-afk", "aw-watcher-window"]',
        "the sanitized aw-server-rust export path",
    ),
]


def patch_text(text: str) -> str:
    """Return ``text`` with the [aw-qt] section patched; raise ValueError if not exact."""
    start = text.find(SECTION)
    if start == -1 or text.count(SECTION) != 1:
        raise ValueError(f"expected exactly one {SECTION.strip()!r} section")
    end = text.find(NEXT_SECTION, start)
    if end == -1:
        raise ValueError(f"expected {NEXT_SECTION.strip()!r} after {SECTION.strip()!r}")

    section = text[start:end]
    for old, new, lost in PATCHES:
        count = section.count(old)
        if count != 1:
            raise ValueError(
                f"{old!r} found {count} times in {SECTION.strip()!r}, expected 1; "
                f"refusing to build research edition without {lost}"
            )
        section = section.replace(old, new)
    return text[:start] + section + text[end:]


def main() -> int:
    if len(sys.argv) != 2:
        print(f"usage: {sys.argv[0]} <path/to/aw_qt/config.py>", file=sys.stderr)
        return 2

    path = pathlib.Path(sys.argv[1])
    try:
        text = path.read_text()
    except FileNotFoundError:
        print(f"ERROR: {path} not found - is the aw-qt submodule checked out?", file=sys.stderr)
        return 1

    try:
        patched = patch_text(text)
    except ValueError as err:
        print(f"ERROR: {path}: {err}", file=sys.stderr)
        return 1

    path.write_text(patched)
    for old, new, _ in PATCHES:
        print(f"Patched {path}: {old} -> {new} ([aw-qt] section)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
