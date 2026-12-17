"""put_file / get_file go through the bridge's SFTP channel; run_script still uploads
through the terminal with /bin/sh. The fake "remote host" for SFTP is this machine's
filesystem, and every transfer test checks that nothing was typed into the tab."""
import hashlib
import os
import re
import sys
from pathlib import Path

import pytest

import server
from conftest import FakeBridge, FakeTerm, ShellTerm, run

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="ShellTerm runs every typed command through /bin/sh, which native Windows "
           "Python cannot start; test_windows_files.py runs the same transfer commands "
           "through Git's sh.exe")

TAB = "aaaa1111-0000-0000-0000-000000000001"


@pytest.fixture
def sh(monkeypatch, lockdir, tmp_path):
    term = ShellTerm(TAB, name="web-1", protocol="ssh", prompt="u@h $")
    b = FakeBridge([term])
    monkeypatch.setattr(server, "Page", lambda: b)
    monkeypatch.setattr(server, "XFER_DIR", tmp_path / "down")
    server._write_claim(TAB)                    # these tools need a claimed tab
    return b


def term(b):
    return b.terms[TAB]


# ---- put_file ---------------------------------------------------------------

def test_put_file_writes_the_bytes_and_verifies_md5_on_both_sides(sh, tmp_path):
    dst = tmp_path / "hello.txt"
    body = "line one\nline two\n"
    out = run(server.put_file(str(dst), content=body, session=TAB, timeout=10))
    assert dst.read_text() == body
    assert hashlib.md5(body.encode()).hexdigest() in out and "verified" in out
    assert f"{len(body.encode())} bytes" in out
    assert term(sh).sent == []                  # SFTP, not the terminal
    assert ("put", str(dst)) in sh.sftp_calls


def test_put_file_handles_the_quoting_that_breaks_hand_written_heredocs(sh, tmp_path):
    dst = tmp_path / "nasty.py"
    body = ("from __future__ import annotations\n"
            "name = 'it\\'s here'\n"
            'other = "a $VAR and `backticks` and \'quotes\'"\n'
            "# 中文註解與 emoji 🙂\n")
    run(server.put_file(str(dst), content=body, session=TAB, timeout=10))
    assert dst.read_text() == body              # byte for byte, no escaping by the caller
    assert term(sh).sent == []


def test_put_file_streams_a_payload_over_the_old_256kb_cap(sh, tmp_path):
    dst = tmp_path / "big.txt"
    body = "x" * (server.XFER_MAX + 1)
    out = run(server.put_file(str(dst), content=body, session=TAB, timeout=20))
    assert dst.read_text() == body
    assert "bytes" in out and "md5" in out
    assert term(sh).sent == []                  # the old path typed 256 chunks; this types none


def test_put_file_can_read_from_a_local_file_and_set_a_mode(sh, tmp_path):
    src = tmp_path / "src.sh"
    src.write_text("#!/bin/sh\necho hi\n")
    dst = tmp_path / "dst.sh"
    out = run(server.put_file(str(dst), local_path=str(src), session=TAB,
                              mode="755", timeout=10))
    assert dst.read_text() == src.read_text() and "mode 755" in out
    assert oct(os.stat(dst).st_mode)[-3:] == "755"
    assert term(sh).sent == []


def test_put_file_removes_its_local_staging_file(sh, tmp_path):
    run(server.put_file(str(tmp_path / "f"), content="x", session=TAB, timeout=10))
    assert not list((tmp_path / "down").glob(".kcstage-*"))


def test_put_file_wants_exactly_one_source(sh, tmp_path):
    with pytest.raises(ValueError, match="exactly one of content"):
        run(server.put_file(str(tmp_path / "f"), session=TAB))
    with pytest.raises(ValueError, match="exactly one of content"):
        run(server.put_file(str(tmp_path / "f"), content="a", local_path="/etc/hosts",
                            session=TAB))


def test_a_corrupted_arrival_is_reported_not_called_verified(sh, tmp_path):
    """The renderer's read-back md5 is compared with the local one; a mismatch must
    fail, not say 'verified'."""
    sh.sftp_put_md5 = "deadbeef"
    with pytest.raises(RuntimeError, match="arrived corrupted"):
        run(server.put_file(str(tmp_path / "f"), content="x", session=TAB, timeout=10))


def test_a_remote_size_mismatch_is_reported(sh, tmp_path, monkeypatch):
    real = sh._sftpPut

    def short(tid, local, remote, mode, expected, timeout, key=None):
        got = real(tid, local, remote, mode, expected, timeout, key)
        return {**got, "size": got["size"] - 1}
    monkeypatch.setattr(sh, "_sftpPut", short)
    with pytest.raises(RuntimeError, match="bytes on the host"):
        run(server.put_file(str(tmp_path / "f"), content="payload", session=TAB, timeout=10))


def test_sftp_is_refused_on_a_local_tab(monkeypatch, lockdir, tmp_path):
    term = FakeTerm(TAB, name="Local Terminal", protocol="local")
    b = FakeBridge([term])
    monkeypatch.setattr(server, "Page", lambda: b)
    monkeypatch.setattr(server, "XFER_DIR", tmp_path / "down")
    server._write_claim(TAB)
    with pytest.raises(RuntimeError, match="SFTP needs an SSH tab"):
        run(server.put_file(str(tmp_path / "f"), content="x", session=TAB, timeout=10))
    assert term.sent == []


# ---- get_file ---------------------------------------------------------------

def test_get_file_returns_a_local_path_not_the_contents(sh, tmp_path):
    src = tmp_path / "remote.log"
    body = "\n".join(f"line {i}" for i in range(400)) + "\n"
    src.write_text(body)
    out = run(server.get_file(str(src), session=TAB, max_bytes=100_000, timeout=20))
    local = out.split(" -> ")[1].split(" (")[0]
    assert open(local).read() == body
    assert "line 399" not in out                    # the file did not land in the output
    assert hashlib.md5(body.encode()).hexdigest() in out
    assert oct(os.stat(local).st_mode)[-3:] == "600"
    assert term(sh).sent == []                      # SFTP, not the terminal
    assert ("get", str(src)) in sh.sftp_calls


def test_get_file_can_inline_a_small_text_file(sh, tmp_path):
    src = tmp_path / "small.txt"
    src.write_text("just this\n")
    out = run(server.get_file(str(src), session=TAB, inline=True, timeout=10))
    assert "just this" in out
    assert term(sh).sent == []


def test_get_file_round_trips_bytes_that_are_not_text(sh, tmp_path):
    src = tmp_path / "blob.bin"
    data = bytes(range(256)) * 8
    src.write_bytes(data)
    out = run(server.get_file(str(src), session=TAB, inline=True, timeout=20))
    local = out.split(" -> ")[1].split(" (")[0]
    assert open(local, "rb").read() == data
    assert "not text" in out


def test_get_file_refuses_a_file_over_max_bytes_without_reading_it(sh, tmp_path):
    src = tmp_path / "huge.log"
    src.write_text("y" * 5000)
    with pytest.raises(ValueError, match="over max_bytes"):
        run(server.get_file(str(src), session=TAB, max_bytes=1000, timeout=10))
    assert ("get", str(src)) not in sh.sftp_calls    # only the stat happened


def test_get_file_rejects_a_truncated_read_instead_of_returning_part(sh, tmp_path,
                                                                    monkeypatch):
    src = tmp_path / "log"
    src.write_text("\n".join(f"line {i}" for i in range(300)))

    def truncate(tid, remote, local, expected, max_bytes, timeout):
        data = Path(remote).read_bytes()[:3]
        Path(local).write_bytes(data)
        os.chmod(local, 0o600)
        return {"size": len(data), "md5": hashlib.md5(data).hexdigest(),
                "remote_size": len(data)}
    monkeypatch.setattr(sh, "_sftpGet", truncate)
    with pytest.raises(RuntimeError, match="came back; treat this as a failed read"):
        run(server.get_file(str(src), session=TAB, max_bytes=100_000, timeout=20))


def test_get_file_compares_md5_not_just_the_length(sh, tmp_path):
    src = tmp_path / "same-length"
    src.write_bytes(b"A" * 64)
    sh.sftp_get_md5 = "deadbeef"
    with pytest.raises(RuntimeError, match="does not match the renderer"):
        run(server.get_file(str(src), session=TAB, max_bytes=1000, timeout=20))


def test_get_file_reads_the_first_n_bytes_so_a_growing_log_still_works(sh, tmp_path):
    """A log can be appended to between the stat and the read. The download is limited to
    the size that was stat'ed, so the later bytes cannot fail the transfer."""
    src = tmp_path / "live.log"
    src.write_text("first\n")
    real = sh._sftpStat

    def grow(tid, path, timeout):
        got = real(tid, path, timeout)
        with open(path, "a") as f:
            f.write("appended after the size was taken\n")
        return got
    sh._sftpStat = grow
    out = run(server.get_file(str(src), session=TAB, max_bytes=1000, timeout=20))
    assert "6 bytes" in out
    local = out.split(" -> ")[1].split(" (")[0]
    assert Path(local).read_text() == "first\n"


def test_get_file_reports_a_missing_file_clearly(sh, tmp_path):
    with pytest.raises(RuntimeError, match="could not read the size"):
        run(server.get_file(str(tmp_path / "nope"), session=TAB, timeout=10))


# ---- modes and leftovers ----------------------------------------------------

def test_a_file_is_created_unreadable_to_other_accounts(sh, tmp_path):
    """The payload may be a key or a config. The SFTP write opens it 0600 by default; a
    `mode` the caller asked for is applied afterwards."""
    dst = tmp_path / "secret.conf"
    run(server.put_file(str(dst), content="token=abc\n", session=TAB, timeout=10))
    assert oct(dst.stat().st_mode & 0o777) == oct(0o600)


def test_an_explicit_mode_still_wins(sh, tmp_path):
    dst = tmp_path / "hook.sh"
    run(server.put_file(str(dst), content="#!/bin/sh\ntrue\n", session=TAB, mode="755",
                        timeout=10))
    assert oct(dst.stat().st_mode & 0o777) == oct(0o755)


def test_a_tab_that_never_connects_does_not_keep_this_calls_claim(sh, tmp_path,
                                                                  monkeypatch):
    """`host=` opens and claims. If the tab never comes up, the call fails -- and used to
    leave its own claim sitting on the tab for the next quarter of an hour, because the
    check ran before the block that releases it."""
    tab = {"id": "bbbb2222-0000-0000-0000-000000000002", "name": "web-1",
           "connected": False}

    async def never_connects(host, **kw):
        server._write_claim(tab["id"])
        return {"kind": "opened", "s": tab, "new_claim": True, "trouble": "nothing answered"}
    monkeypatch.setattr(server, "_connect_tab", never_connects)
    with pytest.raises(RuntimeError, match="never connected"):
        run(server.put_file(str(tmp_path / "x"), content="y", host="web-1", timeout=10))
    assert server._read_claim(tab["id"]) is None


def test_a_failed_decode_leaves_no_payload_behind_on_the_host(sh, monkeypatch):
    monkeypatch.setattr(server, "B64_DEC", "false")
    with pytest.raises(RuntimeError, match="decoding on the host failed"):
        run(server.run_script(script="#!/bin/sh\necho hi\n", session=TAB, timeout=10))
    staged = _staged(sh, ".sh")
    assert staged and not [f for f in staged if Path(f).exists()]


def _staged(b, suffix):
    """The temp paths this run_script call actually used, read back out of the commands
    it typed -- globbing /tmp would also find what an earlier run left there."""
    return {m for c in b.terms[TAB].ran
            for m in re.findall(r"/tmp/\.kc-[0-9a-f]+" + re.escape(suffix), c)}


def test_a_script_that_could_not_be_uploaded_is_not_left_on_the_host(sh, monkeypatch):
    monkeypatch.setattr(server, "B64_DEC", "false")
    with pytest.raises(RuntimeError):
        run(server.run_script(script="#!/bin/sh\necho hi\n", session=TAB, timeout=10))
    scripts = _staged(sh, ".sh")
    assert scripts and not [f for f in scripts if Path(f).exists()]


def test_a_step_whose_marker_never_came_back_is_a_failure_not_a_pass(sh, monkeypatch):
    """Without a code there is no evidence the step worked, and "md5 verified on both
    sides" would be a claim about nothing."""
    monkeypatch.setattr(server, "_rc_suffix", lambda mark: "")
    with pytest.raises(RuntimeError, match="none came back"):
        run(server.run_script(script="#!/bin/sh\necho hi\n", session=TAB, timeout=10))


def test_a_step_that_is_done_but_carries_no_code_is_a_failure(sh, monkeypatch):
    """L5: `done` with rc None must not pass. The marker-based _exec makes this nearly
    unreachable, which is exactly why the old test (no marker requested) never exercised
    it -- it failed earlier, on status, and would still pass if rc None were accepted."""
    async def fake_exec(p, s, command, timeout, sudo=False, **kwargs):
        return {"status": "done", "rc": None, "body": ["x"]}
    monkeypatch.setattr(server, "_exec", fake_exec)
    with pytest.raises(RuntimeError, match="none came back"):
        run(server._step(None, {"id": "t", "name": "t"}, "true", 5, "testing"))


@pytest.mark.parametrize("kwargs", [
    {"remote_path": "/tmp/a\nrm -rf /", "content": "x"},
    {"remote_path": "/tmp/a", "content": "x", "mode": "755\nid"},
])
def test_put_file_refuses_a_newline_in_a_parameter(sh, kwargs):
    with pytest.raises(ValueError, match="single line"):
        run(server.put_file(session=TAB, **kwargs))


@pytest.mark.parametrize("kwargs", [{"args": "a\nid"}, {"interpreter": "sh\nid"}])
def test_run_script_refuses_a_newline_in_a_parameter(sh, kwargs):
    with pytest.raises(ValueError, match="single line"):
        run(server.run_script(script="echo hi\n", session=TAB, **kwargs))


def test_the_md5_check_still_works_on_a_host_without_md5sum(tmp_path):
    """BSD and the old userlands have `md5 -q`, not md5sum. The command must not be a
    pipeline whose status comes from `cut`: that exits 0 with empty output and makes an
    unchecked transfer look verified."""
    import subprocess
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "md5").write_text('#!/bin/sh\nshift; printf "%s\\n" "deadbeefcafe"\n')
    os.chmod(fake_bin / "md5", 0o755)
    target = tmp_path / "f"
    target.write_text("hello")
    # PATH is the fake directory ONLY. Including /usr/bin or /bin would find a real
    # md5sum (it is in /sbin on this machine, but /usr/bin on Linux), the md5sum branch
    # would be taken, and the branch under test would never run.
    r = subprocess.run(["/bin/sh", "-c", server.MD5.format(src=str(target))],
                       capture_output=True, text=True, env={"PATH": str(fake_bin)})
    assert r.returncode == 0
    assert r.stdout.strip() == "deadbeefcafe", f"no checksum came back: {r.stdout!r}"


def test_the_md5_branch_is_really_chosen_by_what_the_host_has(tmp_path):
    """The reverse case, so the test above cannot pass by accident: with md5sum present,
    its answer is the one that comes back."""
    import subprocess
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "md5sum").write_text('#!/bin/sh\nprintf "%s  -\\n" "feedfacefeed"\n')
    (fake_bin / "md5").write_text('#!/bin/sh\nprintf "%s\\n" "deadbeefcafe"\n')
    for name in ("md5sum", "md5"):
        os.chmod(fake_bin / name, 0o755)
    target = tmp_path / "f"
    target.write_text("hello")
    # fake_bin first, so the fake md5sum shadows the real one; the rest of PATH is there
    # because this branch pipes through `cut`.
    r = subprocess.run(["/bin/sh", "-c", server.MD5.format(src=str(target))],
                       capture_output=True, text=True,
                       env={"PATH": f"{fake_bin}:/usr/bin:/bin"})
    assert r.stdout.strip() == "feedfacefeed"


def test_the_base64_decode_falls_back_to_the_bsd_spelling(sh, tmp_path, monkeypatch):
    """GNU decodes with -d, BSD with -D. The `||` fallback is the only thing that makes
    the same command work on both, and nothing exercised it on a host that has -d.
    run_script still uses this terminal upload path."""
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    real = "/usr/bin/base64"
    (fake_bin / "base64").write_text(
        '#!/bin/sh\n'
        'if [ "$1" = "-d" ]; then echo "base64: illegal option -- d" >&2; exit 1; fi\n'
        'if [ "$1" = "-D" ]; then shift; exec /usr/bin/base64 -d "$@"; fi\n'
        f'exec {real} "$@"\n')
    os.chmod(fake_bin / "base64", 0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ['PATH']}")
    out = run(server.run_script(script="#!/bin/sh\necho hi\n", session=TAB, timeout=20))
    assert "hi" in out
    assert any("-D" in c for c in term(sh).ran)


# ---- run_script -------------------------------------------------------------

def test_run_script_runs_a_multi_line_script_and_returns_output_and_exit_code(sh):
    out = run(server.run_script(script="echo one\necho two\nexit 3\n",
                                session=TAB, timeout=20))
    assert "one" in out and "two" in out and "exit=3" in out


def test_run_script_leaves_no_file_behind(sh):
    out = run(server.run_script(script="echo hi\n", session=TAB, timeout=20))
    rm = [c for c in term(sh).ran if c.startswith("rm -f")]
    path = rm[-1].split()[-1].strip("'")
    assert "hi" in out and not os.path.exists(path)


def test_run_script_honours_a_shebang(sh):
    out = run(server.run_script(script="#!/bin/sh\necho from-shebang\n",
                                session=TAB, timeout=20))
    assert "from-shebang" in out
    assert any(c.startswith("chmod 700") for c in term(sh).ran)


def test_run_script_takes_an_interpreter_and_arguments(sh):
    out = run(server.run_script(script="import sys; print('args:', sys.argv[1:])\n",
                                interpreter="python3", args="a b", session=TAB, timeout=30))
    assert "args: ['a', 'b']" in out and "exit=0" in out


def test_run_script_takes_an_interpreter_with_a_flag(sh):
    """`interpreter="python3 -u"` is a command and a flag. Quoting the whole string looks
    for a file called "python3 -u" and gets exit 127."""
    out = run(server.run_script(script="print('unbuffered')\n", interpreter="python3 -u",
                                session=TAB, timeout=30))
    assert "unbuffered" in out and "exit=0" in out


class TwoLinePromptTerm(ShellTerm):
    """A tab whose prompt takes two rows, as powerlevel10k, starship and Kali's default
    do. The first row is part of the prompt, not output."""

    def _submit(self, typed):
        super()._submit(typed)
        self.lines[-1:] = ["|--(user@host)-[~]", self.prompt + " "]


@pytest.fixture
def sh2(monkeypatch, lockdir, tmp_path):
    term = TwoLinePromptTerm(TAB, name="web-1", protocol="ssh", prompt="|-$")
    b = FakeBridge([term])
    monkeypatch.setattr(server, "Page", lambda: b)
    monkeypatch.setattr(server, "XFER_DIR", tmp_path / "down")
    server._write_claim(TAB)
    return b


def test_a_two_line_prompt_does_not_reach_sftp_data(sh2, tmp_path):
    """SFTP never reads the screen, so a framed prompt cannot become file data (the old
    terminal reader had to strip the prompt row by hand)."""
    dst = tmp_path / "framed.txt"
    body = "written under a framed prompt\n"
    out = run(server.put_file(str(dst), content=body, session=TAB, timeout=20))
    assert dst.read_text() == body and "verified" in out
    back = run(server.get_file(str(dst), session=TAB, max_bytes=1000, timeout=20))
    assert f"{len(body.encode())} bytes" in back


def test_a_two_line_prompt_is_not_returned_as_output(sh2):
    out = run(server.run_command("echo hi", session=TAB, timeout=10))
    assert out.splitlines()[-1] == "hi"


def test_run_script_never_echoes_the_script_text_back(sh):
    body = "echo marker-only\n# a very long comment " + "z" * 500 + "\n"
    out = run(server.run_script(script=body, session=TAB, timeout=20))
    assert "marker-only" in out
    assert "zzzz" not in out                        # the script is not paid for twice


def test_run_script_rejects_an_empty_script(sh):
    with pytest.raises(ValueError, match="empty"):
        run(server.run_script(script="   \n", session=TAB))


def test_run_script_wants_exactly_one_source(sh):
    with pytest.raises(ValueError, match="exactly one of script"):
        run(server.run_script(session=TAB))


# ---- targeting --------------------------------------------------------------

def test_a_tool_needs_exactly_one_of_host_or_session(sh, tmp_path):
    with pytest.raises(ValueError, match="exactly one of host"):
        run(server.put_file(str(tmp_path / "f"), content="x"))
    with pytest.raises(ValueError, match="exactly one of host"):
        run(server.put_file(str(tmp_path / "f"), content="x", host="web-1", session=TAB))


def test_an_unclaimed_tab_is_refused(sh, tmp_path):
    server._claim_path(TAB).unlink()
    with pytest.raises(RuntimeError, match="not claimed"):
        run(server.put_file(str(tmp_path / "f"), content="x", session=TAB))
    assert term(sh).ran == []