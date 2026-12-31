"""Tests for scripts/package/AppRun, which starts aw-qt from a copy of the AppImage on disk (#1207).

A shell script stands in for the AppImage, so no FUSE is needed.
"""

from __future__ import annotations

import os
import signal
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

APPRUN = Path(__file__).resolve().parents[1] / "package" / "AppRun"

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux") or shutil.which("flock") is None, reason="needs Linux and flock"
)

# Prints where it runs from. With WAIT set it then stays, as the real program does.
AW_QT = """#!/bin/sh
echo "$0|$APPDIR|$PWD|$*"
[ -z "$WAIT" ] || exec sleep "$WAIT"
"""
IMAGE = f"""#!/bin/sh
[ "$1" = --appimage-extract ] || exit 9
echo run >> "$0.runs"
mkdir squashfs-root
echo data > squashfs-root/data
cat > squashfs-root/aw-qt <<'EOF'
{AW_QT}EOF
chmod +x squashfs-root/aw-qt
"""


@pytest.fixture(params=["dash", "bash", "busybox"])
def app(request, tmp_path):
    if shutil.which(request.param) is None:
        pytest.skip(f"{request.param} is not installed")
    return App(tmp_path, [request.param, "sh"] if request.param == "busybox" else [request.param])


class App:
    def __init__(self, tmp: Path, shell: list[str]):
        self.tmp, self.shell = tmp, shell
        self.mount = tmp / ".mount_actiAB"
        self.mount.mkdir()
        shutil.copy(APPRUN, self.mount / "AppRun")
        self.program(self.mount / "aw-qt", AW_QT)
        self.image = tmp / "aw 1.AppImage"
        self.program(self.image, IMAGE)
        self.copies = tmp / "data" / "activitywatch" / "aw-qt" / "appimage"

    @staticmethod
    def program(path: Path, text: str) -> None:
        path.write_text(text)
        path.chmod(0o755)

    def start(self, *args: str, **env: str) -> subprocess.Popen[str]:
        env = {**os.environ, "APPIMAGE": str(self.image), "XDG_DATA_HOME": str(self.tmp / "data"), **env}
        return subprocess.Popen(
            [*self.shell, str(self.mount / "AppRun"), *args],
            env=env, cwd=self.tmp, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )

    def run(self, *args: str, **env: str) -> tuple[list[str], str]:
        process = self.start(*args, **env)
        out, err = process.communicate(timeout=20)
        assert process.returncode == 0, err
        return out.strip().split("|"), err

    def names(self) -> list[str]:
        return sorted(p.name for p in self.copies.iterdir() if p.name != "lock")

    def unpacked(self) -> int:
        return len(Path(f"{self.image}.runs").read_text().splitlines())


def root(app: App) -> Path:
    [name] = app.names()
    return app.copies / name / "squashfs-root"


def test_runs_from_the_copy_and_unpacks_once(app):
    first, err = app.run("--flag", "two words")
    assert first == [f"{root(app)}/aw-qt", str(root(app)), str(app.tmp), "--flag two words"]
    assert err == ""
    assert app.run()[0][0] == first[0]
    assert app.unpacked() == 1


def test_the_copy_is_not_in_the_cache_directory(app):
    """Cleaning programs empty ~/.cache while we run; the dashboard and the watchers are in the copy."""
    home = app.tmp / "home"
    home.mkdir()
    out, err = app.run(HOME=str(home), XDG_DATA_HOME="", XDG_CACHE_HOME="")
    assert out[0].startswith(f"{home}/.local/share/activitywatch/aw-qt/appimage/"), err
    assert not (home / ".cache").exists()


def test_a_start_in_another_language_uses_the_same_copy(app):
    if app.shell[0] == "busybox":
        pytest.skip("busybox runs its own stat and wc")
    bin_dir = app.tmp / "bin"
    bin_dir.mkdir()
    # What GNU stat and wc print in German: 1,5 for 1.5 and "insgesamt" for "total".
    for name, change in (("stat", "s/[.]/,/"), ("wc", "s/ total$/ insgesamt/")):
        real = shutil.which(name)
        app.program(bin_dir / name, f'''#!/bin/sh
[ "$LC_ALL" != C ] || exec {real} "$@"
{real} "$@" | sed "{change}"
''')
    german = app.run(LC_ALL="de_DE.UTF-8", PATH=f"{bin_dir}:{os.environ['PATH']}")[0][0]
    assert app.run(LC_ALL="C")[0][0] == german
    assert app.unpacked() == 1


def test_starts_at_the_same_moment_share_one_copy(app):
    starts = [app.start() for _ in range(4)]
    outputs = [p.communicate(timeout=20)[0] for p in starts]
    assert {o.split("|")[0] for o in outputs} == {f"{root(app)}/aw-qt"}
    assert app.unpacked() == 1


@pytest.mark.parametrize("damage", [Path.unlink, lambda p: p.write_text("")])
def test_a_damaged_copy_is_replaced(app, damage):
    app.run()
    data = root(app) / "data"
    damage(data)
    assert app.run()[1] == ""
    assert data.read_text() == "data\n"
    assert app.unpacked() == 2


@pytest.mark.parametrize("link", ["aw-qt", "libsample.so"])
def test_a_missing_symlink_is_replaced(app, link):
    app.program(app.image, IMAGE + '''mv squashfs-root/aw-qt squashfs-root/program
ln -s program squashfs-root/aw-qt
ln -s data squashfs-root/libsample.so
''')
    app.run()
    bundled_link = root(app) / link
    bundled_link.unlink()
    out, err = app.run()
    assert err == ""
    assert out[0].startswith(f"{app.copies}/")
    assert bundled_link.is_symlink()
    assert app.unpacked() == 2


def test_another_machine_cannot_remove_this_machines_copy(app):
    if app.shell[0] == "busybox":
        pytest.skip("busybox runs its own cat")
    bin_dir = app.tmp / "bin"
    bin_dir.mkdir()
    app.program(bin_dir / "cat", f'''#!/bin/sh
case "$1" in
    /etc/machine-id|/var/lib/dbus/machine-id) printf '%s\\n' "$TEST_MACHINE_ID" ;;
    *) exec "{shutil.which("cat")}" "$@" ;;
esac
''')
    env = {"PATH": f"{bin_dir}:{os.environ['PATH']}"}
    # A remote orphan is invisible in this host's /proc and holds no lock.
    # Even an unlocked copy must survive another host's startup and repair.
    host_a = "a" * 32
    host_b = "b" * 32
    first = Path(app.run(TEST_MACHINE_ID=host_a, **env)[0][0]).parent
    app.program(app.image, IMAGE + "# new version\n")
    second = Path(app.run(TEST_MACHINE_ID=host_b, **env)[0][0]).parent
    assert (first / "data").read_text() == "data\n"
    (second / "data").unlink()
    app.run(TEST_MACHINE_ID=host_b, **env)
    assert (first / "data").read_text() == "data\n"
    assert (second / "data").read_text() == "data\n"
    # Cleanup still removes unused old versions belonging to the current host.
    app.run(TEST_MACHINE_ID=host_a, **env)
    assert not first.exists()
    assert second.exists()
    assert len(app.names()) == 2


@pytest.mark.parametrize("dbus_id", ["c" * 32, ""])
def test_without_etc_machine_id_uses_dbus_or_the_mount(app, dbus_id):
    if app.shell[0] == "busybox":
        pytest.skip("busybox runs its own cat")
    bin_dir = app.tmp / "bin"
    bin_dir.mkdir()
    app.program(bin_dir / "cat", f'''#!/bin/sh
case "$1" in
    /etc/machine-id) exit 1 ;;
    /var/lib/dbus/machine-id) printf '%s\\n' "$TEST_MACHINE_ID" ;;
    *) exec "{shutil.which("cat")}" "$@" ;;
esac
''')
    out, err = app.run(TEST_MACHINE_ID=dbus_id, PATH=f"{bin_dir}:{os.environ['PATH']}")
    if dbus_id:
        assert out[0].startswith(f"{app.copies}/{dbus_id}-")
        assert err == ""
    else:
        assert out[0] == f"{app.mount}/aw-qt"
        assert "no stable machine ID" in err
        assert not Path(f"{app.image}.runs").exists()


def test_an_update_keeps_the_old_copy_while_it_is_in_use(app):
    old = app.start(WAIT="60")
    assert old.stdout.readline()
    old_root = root(app)
    app.program(app.image, IMAGE + "# 2\n")
    app.run()
    try:
        assert old_root.exists(), "removed the copy of a running program"
        assert len(app.names()) == 2
    finally:
        old.kill()
        old.wait()
    app.run()
    assert not old_root.exists()
    assert len(app.names()) == 1


@pytest.mark.parametrize("symlink", [False, True])
def test_an_orphaned_module_keeps_its_copy_without_inheriting_the_lock(app, symlink):
    import fcntl

    # aw_qt.manager.Module.start uses Popen with default close_fds=True.
    # Use a real ELF executable: /proc/PID/exe points to it, unlike a script.
    app.program(app.image, IMAGE + f'cp "{shutil.which("sleep")}" squashfs-root/module\n')
    if symlink:
        target = app.tmp / "real data"
        target.mkdir()
        (app.tmp / "data").symlink_to(target, target_is_directory=True)
    app.run()
    old_root = root(app)
    app.program(old_root / "aw-qt", f'''#!{sys.executable}
import subprocess
import time
p = subprocess.Popen([{str(old_root / "module")!r}, "60"], start_new_session=True)
print(p.pid, flush=True)
time.sleep(60)
''')
    # Restore the stamp after replacing our stand-in aw-qt.
    files = [p for p in old_root.rglob("*") if p.is_file()]
    (old_root.parent / "complete").write_text(f"{len(files)} {sum(p.stat().st_size for p in files)}\n")
    parent = app.start()
    child_pid = int(parent.stdout.readline())
    try:
        assert Path(f"/proc/{parent.pid}/fd/8").resolve() == (old_root.parent / ".lock").resolve()
        assert not Path(f"/proc/{child_pid}/fd/8").exists()
        parent.kill()
        parent.wait()
        fd = os.open(old_root.parent / ".lock", os.O_WRONLY)
        try:
            # The old lock really is free: only the process scan can retain it.
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)
        app.program(app.image, IMAGE + "# new version\n")
        app.run()
        assert (old_root / "data").read_text() == "data\n"
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait()
        os.kill(child_pid, signal.SIGKILL)
    for _ in range(100):
        if not Path(f"/proc/{child_pid}/exe").exists():
            break
        time.sleep(0.01)
    app.run()
    assert not old_root.exists()


def test_an_image_updated_while_waiting_for_the_lock_gets_a_new_copy(app):
    import fcntl

    if app.shell[0] == "busybox":
        pytest.skip("busybox runs its own flock")
    first = app.run()[0][0]
    bin_dir = app.tmp / "bin"
    bin_dir.mkdir()
    waiting = app.tmp / "waiting"
    app.program(bin_dir / "flock", f'''#!/bin/sh
[ "$1" != 9 ] || : > "{waiting}"
exec "{shutil.which("flock")}" "$@"
''')
    with (app.copies / "lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        running = app.start(PATH=f"{bin_dir}:{os.environ['PATH']}")
        try:
            for _ in range(500):
                if waiting.exists():
                    break
                time.sleep(0.01)
            assert waiting.exists(), "AppRun did not reach flock"
            app.program(app.image, IMAGE + "# updated while waiting\n")
            fcntl.flock(lock, fcntl.LOCK_UN)
            out, err = running.communicate(timeout=20)
            assert running.returncode == 0, err
            assert out.split("|")[0] != first
            assert app.unpacked() == 2
        finally:
            if running.poll() is None:
                running.kill()
                running.wait()


@pytest.mark.parametrize("change", ["update", "damage"])
def test_copy_cleanup_uses_a_writable_file_lock(app, change):
    if app.shell[0] == "busybox":
        pytest.skip("busybox runs its own flock")
    app.run()
    old_root = root(app)
    if change == "update":
        app.program(app.image, IMAGE + "# new version\n")
    else:
        (old_root / "data").unlink()
    bin_dir = app.tmp / "bin"
    bin_dir.mkdir()
    # Model NFS flock's fcntl emulation: shared locks need read access,
    # and exclusive locks need write access.
    # The real launcher still takes real flock locks on the accepted path.
    app.program(bin_dir / "flock", f'''#!{sys.executable}
import fcntl
import os
import stat
import sys
fd = int(sys.argv[-1])
mode = fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE
if "-s" in sys.argv and mode == os.O_WRONLY:
    sys.exit(1)
if "-n" in sys.argv:
    if stat.S_ISDIR(os.fstat(fd).st_mode) or mode == os.O_RDONLY:
        sys.exit(1)
os.execv({shutil.which("flock")!r}, ["flock", *sys.argv[1:]])
''')
    out, err = app.run(PATH=f"{bin_dir}:{os.environ['PATH']}")
    assert err == ""
    assert out[0].startswith(f"{app.copies}/")
    assert app.unpacked() == 2
    if change == "update":
        assert not old_root.exists()
    else:
        assert (old_root / "data").read_text() == "data\n"


def test_a_damaged_copy_in_use_is_left_alone(app):
    running = app.start(WAIT="60")
    assert running.stdout.readline()
    (root(app) / "data").unlink()
    try:
        out, err = app.run()
    finally:
        running.kill()
        running.wait()
    assert out[0] == f"{app.mount}/aw-qt"
    assert "damaged and in use" in err


def test_an_interrupted_unpack_does_not_stop_the_next_one(app):
    (app.copies / "unfinished" / "squashfs-root").mkdir(parents=True)
    app.run()
    assert root(app).exists()


@pytest.mark.parametrize("image", ["#!/bin/sh\nmkdir squashfs-root; exit 1\n", "#!/bin/sh\nmkdir squashfs-root\n"])
def test_a_failed_unpack_runs_from_the_mount(app, image):
    app.program(app.image, image)
    out, err = app.run("--flag")
    assert (out[0], out[3]) == (f"{app.mount}/aw-qt", "--flag")
    assert "keeps running from the AppImage's mount" in err
    assert app.names() == []


def test_a_full_disk_is_not_written_to(app):
    if app.shell[0] == "busybox":
        pytest.skip("busybox runs its own df")
    bin_dir = app.tmp / "bin"
    bin_dir.mkdir()
    app.program(bin_dir / "df", "#!/bin/sh\necho Filesystem\necho /dev/x 100 100 0 100% /\n")
    out, err = app.run(PATH=f"{bin_dir}:{os.environ['PATH']}")
    assert out[0] == f"{app.mount}/aw-qt"
    assert "not enough free disk space" in err
    assert not Path(f"{app.image}.runs").exists()


def test_builds_with_the_same_size_and_second_have_their_own_copies(app):
    if app.shell[0] == "busybox":
        pytest.skip("busybox's stat has whole seconds only")
    os.utime(app.image, ns=(10**18, 10**18))
    first = app.run()[0][0]
    app.program(app.image, IMAGE)
    os.utime(app.image, ns=(10**18, 10**18 + 10**6))
    assert app.run()[0][0] != first
    assert app.unpacked() == 2


@pytest.mark.parametrize("warm", [False, True])
def test_a_noexec_directory_is_not_unpacked_or_scanned(app, warm):
    if app.shell[0] == "busybox":
        pytest.skip("busybox runs its own chmod")
    if warm:
        app.run()
    # Simulate the kernel's noexec permission check by withholding execute bits.
    # chmod itself must succeed, as it does on a noexec filesystem.
    bin_dir = app.tmp / "bin"
    bin_dir.mkdir()
    app.program(bin_dir / "chmod", "#!/bin/sh\nexit 0\n")
    app.program(bin_dir / "find", f'#!/bin/sh\necho scan >> "{app.tmp}/scans"\nexit 1\n')
    for _ in range(2):
        out, err = app.run(PATH=f"{bin_dir}:{os.environ['PATH']}")
        assert out[0] == f"{app.mount}/aw-qt"
        assert "keeps running from the AppImage's mount" in err
        assert app.names() == []
    assert not (app.tmp / "scans").exists()
    if warm:
        assert app.unpacked() == 1
    else:
        assert not Path(f"{app.image}.runs").exists()


def test_an_unusable_directory_runs_from_the_mount(app):
    (app.tmp / "data").write_text("a file")
    out, err = app.run()
    assert out[0] == f"{app.mount}/aw-qt"
    assert "keeps running from the AppImage's mount" in err


def test_outside_a_mount_nothing_is_unpacked(app):
    """--appimage-extract, APPIMAGE_EXTRACT_AND_RUN=1: the files are on disk already."""
    app.mount = app.mount.rename(app.tmp / "squashfs-root")
    assert app.run()[0][0] == f"{app.mount}/aw-qt"
    assert not app.copies.exists()


def test_a_running_program_does_not_block_the_next_start(app):
    running = app.start(WAIT="60")
    assert running.stdout.readline()
    began = time.monotonic()
    try:
        assert app.run()[1] == ""
    finally:
        running.kill()
        running.wait()
    assert time.monotonic() - began < 10
