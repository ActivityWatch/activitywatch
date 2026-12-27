import os
import platform
import subprocess
import tempfile
from time import monotonic, sleep
from urllib.request import urlopen

import pytest


def _windows_kill_process(pid):
    import ctypes

    PROCESS_TERMINATE = 1
    handle = ctypes.windll.kernel32.OpenProcess(PROCESS_TERMINATE, False, pid)
    ctypes.windll.kernel32.TerminateProcess(handle, -1)
    ctypes.windll.kernel32.CloseHandle(handle)


def _wait_until_ready(server_proc, limit=120):
    # Can take 35 s on GitHub's macOS runners: before it listens, Python's
    # HTTPServer looks up the name of 127.0.0.1.
    deadline = monotonic() + limit
    while True:
        if server_proc.poll() is not None:
            pytest.fail(f"Server exited with {server_proc.returncode} at startup")
        try:
            with urlopen("http://127.0.0.1:5666/api/0/info", timeout=5):
                return
        except OSError as e:
            if monotonic() > deadline:
                pytest.fail(f"Server not ready after {limit} s: {e!r}")
        sleep(0.5)


# NOTE: to run tests with a specific server binary,
#       set the PATH such that it is the "aw-server" binary.
@pytest.fixture(scope="session")
def server_process():
    logfile_stdout = tempfile.NamedTemporaryFile(delete=False)
    logfile_stderr = tempfile.NamedTemporaryFile(delete=False)

    # find the path of the "aw-server" binary and log it
    which_server = subprocess.check_output(["which", "aw-server"], text=True)
    print(f"aw-server path: {which_server}")

    # if aw-server-rust in PATH, assert that we're picking up the aw-server-rust binary
    if "aw-server-rust" in os.environ["PATH"]:
        assert "aw-server-rust" in which_server

    server_proc = subprocess.Popen(
        ["aw-server", "--testing"], stdout=logfile_stdout, stderr=logfile_stderr
    )

    try:
        _wait_until_ready(server_proc)
    except BaseException:
        server_proc.kill()
        raise

    yield server_proc

    if platform.system() == "Windows":
        # On Windows, for whatever reason, server_proc.kill() doesn't do the job.
        _windows_kill_process(server_proc.pid)
    else:
        server_proc.kill()
    server_proc.wait(5)
    server_proc.communicate()

    error_indicators = ["ERROR"]

    with open(logfile_stdout.name, "r+b") as f:
        stdout = str(f.read(), "utf8")
        if any(e in stdout for e in error_indicators):
            pytest.fail(f"Found ERROR indicator in stdout from server: {stdout}")

    with open(logfile_stderr.name, "r+b") as f:
        stderr = str(f.read(), "utf8")
        # For some reason, this fails aw-server-rust, but not aw-server-python
        # if not stderr:
        #    pytest.fail("No output to stderr from server")

        # Will show in case pytest fails
        print(stderr)

        for s in error_indicators:
            if s in stderr:
                pytest.fail(f"Found ERROR indicator in stderr from server: {s}")

    # NOTE: returncode was -9 for whatever reason
    # if server_proc.returncode != 0:
    #     pytest.fail("Exit code was non-zero ({})".format(server_proc.returncode))


# TODO: Use the fixture in the tests instead of this thing here
def test_integration(server_process):
    # This is just here so that the server_process fixture is initialized
    pass

    # exit_code = pytest.main(["./aw-server/tests", "-v"])
    # if exit_code != 0:
    #     pytest.fail("Tests exited with non-zero code: " + str(exit_code))
