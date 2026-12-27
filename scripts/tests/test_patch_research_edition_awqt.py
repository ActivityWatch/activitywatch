import importlib.util
from pathlib import Path

import pytest

try:
    import tomllib
except ModuleNotFoundError:  # Python < 3.11; the research-checks job installs tomli
    tomllib = pytest.importorskip("tomli")


SCRIPT = Path(__file__).parents[1] / "patch_research_edition_awqt.py"
SPEC = importlib.util.spec_from_file_location("patch_research_edition_awqt", SCRIPT)
assert SPEC and SPEC.loader
patcher = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(patcher)

# aw_qt/config.py default_config at the aw-qt pin c31456c.
DEFAULT_CONFIG = """
[aw-qt]
autostart_modules = ["aw-server", "aw-watcher-afk", "aw-watcher-window"]
# Enable OS-level start-at-login on first launch (Research Edition builds
# flip this to true; the user can still disable it from the tray afterwards).
autostart_on_first_run = false

[aw-qt-testing]
autostart_modules = ["aw-server", "aw-watcher-afk", "aw-watcher-window"]
autostart_on_first_run = false
""".strip()


def test_patches_only_the_aw_qt_section():
    config = tomllib.loads(patcher.patch_text(DEFAULT_CONFIG))

    assert config["aw-qt"] == {
        "autostart_modules": ["aw-server-rust", "aw-watcher-afk", "aw-watcher-window"],
        "autostart_on_first_run": True,
    }
    assert config["aw-qt-testing"] == {
        "autostart_modules": ["aw-server", "aw-watcher-afk", "aw-watcher-window"],
        "autostart_on_first_run": False,
    }


@pytest.mark.parametrize(
    "old, new, lost",
    [
        ('["aw-server", "aw-watcher-afk"', '["aw-other", "aw-watcher-afk"', "aw-server-rust export path"),
        ("autostart_on_first_run = false\n\n", "\n", "first-run autostart"),
    ],
)
def test_missing_default_fails_closed(old, new, lost):
    drifted = DEFAULT_CONFIG.replace(old, new, 1)
    assert drifted != DEFAULT_CONFIG
    with pytest.raises(ValueError, match=lost):
        patcher.patch_text(drifted)


def test_cli_patches_file_once(tmp_path, monkeypatch, capsys):
    path = tmp_path / "config.py"
    path.write_text(f'default_config = """\n{DEFAULT_CONFIG}\n""".strip()\n')
    monkeypatch.setattr("sys.argv", ["patch", str(path)])

    assert patcher.main() == 0
    assert '["aw-server-rust", "aw-watcher-afk"' in path.read_text()
    # A second run finds no unpatched defaults and refuses.
    assert patcher.main() == 1
    assert "refusing to build research edition" in capsys.readouterr().err


def test_awqt_patch_runs_after_the_module_tests_in_every_leg():
    """aw-qt's own tests assert the ordinary defaults (autostart_modules starts
    "aw-server"). Patching before `make test` made them fail on the research
    leg (master run 52064935604, after the aw-qt bump started running them)."""
    yaml = pytest.importorskip("yaml")
    workflow = yaml.safe_load(
        (SCRIPT.parents[1] / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    )
    checked = 0
    for name, job in workflow["jobs"].items():
        steps = job.get("steps", [])
        patch = [
            i for i, s in enumerate(steps)
            if "patch_research_edition_awqt.py aw-qt/aw_qt/config.py" in s.get("run", "")
        ]
        if not patch:
            continue
        tests = [i for i, s in enumerate(steps) if s.get("name") == "Run tests"]
        assert len(patch) == 1, name
        assert tests, f"{name}: no `Run tests` step found"
        assert patch[0] > max(tests), f"{name}: aw-qt patch runs before the module tests"
        checked += 1
    assert checked == 2, "expected the Qt and manylinux jobs to patch aw-qt"
