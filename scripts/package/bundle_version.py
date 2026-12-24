"""Version helpers for the macOS PyInstaller bundle (aw.spec).

Fixes #1575 items 1-2: aw.spec used a bare `git describe --tags --abbrev=0` with stderr
merged into stdout, so the bundle version could be a research tag or git's error text, and
CFBundleVersion could be non-numeric (Apple requires 1-3 dot-separated integers).
"""

import re
import struct
import subprocess
from pathlib import Path

GETVERSION = Path(__file__).resolve().parent / "getversion.sh"


def release_version(cwd=None) -> str:
    """Version as reported by getversion.sh (the single source of truth), without 'v'."""
    out = subprocess.run(
        ["bash", str(GETVERSION), "--strip-v"],
        cwd=cwd,
        stdout=subprocess.PIPE,
        text=True,
        check=True,  # never fall back to git's error text
    ).stdout.strip()
    if not out:
        raise RuntimeError("getversion.sh returned an empty version")
    # Match AW_VERSION and release artifact names: edition is not part of the version.
    return out.removesuffix("-research")


def cf_bundle_version(version: str) -> str:
    """CFBundleVersion: 1-3 dot-separated integers (e.g. '0.14.0b5.dev-abc' -> '0.14.0')."""
    match = re.match(r"\d+(?:\.\d+){0,2}", version.lstrip("v"))
    if not match:
        raise ValueError(f"Cannot derive a numeric CFBundleVersion from {version!r}")
    return match.group(0)


def oldest_macos(library) -> str:
    """The oldest macOS a library runs on, as its own header says (e.g. '14.4').

    Qt ends the program at once on an older one. With the same number as
    LSMinimumSystemVersion, macOS tells the user what is wrong instead.
    """
    data = Path(library).read_bytes()
    start = 0
    if data[:4] == b"\xca\xfe\xba\xbe":  # several architectures in one file: take the first
        start = struct.unpack_from(">I", data, 16)[0]
    magic, _, _, _, commands = struct.unpack_from("<5I", data, start)
    if magic != 0xFEEDFACF:
        raise ValueError(f"{library} is not a 64-bit Mach-O file")
    position = start + 32
    for _ in range(commands):
        command, size = struct.unpack_from("<2I", data, position)
        if command in (0x32, 0x24):  # LC_BUILD_VERSION, or LC_VERSION_MIN_MACOSX of older tools
            version = struct.unpack_from("<I", data, position + (12 if command == 0x32 else 8))[0]
            return f"{version >> 16}.{version >> 8 & 0xFF}"
        position += size
    raise ValueError(f"{library} doesn't say which macOS it needs")
