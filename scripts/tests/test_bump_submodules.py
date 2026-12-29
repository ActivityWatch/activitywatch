"""Tests for confirm() and same_webui() in scripts/bump-submodules.sh.

Without --yes, every commit/push step is gated on confirm(). An empty answer
means "yes" (Enter accepts), so end of input must not be read as an empty
answer: with stdin closed or not a terminal, the run would otherwise commit
and push to master with nobody confirming.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "bump-submodules.sh"


def _confirm_source() -> str:
    text = SCRIPT.read_text()
    match = re.search(r"^confirm\(\) \{\n.*?^\}\n", text, re.M | re.S)
    assert match, "confirm() not found in bump-submodules.sh"
    return match.group(0)


def run_confirm(stdin: str | None) -> subprocess.CompletedProcess[str]:
    script = (
        "set -euo pipefail\n"
        + _confirm_source()
        + "DRY=0 YES=0\n"
        + 'if confirm "push?"; then echo ACCEPTED; else echo SKIPPED; fi\n'
    )
    return subprocess.run(
        ["bash", "-c", script],
        input=stdin,
        stdin=subprocess.DEVNULL if stdin is None else None,
        capture_output=True,
        text=True,
        timeout=10,
    )


@pytest.mark.parametrize(
    ("answer", "expected"),
    [("\n", "ACCEPTED"), ("y\n", "ACCEPTED"), ("n\n", "SKIPPED")],
)
def test_interactive_answers(answer: str, expected: str) -> None:
    result = run_confirm(answer)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().endswith(expected)


def test_quit_aborts() -> None:
    result = run_confirm("q\n")
    assert result.returncode != 0
    assert "ACCEPTED" not in result.stdout


@pytest.mark.parametrize("stdin", [None, ""], ids=["devnull", "closed-pipe"])
def test_end_of_input_is_not_yes(stdin: str | None) -> None:
    result = run_confirm(stdin)
    assert "ACCEPTED" not in result.stdout
    assert result.returncode != 0


@pytest.mark.parametrize(
    ("answer", "committed", "exit_code", "edit"),
    [
        ("", False, 1, ""),
        ("q\n", False, 1, ""),
        ("n\n", False, 0, ""),
        ("\n", True, 1, ""),
        ("\n\n", True, 0, ""),
        ("\n", False, 1, "commit-failure"),
        ("q\n", False, 1, "worktree"),
        ("q\n", False, 1, "index"),
        ("n\n", False, 0, "worktree"),
        ("", False, 1, "index"),
    ],
    ids=[
        "eof",
        "quit",
        "decline",
        "push-eof",
        "accept",
        "commit-failure",
        "quit-edited",
        "quit-staged",
        "decline-edited",
        "eof-staged",
    ],
)
def test_relock_prompt_leaves_clean_tree(
    tmp_path: Path, answer: str, committed: bool, exit_code: int, edit: str
) -> None:
    """Exercise the real relock branch, including confirm's process-level exit."""
    tauri = tmp_path / "aw-tauri"
    lock = tauri / "src-tauri" / "Cargo.lock"
    lock.parent.mkdir(parents=True)
    lock.write_text("old lock\n")

    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", "-C", str(tauri), *args], text=True
        ).strip()

    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    git("config", "core.hooksPath", "/dev/null")
    git("config", "commit.gpgsign", "false")
    git("add", ".")
    git("commit", "-qm", "initial lock")
    before = git("rev-parse", "HEAD")
    text = SCRIPT.read_text()
    helpers = text.split(
        "# ---------------------------------------------------------------- helpers\n"
    )[1]
    helpers = helpers.split(
        "# ---------------------------------------------------------------- preflight"
    )[0]
    relock = text.split(
        "# ---------------------------------------------------------------- 3. Tauri Cargo pin"
    )[1]
    relock = relock.split("\nelse\n", 1)[1]
    relock = relock.split(
        "# ---------------------------------------------------------------- 4. bundle"
    )[0]
    relock = relock.rsplit("\nfi", 1)[0]
    edit_prompt = ""
    if edit in ("worktree", "index"):
        edit_prompt = (
            _confirm_source().replace("confirm()", "prompt_confirm()")
            + "confirm() { echo 'user edit' > \"$LOCK\"; "
            + ("git -C aw-tauri add src-tauri/Cargo.lock; " if edit == "index" else "")
            + 'prompt_confirm "$@"; }\n'
        )
    if edit == "commit-failure":
        edit_prompt = (
            'git() { if [ "${3:-}" = commit ]; then return 1; fi; command git "$@"; }\n'
        )
    result = subprocess.run(
        [
            "bash",
            "-c",
            "set -euo pipefail\n"
            + helpers
            + "DRY=0 YES=0 PUSH=1 SERVER_SHA=new\n"
            + "LOCK=aw-tauri/src-tauri/Cargo.lock\n"
            + "cargo() { echo 'aw-server-rust.git?branch=master#new' > Cargo.lock; }\n"
            # Do not push; the relock branch must clear cleanup before this prompt.
            + 'push_master() { confirm "push?"; }\n' + edit_prompt + relock,
        ],
        cwd=tmp_path,
        input=answer,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == exit_code, result.stderr
    if edit in ("worktree", "index"):
        assert lock.read_text() == "user edit\n"
        assert "changed" in result.stderr
        assert git("show", ":src-tauri/Cargo.lock") == (
            "user edit" if edit == "index" else "old lock"
        )
        assert git("rev-parse", "HEAD") == before
        return
    assert git("status", "--porcelain") == ""
    assert (git("rev-parse", "HEAD") != before) is committed
    assert lock.read_text() == (
        "aw-server-rust.git?branch=master#new\n" if committed else "old lock\n"
    )


OLD, NEW = "a" * 40, "b" * 40
SERVERS = ("aw-server", "aw-server-rust", "aw-tauri")


def _functions(*names: str) -> str:
    source = SCRIPT.read_text()
    found = [
        re.search(
            rf"^{name}\(\) \{{.*?(?:\}}$|^\}}$)", source, re.MULTILINE | re.DOTALL
        )
        for name in names
    ]
    assert all(found), f"not all of {names} found in bump-submodules.sh"
    return "\n".join(match.group(0) for match in found if match)


def _git(repo: Path, *args: str) -> None:
    # Nothing from the developer's own Git settings: no signing, no hooks.
    settings = [
        "user.name=Test",
        "user.email=test@example.com",
        "commit.gpgsign=false",
        "core.hooksPath=/dev/null",
    ]
    options = [part for setting in settings for part in ("-c", setting)]
    subprocess.run(
        ["git", "-C", str(repo), *options, *args], check=True, capture_output=True
    )


def _pin(repo: Path, path: str, commit: str) -> None:
    _git(repo, "update-index", "--add", "--cacheinfo", f"160000,{commit},{path}")
    _git(repo, "commit", "-m", f"pin {path}")


def _bundle(tmp_path: Path, moved: "tuple[str, ...]") -> Path:
    """A bundle that pins OLD everywhere; the checkouts in moved are at NEW."""
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    _git(bundle, "init")
    for name in SERVERS:
        (bundle / name).mkdir()
        _git(bundle / name, "init")
        _pin(bundle / name, "aw-webui", OLD)
        head = subprocess.check_output(
            ["git", "-C", str(bundle / name), "rev-parse", "HEAD"], text=True
        ).strip()
        _pin(bundle, name, head)
        if name in moved:
            _pin(bundle / name, "aw-webui", NEW)
    return bundle


@pytest.mark.parametrize(
    "moved, skip, lock_aligned, same",
    [
        ((), "", 1, True),
        (SERVERS, "", 1, True),
        # aw-tauri was left behind, as at 90e40d0
        (("aw-server", "aw-server-rust"), "", 1, False),
        # moved checkouts that are skipped keep their old pointer in the bundle
        (SERVERS, "aw-tauri", 1, False),
        (("aw-tauri",), "aw-tauri", 1, True),
        # an unaligned lock keeps aw-server-rust and aw-tauri, so aw-server is alone
        (SERVERS, "", 0, False),
        (("aw-server-rust", "aw-tauri"), "", 0, True),
    ],
)
def test_same_webui_judges_the_pointers_to_be_committed(
    tmp_path, moved, skip, lock_aligned, same
):
    functions = _functions(
        "in_skip", "held", "dirty", "target_sha", "pointer_to_commit", "same_webui"
    )
    result = subprocess.run(
        [
            "bash",
            "-c",
            f"set -euo pipefail\n{functions}\nif same_webui; then exit 0; else exit 9; fi",
        ],
        cwd=_bundle(tmp_path, moved),
        env={
            **os.environ,
            "SKIP": skip,
            "HELD": "",
            "DRY": "0",
            "LOCK_ALIGNED": str(lock_aligned),
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == (0 if same else 9), result.stdout + result.stderr


def _run_step_4(
    bundle: Path, *, skip: str = "", dry: int = 0, nested: str = ""
) -> "tuple[str, list[str]]":
    """Run step 4 up to its commit: its output, and the pointers it would commit."""
    text = SCRIPT.read_text()
    rule = "# " + "-" * 64 + " "
    helpers = text.split(f"{rule}helpers\n")[1].split(f"{rule}preflight")[0]
    step_4 = text.split(f"{rule}4. bundle")[1].split('if [ -z "$CHANGED" ]')[0]
    for name in SERVERS:
        if (bundle / name / ".git").exists():
            _git(bundle / name, "update-ref", "refs/remotes/origin/master", "HEAD")
    result = subprocess.run(
        [
            "bash",
            "-c",
            f"set -euo pipefail\nSKIP={skip} DRY={dry} YES=1 PUSH=1\n{helpers}\n"
            f"DRY_NESTED='{nested}' DIRECT='{' '.join(SERVERS)}'\n"
            "LOCK_ALIGNED=1 PAIR_FIXED=0 SERVER_SHA=none\n"
            'case ",$SKIP," in *,aw-tauri,*|*,aw-server-rust,*) PAIR_FIXED=1 ;; esac\n'
            "python3() { echo CHECKER RAN; }\n"
            f'{step_4}\necho "COMMIT:$CHANGED"',
        ],
        cwd=bundle,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    output, _, commit = result.stdout.rpartition("COMMIT:")
    return output, commit.split()


def test_a_skipped_aw_server_checkout_is_not_checked(tmp_path):
    # Its checkout has another aw-webui, but the bundle keeps the old pointer.
    bundle = _bundle(tmp_path, ("aw-server",))
    output, commit = _run_step_4(bundle, skip="aw-server")
    assert "CHECKER RAN" not in output
    assert commit == []


def test_the_checkouts_are_checked_when_nothing_is_skipped(tmp_path):
    output, commit = _run_step_4(_bundle(tmp_path, SERVERS))
    assert "CHECKER RAN" in output
    assert commit == list(SERVERS)


def test_an_aw_webui_checkout_left_behind_is_not_checked(tmp_path):
    # `--skip aw-tauri/aw-webui`: aw-tauri has the new pointer, its checkout does not.
    bundle = _bundle(tmp_path, SERVERS)
    webui = bundle / "aw-tauri" / "aw-webui"
    webui.mkdir()
    _git(webui, "init")
    _git(webui, "commit", "--allow-empty", "-m", "old")
    output, commit = _run_step_4(bundle, skip="aw-tauri/aw-webui")
    assert "CHECKER RAN" not in output
    assert commit == list(SERVERS)


@pytest.mark.parametrize("dry", [0, 1])
def test_dry_run_leaves_out_the_same_pointers(tmp_path, dry):
    bundle = _bundle(tmp_path, ("aw-server", "aw-server-rust"))
    _, commit = _run_step_4(bundle, skip="aw-tauri", dry=dry)
    assert commit == []


def test_dry_run_says_when_it_cannot_compare_yet(tmp_path):
    output, _ = _run_step_4(_bundle(tmp_path, ()), dry=1, nested=" aw-server")
    assert "after the nested bumps" in output


@pytest.mark.parametrize("dry", [0, 1])
@pytest.mark.parametrize(
    "webui, expected", [(OLD, ["aw-server-rust", "aw-tauri"]), (NEW, [])]
)
def test_a_skipped_aw_server_without_a_checkout(tmp_path, webui, expected, dry):
    # As in a fresh clone. The other two may move, but not to another aw-webui.
    bundle = _bundle(tmp_path, ())
    for name in ("aw-server-rust", "aw-tauri"):
        if webui != OLD:
            _pin(bundle / name, "aw-webui", webui)
        _git(bundle / name, "commit", "--allow-empty", "-m", "another change")
    (bundle / "aw-server").rename(tmp_path / "elsewhere")
    (bundle / "aw-server").mkdir()
    output, commit = _run_step_4(bundle, skip="aw-server", dry=dry)
    assert "aw-server: no checkout" in output
    assert "CHECKER RAN" not in output
    assert commit == expected
