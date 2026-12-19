"""Version helpers for the macOS PyInstaller bundle (aw.spec).

Fixes #1575 items 1-2: aw.spec used a bare `git describe --tags --abbrev=0` with stderr
merged into stdout, so the bundle version could be a research tag or git's error text, and
CFBundleVersion could be non-numeric (Apple requires 1-3 dot-separated integers).
"""

import re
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


if __name__ == "__main__":
    import sys

    if len(sys.argv) != 2:
        sys.exit(f"Usage: {sys.argv[0]} <version>")
    print(cf_bundle_version(sys.argv[1]))
