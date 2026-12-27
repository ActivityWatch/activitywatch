"""Exercise the manylinux compatibility-library packaging step."""

import subprocess
from pathlib import Path


SCRIPT = Path(__file__).parents[1] / "package" / "bundle-libcrypt.sh"


def test_copies_into_every_python_runtime_not_rust_modules(tmp_path):
    source = tmp_path / "libcrypt-real.so"
    source.write_bytes(b"compatibility library")
    link = tmp_path / "libcrypt.so.1"
    link.symlink_to(source)
    bundle = tmp_path / "bundle"
    for module, python in [
        (".", "libpython3.9.so.1.0"),
        ("aw-server", "libpython3.9.so.1.0"),
        ("aw-watcher-afk", "libpython3.9.so"),
        ("aw-watcher-window", "libpython3.9.so"),
        ("aw-watcher-input", "libpython3.9.so.1.0"),
    ]:
        runtime = bundle / module
        runtime.mkdir(parents=True, exist_ok=True)
        (runtime / python).touch()
    (bundle / "aw-server-rust").mkdir()
    result = subprocess.run(
        ["bash", str(SCRIPT), str(link), str(bundle)], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    for runtime in [bundle, *bundle.glob("aw-*")]:
        destination = runtime / "libcrypt.so.1"
        if runtime.name == "aw-server-rust":
            assert not destination.exists()
        else:
            assert destination.read_bytes() == source.read_bytes()
            assert not destination.is_symlink()


def test_missing_source_fails(tmp_path):
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "libpython3.9.so.1.0").touch()
    result = subprocess.run(
        ["bash", str(SCRIPT), str(tmp_path / "missing"), str(bundle)],
        capture_output=True,
    )
    assert result.returncode != 0


def test_missing_runtimes_fails(tmp_path):
    source = tmp_path / "libcrypt.so.1"
    source.write_bytes(b"library")
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    result = subprocess.run(
        ["bash", str(SCRIPT), str(source), str(bundle)], capture_output=True
    )
    assert result.returncode != 0


def test_make_package_opt_in_precedes_archive_and_default_is_unchanged():
    root = SCRIPT.parents[2]
    command = [
        "make",
        "--dry-run",
        "package",
        "SUBMODULES=",
        "PACKAGEABLES=",
        "SKIP_SERVER_RUST=true",
        "OS=Linux",
        "TAURI_BUILD=false",
        "AW_RESEARCH_EDITION=false",
        "AW_EXTRAS=false",
        "BUNDLE_LIBCRYPT=",
    ]
    default = subprocess.run(
        command, cwd=root, capture_output=True, text=True, check=True
    )
    enabled = subprocess.run(
        [*command, "BUNDLE_LIBCRYPT=/usr/lib64/libcrypt.so.1"],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    )
    step = 'bash scripts/package/bundle-libcrypt.sh "/usr/lib64/libcrypt.so.1" dist/activitywatch'
    assert "bundle-libcrypt.sh" not in default.stdout
    assert step in enabled.stdout
    assert enabled.stdout.index(step) < enabled.stdout.index(
        "bash scripts/package/package-all.sh"
    )


def test_real_make_package_puts_compat_library_in_archive(tmp_path):
    import os
    import shutil
    import zipfile

    root = SCRIPT.parents[2]
    shutil.copy(root / "Makefile", tmp_path)
    shutil.copytree(root / "scripts/package", tmp_path / "scripts/package")
    module = tmp_path / "aw-qt"
    module.mkdir()
    (module / "Makefile").write_text(
        "package:\n\tmkdir -p dist/aw-qt\n\ttouch dist/aw-qt/libpython3.9.so.1.0\n"
    )
    source = tmp_path / "libcrypt.so.1"
    source.write_bytes(b"library fixture")
    command = [
        "make",
        "package",
        "SUBMODULES=aw-qt",
        "SKIP_SERVER_RUST=true",
        "OS=Linux",
        "TAURI_BUILD=false",
        "AW_RESEARCH_EDITION=false",
        "AW_EXTRAS=false",
        "BUNDLE_LIBCRYPT=",
    ]
    for enabled in (False, True):
        result = subprocess.run(
            [*command, *([f"BUNDLE_LIBCRYPT={source}"] if enabled else [])],
            cwd=tmp_path,
            env={**os.environ, "GITHUB_REF_NAME": "v0.14.5"},
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        archive = next((tmp_path / "dist").glob("*.zip"))
        with zipfile.ZipFile(archive) as zip_file:
            path = "activitywatch/libcrypt.so.1"
            assert (path in zip_file.namelist()) == enabled
            if enabled:
                assert zip_file.read(path) == source.read_bytes()
