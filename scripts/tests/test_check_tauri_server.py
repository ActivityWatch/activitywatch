import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest


SCRIPT = Path(__file__).parents[1] / "check_tauri_server.py"
SPEC = importlib.util.spec_from_file_location("check_tauri_server", SCRIPT)
assert SPEC and SPEC.loader
checker = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(checker)

major_minor = checker.major_minor
read_locked_server = checker.read_locked_server
read_package_version = checker.read_package_version
validation_errors = checker.validation_errors
is_git_checkout = checker.is_git_checkout
initialize_submodule = checker.initialize_submodule
sync_submodule = checker.sync_submodule
read_webui_revision = checker.read_webui_revision
webui_errors = checker.webui_errors


REVISION = "a" * 40


def test_major_minor_accepts_beta_release():
    assert major_minor("0.14.0b5") == "0.14"


def test_read_package_version(tmp_path: Path):
    cargo_toml = tmp_path / "Cargo.toml"
    cargo_toml.write_text(
        '[workspace]\n\n[package]\nname = "aw-server"\nversion = "0.14.0"\n'
    )

    assert read_package_version(cargo_toml) == "0.14.0"


def test_read_locked_server(tmp_path: Path):
    cargo_lock = tmp_path / "Cargo.lock"
    cargo_lock.write_text(
        '[[package]]\nname = "other"\nversion = "1.0.0"\n\n'
        '[[package]]\nname = "aw-server"\nversion = "0.14.0"\n'
        'source = "git+https://github.com/ActivityWatch/aw-server-rust.git?branch=master#'
        f'{REVISION}"\n'
    )

    assert read_locked_server(cargo_lock) == ("0.14.0", REVISION)


def test_valid_when_release_line_and_revisions_match():
    assert validation_errors("0.14.0b5", "0.14.0", REVISION, "0.14.0", REVISION) == []


def test_rejects_old_tauri_release_line():
    errors = validation_errors("0.14.0b5", "0.14.0", REVISION, "0.13.1", REVISION)

    assert errors == [
        "Tauri locks aw-server 0.13.1, which does not match release line 0.14"
    ]


def test_rejects_different_revision_even_on_same_release_line():
    errors = validation_errors("0.14.0b5", "0.14.0", REVISION, "0.14.0", "b" * 40)

    assert errors == [
        "Tauri locks aw-server-rust bbbbbbbbbbbb, but the release submodule is aaaaaaaaaaaa"
    ]


def test_rejects_invalid_version():
    with pytest.raises(ValueError, match="invalid version"):
        major_minor("dev")


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def make_git_repo(path: Path) -> tuple[str, str]:
    path.mkdir()
    subprocess.run(["git", "-C", str(path), "init"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(path), "config", "user.email", "test@example.com"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(path), "config", "user.name", "Test"], check=True
    )
    # Nothing from the developer's own Git settings: no signing, no hooks.
    for setting, value in (("commit.gpgsign", "false"), ("core.hooksPath", "/dev/null")):
        subprocess.run(["git", "-C", str(path), "config", setting, value], check=True)
    tracked = path / "tracked.txt"
    tracked.write_text("first\n")
    subprocess.run(["git", "-C", str(path), "add", "tracked.txt"], check=True)
    subprocess.run(
        ["git", "-C", str(path), "commit", "-m", "first"],
        check=True,
        capture_output=True,
    )
    first = git(path, "rev-parse", "HEAD")
    tracked.write_text("second\n")
    subprocess.run(
        ["git", "-C", str(path), "commit", "-am", "second"],
        check=True,
        capture_output=True,
    )
    return first, git(path, "rev-parse", "HEAD")


def test_sync_submodule_checks_out_locked_revision(tmp_path: Path):
    repo = tmp_path / "aw-server-rust"
    first, second = make_git_repo(repo)
    assert git(repo, "rev-parse", "HEAD") == second

    assert sync_submodule(repo, first)
    assert git(repo, "rev-parse", "HEAD") == first
    assert not sync_submodule(repo, first)


def test_sync_submodule_refuses_dirty_checkout(tmp_path: Path):
    repo = tmp_path / "aw-server-rust"
    _, current = make_git_repo(repo)
    (repo / "tracked.txt").write_text("dirty\n")

    with pytest.raises(ValueError, match="refusing to replace dirty"):
        sync_submodule(repo, current)


def test_sync_submodule_rejects_uninitialized_nested_directory(tmp_path: Path):
    parent = tmp_path / "activitywatch"
    _, _ = make_git_repo(parent)
    server = parent / "aw-server-rust"
    server.mkdir()

    with pytest.raises(ValueError, match="not initialized as a Git submodule"):
        sync_submodule(server, REVISION)


def test_is_git_checkout_requires_the_exact_repository_root(tmp_path: Path):
    repo = tmp_path / "activitywatch"
    _, _ = make_git_repo(repo)
    nested = repo / "aw-server-rust"
    nested.mkdir()

    assert is_git_checkout(repo)
    assert not is_git_checkout(nested)


def test_initialize_submodule_rejects_unrelated_checkout(tmp_path: Path):
    parent = tmp_path / "activitywatch"
    _, _ = make_git_repo(parent)
    unrelated = parent / "aw-server-rust"
    _, _ = make_git_repo(unrelated)

    with pytest.raises(ValueError, match="refusing unmanaged Git checkout"):
        initialize_submodule(parent, "aw-server-rust")


def test_initialize_submodule_rejects_old_form_checkout_with_migration_hint(
    tmp_path: Path,
):
    parent = tmp_path / "activitywatch"
    _, _ = make_git_repo(parent)
    server = parent / "aw-server-rust"
    _, _ = make_git_repo(server)
    url = "https://github.com/ActivityWatch/aw-server-rust.git"
    subprocess.run(
        ["git", "-C", str(server), "remote", "add", "origin", url], check=True
    )
    (parent / ".gitmodules").write_text(
        f'[submodule "aw-server-rust"]\n'
        "\tpath = aw-server-rust\n"
        f"\turl = {url}\n"
    )

    with pytest.raises(ValueError, match="git submodule absorbgitdirs aw-server-rust"):
        initialize_submodule(parent, "aw-server-rust")


def add_webui(parent: Path, revision: str) -> None:
    """Commit an aw-webui pointer in parent without checking the submodule out."""
    git(parent, "update-index", "--add", "--cacheinfo", f"160000,{revision},aw-webui")
    git(parent, "commit", "-m", "add aw-webui")
    (parent / "aw-webui").mkdir()


def test_webui_revision_is_the_pointer_without_a_checkout(tmp_path: Path):
    parent = tmp_path / "aw-tauri"
    make_git_repo(parent)
    add_webui(parent, REVISION)

    assert read_webui_revision(parent) == REVISION


def test_webui_revision_is_the_checkout_when_there_is_one(tmp_path: Path):
    # A nightly moves the checkout and leaves the committed pointer behind.
    parent = tmp_path / "aw-tauri"
    make_git_repo(parent)
    add_webui(parent, REVISION)
    (parent / "aw-webui").rmdir()
    _, checked_out = make_git_repo(parent / "aw-webui")

    assert read_webui_revision(parent) == checked_out


def test_webui_revision_rejects_an_uninitialized_parent(tmp_path: Path):
    bundle = tmp_path / "activitywatch"
    make_git_repo(bundle)
    (bundle / "aw-server").mkdir()

    with pytest.raises(ValueError, match="aw-server is not initialized"):
        read_webui_revision(bundle / "aw-server")


def make_bundle(tmp_path: Path, tauri_webui: str) -> Path:
    bundle = tmp_path / "activitywatch"
    make_git_repo(bundle)
    server_rust = bundle / "aw-server-rust"
    make_git_repo(server_rust)
    (server_rust / "aw-server").mkdir()
    (server_rust / "aw-server/Cargo.toml").write_text(
        '[package]\nname = "aw-server"\nversion = "0.14.0"\n'
    )
    add_webui(server_rust, REVISION)
    make_git_repo(bundle / "aw-server")
    add_webui(bundle / "aw-server", REVISION)
    tauri = bundle / "aw-tauri"
    make_git_repo(tauri)
    add_webui(tauri, tauri_webui)
    (tauri / "src-tauri").mkdir()
    (tauri / "src-tauri/Cargo.lock").write_text(
        '[[package]]\nname = "aw-server"\nversion = "0.14.0"\n'
        'source = "git+https://github.com/ActivityWatch/aw-server-rust.git?branch=master#'
        f'{git(server_rust, "rev-parse", "HEAD")}"\n'
    )
    return bundle


def run_check(bundle: Path) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(
        [sys.executable, str(SCRIPT), "0.14.7", "--repo-root", str(bundle)],
        capture_output=True,
        text=True,
    )


def test_check_passes_with_one_webui(tmp_path: Path):
    result = run_check(make_bundle(tmp_path, tauri_webui=REVISION))

    assert result.returncode == 0, result.stderr


def test_check_fails_and_names_all_three_when_tauri_has_an_older_webui(tmp_path: Path):
    result = run_check(make_bundle(tmp_path, tauri_webui="b" * 40))

    assert result.returncode == 1
    assert (
        "aw-server has aaaaaaaaaaaa, aw-server-rust has aaaaaaaaaaaa, "
        "aw-tauri has bbbbbbbbbbbb"
    ) in result.stderr


@pytest.mark.parametrize("odd_one", checker.WEBUI_PARENTS)
def test_webui_errors_whichever_is_different(odd_one: str):
    revisions = {name: REVISION for name in checker.WEBUI_PARENTS}
    assert webui_errors(revisions) == []

    revisions[odd_one] = "b" * 40
    assert len(webui_errors(revisions)) == 1


def test_sync_takes_any_existing_checkout_of_aw_server(tmp_path: Path, monkeypatch):
    # aw-server is only read, so a clone of one's own there must not stop the sync.
    bundle = make_bundle(tmp_path, tauri_webui=REVISION)
    initialized = []
    monkeypatch.setattr(
        checker, "initialize_submodule", lambda root, name: initialized.append(name)
    )
    monkeypatch.setattr(
        sys, "argv", ["check_tauri_server.py", "--sync", "--repo-root", str(bundle)]
    )

    assert checker.main() == 0
    assert initialized == ["aw-tauri", "aw-server-rust"]
