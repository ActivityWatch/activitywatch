"""Execute the macOS spec with recording PyInstaller stand-ins, no build tools."""

import runpy
import struct
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

SPEC = Path(__file__).parents[2] / "aw.spec"


def _run_spec(tmp_path, monkeypatch, *, research, rust):
    monkeypatch.chdir(tmp_path)
    # Other spec tests may have imported the helper from their own cwd.
    # Exercise its discovery from this unrelated build directory independently.
    monkeypatch.delitem(sys.modules, "bundle_version", raising=False)
    monkeypatch.setattr(sys, "path", [p for p in sys.path if not p.endswith("scripts/package")])
    monkeypatch.setenv("AW_RESEARCH_EDITION", "true" if research else "false")
    monkeypatch.setenv("APPLE_PERSONALID", "")
    for name in (
        "aw-qt",
        "aw-server",
        "aw-watcher-afk",
        "aw-watcher-window",
        "aw-watcher-input",
    ):
        entry = tmp_path / name / name.replace("-", "_") / "__main__.py"
        entry.parent.mkdir(parents=True)
        entry.touch()
    if rust:
        for name in ("aw-server-rust", "aw-sync"):
            binary = tmp_path / "aw-server-rust/target/package" / name
            binary.parent.mkdir(parents=True, exist_ok=True)
            binary.touch()

    # A Qt that was built for macOS 14.4
    qt_core = tmp_path / "PyQt6/Qt6/lib/QtCore.framework/Versions/A/QtCore"
    qt_core.parent.mkdir(parents=True)
    qt_core.write_bytes(
        struct.pack("<8I", 0xFEEDFACF, 0x0100000C, 0, 6, 1, 24, 0, 0)
        + struct.pack("<6I", 0x32, 24, 1, 0x000E0400, 0x001A0000, 0)
    )

    for name in ("aw_core", "flask_restx", "PyInstaller", "PyInstaller.utils", "PyQt6"):
        module = types.ModuleType(name)
        module.__file__ = str(tmp_path / name / "__init__.py")
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr("platform.system", lambda: "Darwin")
    monkeypatch.setattr(
        "subprocess.run", lambda *a, **kw: SimpleNamespace(stdout="v0.14.0\n")
    )
    monkeypatch.setattr(
        sys.modules["PyInstaller.utils"],
        "osx",
        SimpleNamespace(sign_binary=lambda *a: None),
        raising=False,
    )

    calls = SimpleNamespace(analyses=[], merges=[], collections=[], bundles=[], info={})

    def analysis(scripts, **kwargs):
        result = SimpleNamespace(
            pure=[],
            zipped_data=[],
            scripts=scripts,
            binaries=kwargs["binaries"],
            zipfiles=[],
            datas=kwargs["datas"],
        )
        calls.analyses.append((scripts, kwargs))
        return result

    def collect(*args, **kwargs):
        result = SimpleNamespace(name=kwargs["name"])
        calls.collections.append(result)
        return result

    def bundle(*args, **kwargs):
        calls.bundles.append(args)
        calls.info.update(kwargs["info_plist"])
        return SimpleNamespace(name=kwargs["name"])

    runpy.run_path(
        str(SPEC),
        init_globals={
            "Analysis": analysis,
            "PYZ": lambda *a, **kw: object(),
            "EXE": lambda *a, **kw: object(),
            "COLLECT": collect,
            "MERGE": lambda *a: calls.merges.extend(a),
            "BUNDLE": bundle,
        },
    )
    return calls


@pytest.mark.parametrize("research", [False, True])
def test_mac_bundle_server_selection(tmp_path, monkeypatch, research):
    calls = _run_spec(tmp_path, monkeypatch, research=research, rust=True)
    analysis_names = {Path(scripts[0]).parent.name for scripts, _ in calls.analyses}
    assert ("aw_server" in analysis_names) is (not research)
    assert ("aw-server" in {item[1] for item in calls.merges}) is (not research)
    assert ("aw-server" in {item.name for item in calls.collections}) is (not research)
    assert ("aw-server" in {item.name for item in calls.bundles[0]}) is (not research)
    assert calls.info["LSMinimumSystemVersion"] == "14.4"
    qt = next(
        kwargs
        for scripts, kwargs in calls.analyses
        if Path(scripts[0]).parent.name == "aw_qt"
    )
    assert {str(path) for path, _ in qt["binaries"]} == {
        "aw-server-rust/target/package/aw-server-rust",
        "aw-server-rust/target/package/aw-sync",
    }


def test_research_mac_bundle_requires_rust(tmp_path, monkeypatch):
    with pytest.raises(
        SystemExit, match="Research Edition needs the aw-server-rust binary"
    ):
        _run_spec(tmp_path, monkeypatch, research=True, rust=False)


def test_standard_mac_bundle_still_allows_missing_rust(tmp_path, monkeypatch):
    calls = _run_spec(tmp_path, monkeypatch, research=False, rust=False)
    assert "aw-server" in {item.name for item in calls.bundles[0]}
