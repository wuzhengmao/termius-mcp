"""The Windows lock helpers: cross-process exclusion, release when a holder crashes,
and a liveness probe that cannot signal the process (os.kill(pid, 0) terminates it on
Windows)."""
import subprocess
import sys
import time

import pytest

import server
from conftest import run

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only")

TAB = "aaaa1111-0000-0000-0000-000000000001"
S = {"id": TAB, "name": "Local Terminal"}


# ---- per-tab input lock -----------------------------------------------------

def test_a_second_input_call_on_the_same_tab_is_refused(lockdir):
    async def go():
        async with server._tab_lock(S):
            with pytest.raises(RuntimeError, match="busy with another input call"):
                async with server._tab_lock(S):
                    pytest.fail("second call must not enter")
    run(go())


def test_the_tab_lock_is_released_after_the_call(lockdir):
    async def go():
        async with server._tab_lock(S):
            pass
        async with server._tab_lock(S):
            return True
    assert run(go())


def test_the_tab_lock_is_released_when_the_call_raises(lockdir):
    async def go():
        with pytest.raises(ValueError):
            async with server._tab_lock(S):
                raise ValueError("boom")
        async with server._tab_lock(S):
            return True
    assert run(go())


def test_different_tabs_do_not_block_each_other(lockdir):
    async def go():
        async with server._tab_lock(S):
            async with server._tab_lock({"id": "other-tab", "name": "web-1"}):
                return True
    assert run(go())


def test_the_lock_is_exclusive_across_processes(lockdir):
    path = lockdir / f"{TAB}.lock"
    holder = subprocess.Popen([sys.executable, "-c", (
        "import msvcrt,os,time;"
        f"fd=os.open({str(path)!r},os.O_RDWR|os.O_CREAT);"
        "os.lseek(fd,0,0);msvcrt.locking(fd,msvcrt.LK_NBLCK,1);"
        "print('held',flush=True);time.sleep(30)")],
        stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "held"

        async def go():
            async with server._tab_lock(S):
                pytest.fail("must not enter while another process holds the tab")
        with pytest.raises(RuntimeError, match="busy"):
            run(go())
    finally:
        holder.kill()
        holder.wait()


def test_a_crashed_holder_releases_the_lock(lockdir):
    path = lockdir / f"{TAB}.lock"
    holder = subprocess.Popen([sys.executable, "-c", (
        "import msvcrt,os;"
        f"fd=os.open({str(path)!r},os.O_RDWR|os.O_CREAT);"
        "os.lseek(fd,0,0);msvcrt.locking(fd,msvcrt.LK_NBLCK,1);os._exit(0)")])
    holder.wait()

    async def go():
        async with server._tab_lock(S):
            return True
    assert run(go())


# ---- claims mutex -----------------------------------------------------------

def test_the_claims_mutex_creates_a_nested_lock_directory(tmp_path, monkeypatch):
    fresh = tmp_path / "one" / "two" / "locks"
    monkeypatch.setattr(server, "LOCK_DIR", fresh)
    with server._claims_mutex():
        assert (fresh / "claims.mutex").exists()


# ---- liveness ---------------------------------------------------------------

def test_alive_reports_a_running_process_without_terminating_it():
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        time.sleep(0.3)
        assert server._alive(p.pid) is True
        time.sleep(0.5)
        assert p.poll() is None, "os.kill(pid, 0) would have killed the process"
    finally:
        p.kill()
        p.wait()


def test_alive_reports_a_finished_process_as_dead():
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    assert server._alive(p.pid) is False


# ---- modes ------------------------------------------------------------------

def test_a_claim_written_0600_stays_writable(lockdir):
    """Windows has no permission bits: os.open(..., 0o600) must be accepted and must
    not leave the file read-only."""
    server._write_claim(TAB)
    path = server._claim_path(TAB)
    with path.open("a") as f:
        f.write("\n")
    assert server._read_claim(TAB) is not None