import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import patch_research_edition_awatcher as patcher  # noqa: E402

LIB = "extern crate log;\n\n" + patcher.LIB_NEEDLE + "mod watchers;\n"
REPORT = "fn f() {\n" + patcher.REPORT_NEEDLE + "}\n"
WINDOW_FILTER = 'BROWSER_APPS = frozenset({"firefox", "Google Chrome".lower()})\n'
LIVE_FILES = (
    patcher.WINDOW_FILTER,
    f"{patcher.SOURCES}/lib.rs",
    f"{patcher.SOURCES}/report_client.rs",
)


def write_tree(root, lib=LIB, report=REPORT, window='BROWSER_APPS = frozenset({"firefox", "zen"})\n'):
    for name, text in zip(LIVE_FILES, (window, lib, report)):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def read_tree(root):
    return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_patches_both_sources_and_adds_the_module(tmp_path):
    write_tree(tmp_path)

    assert patcher.main([str(tmp_path)]) == 0

    sources = tmp_path / patcher.SOURCES
    assert "mod research_filter;\n" in (sources / "lib.rs").read_text()
    report = (sources / "report_client.rs").read_text()
    assert "study_title(" in report
    assert "Value::String(inserted_title)" not in report
    assert "in extra" not in report
    module = (sources / patcher.MODULE).read_text()
    assert '    "firefox",\n' in module and '    "zen",\n' in module
    assert '("svtplay.se", "Video Streaming")' in module


@pytest.mark.parametrize(
    "broken",
    [
        {"lib": "mod watchers;\n"},
        {"report": REPORT + patcher.REPORT_NEEDLE},
        {"report": REPORT.replace("inserted_title", "renamed")},
        {"window": "BROWSER_APPS = load_browsers()\n"},
        {"window": "BROWSER_APPS = frozenset(set())\n"},
        {"window": WINDOW_FILTER},
    ],
)
def test_drift_aborts_without_writing_anything(tmp_path, broken):
    write_tree(tmp_path, **broken)
    before = read_tree(tmp_path)

    assert patcher.main([str(tmp_path)]) == 1

    assert read_tree(tmp_path) == before


def test_refuses_to_patch_twice(tmp_path):
    write_tree(tmp_path)
    assert patcher.main([str(tmp_path)]) == 0
    before = read_tree(tmp_path)

    assert patcher.main([str(tmp_path)]) == 1

    assert read_tree(tmp_path) == before


def test_category_map_keeps_the_first_of_duplicate_patterns():
    module = patcher.render_module(["firefox"])
    for pattern in {p.lower() for p, _ in patcher.config_patcher.CATEGORY_MAP}:
        first = next(c for p, c in patcher.config_patcher.CATEGORY_MAP if p.lower() == pattern)
        assert module.count(f'    ("{pattern}", ') == 1
        assert f'    ("{pattern}", "{first}"),' in module


def test_live_tree_is_patchable(tmp_path):
    if not all((ROOT / name).is_file() for name in LIVE_FILES):
        pytest.skip("submodules not checked out")
    for name in LIVE_FILES:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, tmp_path / name)

    assert patcher.main([str(tmp_path)]) == 0

    browsers = patcher.browser_apps((ROOT / patcher.WINDOW_FILTER).read_text(encoding="utf-8"))
    assert "firefox" in browsers and "google-chrome" in browsers


def test_release_workflow_patches_awatcher_in_every_build_job():
    workflow = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    command = "python3 scripts/patch_research_edition_awatcher.py\n"
    assert workflow.count(command) == 3
    for job in ("name: Build Qt artifacts (", "name: Build Tauri artifacts ("):
        steps = workflow[workflow.index(job) :]
        assert steps.index(command) < steps.index("      - name: Build\n")
