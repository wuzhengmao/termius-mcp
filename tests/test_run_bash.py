"""run_bash: one line with bash semantics on every local tab.

A Windows Local Terminal is PowerShell, cmd or fish, where `&&`, `$(...)` and `> file`
mean something else or nothing (PowerShell 5.1 rejects `&&` outright). These tests pin
the decision table: a POSIX tab is run_command, every other identified shell is handed
to Git Bash through a file, and the tab is moved to where bash ended. Git Bash really
runs the line, so `&&`, `exit N`, pipes and quoting are bash's own answers rather than
a model's.
"""
import inspect
import re
import shlex
import subprocess
from pathlib import Path

import pytest

import server
from conftest import FakeBridge, FakeTerm, _split_rc, run

TAG = "bash-tests"
TAB = "aaaa1111-0000-0000-0000-000000000001"
PROMPTS = {"posix": "me@box $", "powershell": "PS C:\\Users\\me>",
           "cmd": "C:\\Users\\me>", "fish": "me@box ~>"}
GIT_BASH = server._git_bash()
requires_bash = pytest.mark.skipif(GIT_BASH is None,
                                   reason="Git Bash is required to run bash lines")


def make_tab(monkeypatch, lockdir, tmp_path, kind, protocol="local",
             opened=True, claimed=True):
    """One tab whose shell kind the runtime cache already knows."""
    term = FakeTerm(TAB, name="Local Terminal", protocol=protocol,
                    prompt=PROMPTS[kind])
    bridge = FakeBridge([term])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    monkeypatch.setattr(server, "XFER_DIR", tmp_path / "files")
    if opened:
        server._mark_opened(TAB, tag=TAG)
    if claimed:
        server._write_claim(TAB, tag=TAG)
    server._write_shell(TAB, {"kind": kind, "family": kind, "version": "test",
                              "at": 0, "evidence": "(test)"})
    return bridge, term


class RealBash:
    """The `_exec` this tool would reach, executed for real where it can be.

    A Git Bash launch runs the script file Git Bash was given, with the current tab
    directory as its working directory; the `cd` typed afterwards moves that directory
    (that is what the real tab's shell would do). A plain command -- run_command after
    the sync -- answers with the modelled directory. Script bytes are captured while
    the private directory still exists.
    """

    def __init__(self, monkeypatch, cwd):
        self.cwd = str(cwd)
        self.typed = []
        self.synced = []
        self.scripts = []
        monkeypatch.setattr(server, "_exec", self.exec)

    async def exec(self, p, s, command, timeout, sudo=False, **kwargs):
        self.typed.append(command)
        cd = _parse_cd(command)
        if cd is not None:
            self.synced.append(cd)
            self.cwd = cd
            return {"status": "done", "rc": 0, "body": []}
        m = re.search(r"""(['"])([^'"]*command\.sh)\1""", command)
        if m:
            script = Path(m.group(2))
            self.scripts.append(script.read_bytes())
            r = subprocess.run([GIT_BASH, str(script)], cwd=self.cwd or None,
                               capture_output=True, text=True, encoding="utf-8",
                               errors="replace")
            return {"status": "done", "rc": r.returncode,
                    "body": (r.stdout + r.stderr).splitlines()}
        if command.strip() == "pwd":
            return {"status": "done", "rc": 0, "body": [self.cwd]}
        raise AssertionError(f"unexpected command reached the tab: {command!r}")


def _parse_cd(command):
    for pattern in (r"Set-Location -LiteralPath '(.*)'", r'cd /d "(.*)"',
                    r"cd '(.*)'"):
        m = re.fullmatch(pattern, command)
        if m:
            return m.group(1).replace("''", "'")
    return None


def test_the_tool_signature_is_the_agreed_one():
    assert list(inspect.signature(server.run_bash).parameters) == [
        "command", "session", "timeout", "sudo", "session_tag"]


# ---- the target shell -------------------------------------------------------

def test_a_posix_tab_runs_the_line_exactly_like_run_command(monkeypatch, lockdir,
                                                            tmp_path):
    bridge, term = make_tab(monkeypatch, lockdir, tmp_path, "posix")
    term.outputs["echo one && echo two"] = ["one", "two"]
    out = run(server.run_bash("echo one && echo two", session=TAB,
                              session_tag=TAG, timeout=5))
    assert out == "[Local Terminal] exit=0\none\ntwo"
    assert term.ran == ["echo one && echo two"]
    typed = [x for x in term.sent if x != "\r"]
    assert len(typed) == 1 and _split_rc(typed[0])[0] == "echo one && echo two"


def test_a_posix_tab_keeps_cd_in_the_shell_itself(monkeypatch, lockdir, tmp_path):
    """The change of directory is the shell's, so no sync command is typed after it."""
    bridge, term = make_tab(monkeypatch, lockdir, tmp_path, "posix")
    run(server.run_bash("cd /tmp", session=TAB, session_tag=TAG, timeout=5))
    assert term.ran == ["cd /tmp"]
    assert len([x for x in term.sent if x != "\r"]) == 1


def test_on_a_non_windows_host_a_local_tab_is_posix_and_needs_no_git_bash(
        monkeypatch, lockdir, tmp_path):
    """macOS/Linux local tabs are POSIX already: run_bash is run_command there."""
    bridge, term = make_tab(monkeypatch, lockdir, tmp_path, "posix")
    monkeypatch.setattr(server.sys, "platform", "linux")
    term.outputs["echo hi"] = ["hi"]
    out = run(server.run_bash("echo hi", session=TAB, session_tag=TAG, timeout=5))
    assert "exit=0" in out and "hi" in out


@requires_bash
def test_a_powershell_tab_gets_bash_semantics_and_both_commands_run(
        monkeypatch, lockdir, tmp_path):
    bridge, term = make_tab(monkeypatch, lockdir, tmp_path, "powershell")
    bash = RealBash(monkeypatch, tmp_path)
    out = run(server.run_bash("echo one && echo two", session=TAB,
                              session_tag=TAG, timeout=10))
    assert "exit=0" in out and "one" in out and "two" in out
    script = bash.scripts[0].decode("utf-8")
    assert script.splitlines()[3] == "echo one && echo two"
    assert not bash.scripts[0].startswith(b"\xef\xbb\xbf")
    # the caller's text never reaches the terminal: only the two paths do
    assert all("echo one && echo two" not in x for x in bash.typed)
    assert term.sent == []


@requires_bash
def test_a_cmd_tab_is_run_through_git_bash(monkeypatch, lockdir, tmp_path):
    bridge, term = make_tab(monkeypatch, lockdir, tmp_path, "cmd")
    bash = RealBash(monkeypatch, tmp_path)
    out = run(server.run_bash('echo one && echo "two"', session=TAB,
                              session_tag=TAG, timeout=10))
    assert "exit=0" in out and "one" in out and "two" in out
    launch = bash.typed[0]
    assert launch.startswith('"') and launch.count('"') == 4
    assert "echo one" not in launch
    assert bash.typed[-1].startswith("cd /d ")


@requires_bash
def test_a_fish_tab_is_run_through_git_bash(monkeypatch, lockdir, tmp_path):
    """fish has no `&&` at all; the line still runs with bash semantics."""
    bridge, term = make_tab(monkeypatch, lockdir, tmp_path, "fish")
    bash = RealBash(monkeypatch, tmp_path)
    out = run(server.run_bash("echo one && echo two", session=TAB,
                              session_tag=TAG, timeout=10))
    assert "exit=0" in out and "one" in out and "two" in out
    launch = bash.typed[0]
    assert launch.startswith("'") and "command.sh'" in launch
    assert bash.typed[-1].startswith("cd '")


def test_an_unidentified_shell_is_not_run(monkeypatch, lockdir, tmp_path):
    bridge, term = make_tab(monkeypatch, lockdir, tmp_path, "posix")
    server._write_shell(TAB, {"kind": "unknown", "reason": "probe matched nothing",
                              "evidence": "", "at": 0})
    with pytest.raises(RuntimeError, match="could not identify the shell"):
        run(server.run_bash("echo hi", session=TAB, session_tag=TAG))
    assert term.sent == []


def test_a_remote_non_posix_tab_is_refused_not_run_locally(monkeypatch, lockdir,
                                                           tmp_path):
    """Git Bash is on THIS machine. A remote PowerShell tab would otherwise run the
    line on the wrong computer."""
    bridge, term = make_tab(monkeypatch, lockdir, tmp_path, "powershell",
                            protocol="ssh")
    with pytest.raises(ValueError, match="REMOTE"):
        run(server.run_bash("echo hi", session=TAB, session_tag=TAG))
    assert term.sent == []


# ---- call forms -------------------------------------------------------------

@requires_bash
def test_a_tag_reuses_its_idle_tab(monkeypatch, lockdir, tmp_path):
    bridge, term = make_tab(monkeypatch, lockdir, tmp_path, "powershell")
    bash = RealBash(monkeypatch, tmp_path)
    out = run(server.run_bash("echo hi", session_tag=TAG, timeout=10))
    assert "exit=0" in out and "hi" in out
    assert set(bridge.terms) == {TAB}          # no new tab was opened
    assert bash.scripts


@requires_bash
def test_a_tag_with_no_tab_opens_a_local_one(monkeypatch, lockdir, tmp_path):
    user = FakeTerm("cccc3333-0000-0000-0000-000000000003", name="web-1",
                    protocol="ssh", prompt="u@web $")
    bridge = FakeBridge([user])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    monkeypatch.setattr(server, "XFER_DIR", tmp_path / "files")
    bash = RealBash(monkeypatch, tmp_path)
    out = run(server.run_bash("echo hi", session_tag=TAG, timeout=10))
    assert "exit=0" in out
    opened = [t for tid, t in bridge.terms.items() if tid != user.id]
    assert len(opened) == 1
    assert (server._read_opened(opened[0].id) or {}).get("tag") == TAG


def test_a_named_tab_must_be_claimed_by_this_tag(monkeypatch, lockdir, tmp_path):
    bridge, term = make_tab(monkeypatch, lockdir, tmp_path, "powershell",
                            claimed=False)
    with pytest.raises(RuntimeError, match="not claimed"):
        run(server.run_bash("echo hi", session=TAB, session_tag=TAG))
    assert term.sent == []


@requires_bash
def test_an_untagged_call_uses_and_closes_a_temporary_tab(monkeypatch, lockdir,
                                                           tmp_path):
    user = FakeTerm("cccc3333-0000-0000-0000-000000000003", name="web-1",
                    protocol="ssh", prompt="u@web $")
    bridge = FakeBridge([user])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    monkeypatch.setattr(server, "XFER_DIR", tmp_path / "files")
    RealBash(monkeypatch, tmp_path)
    before = set(bridge.terms)
    out = run(server.run_bash("echo one && echo two"))
    assert "exit=0" in out and "one" in out and "two" in out
    assert set(bridge.terms) == before          # the temporary tab is gone
    assert bridge.closed


def test_untagged_with_a_session_is_refused():
    with pytest.raises(RuntimeError, match="session_tag"):
        run(server.run_bash("echo hi", session=TAB))


# ---- what bash receives -----------------------------------------------------

@requires_bash
def test_a_failing_left_side_stops_the_right_side(monkeypatch, lockdir, tmp_path):
    bridge, term = make_tab(monkeypatch, lockdir, tmp_path, "powershell")
    RealBash(monkeypatch, tmp_path)
    out = run(server.run_bash("echo one && false && echo two", session=TAB,
                              session_tag=TAG, timeout=10))
    assert "one" in out and "two" not in out and "exit=1" in out
    out = run(server.run_bash("false || echo fallback", session=TAB,
                              session_tag=TAG, timeout=10))
    assert "fallback" in out and "exit=0" in out


@requires_bash
def test_exit_is_returned_as_the_calls_exit_code(monkeypatch, lockdir, tmp_path):
    bridge, term = make_tab(monkeypatch, lockdir, tmp_path, "powershell")
    RealBash(monkeypatch, tmp_path)
    out = run(server.run_bash("exit 7", session=TAB, session_tag=TAG, timeout=10))
    assert out.startswith("[Local Terminal] exit=7")


@requires_bash
def test_a_pipe_a_redirection_and_a_substitution_are_bash_grammar(monkeypatch,
                                                                  lockdir, tmp_path):
    bridge, term = make_tab(monkeypatch, lockdir, tmp_path, "powershell")
    work = tmp_path / "work"
    work.mkdir()
    RealBash(monkeypatch, tmp_path)
    command = (f"cd {shlex.quote(work.as_posix())} && "
               "echo one | tr a-z A-Z > out.txt && cat out.txt && "
               'echo "$(printf two)"')
    out = run(server.run_bash(command, session=TAB, session_tag=TAG, timeout=10))
    assert "ONE" in out and "two" in out and "exit=0" in out
    assert (work / "out.txt").read_text().strip() == "ONE"


@requires_bash
def test_quotes_dollars_backslashes_chinese_and_bang_reach_bash_unchanged(
        monkeypatch, lockdir, tmp_path):
    """PowerShell would interpolate `$HOME` inside double quotes and re-quote the rest.
    The line travels as a file, so bash sees exactly these bytes and nobody else does."""
    bridge, term = make_tab(monkeypatch, lockdir, tmp_path, "powershell")
    bash = RealBash(monkeypatch, tmp_path)
    command = "printf '%s\\n' '$HOME \"quoted\" \\ ! 中文'"
    out = run(server.run_bash(command, session=TAB, session_tag=TAG, timeout=10))
    assert '$HOME "quoted" \\ ! 中文' in out
    assert bash.scripts[0].decode("utf-8").splitlines()[3] == command
    assert all("$HOME" not in x and "中文" not in x for x in bash.typed)


@requires_bash
def test_a_missing_command_is_bashs_127(monkeypatch, lockdir, tmp_path):
    bridge, term = make_tab(monkeypatch, lockdir, tmp_path, "powershell")
    RealBash(monkeypatch, tmp_path)
    out = run(server.run_bash("definitely-not-a-command-xyz", session=TAB,
                              session_tag=TAG, timeout=10))
    assert "exit=127" in out


@pytest.mark.parametrize("bad", ["echo a\necho b", "echo a\recho b"])
def test_a_newline_is_refused_and_points_at_run_script(bad):
    with pytest.raises(ValueError, match=re.escape('run_script(interpreter="bash")')):
        run(server.run_bash(bad, session_tag=TAG))


def test_a_command_that_does_not_finish_times_out_and_blocks_the_tab(monkeypatch,
                                                                     lockdir,
                                                                     tmp_path):
    bridge, term = make_tab(monkeypatch, lockdir, tmp_path, "powershell")

    def never_finishes(cmd, mark):
        term.ran.append(cmd)
        term.lines.append("still working")

    term._execute = never_finishes
    out = run(server.run_bash("sleep 99", session=TAB, session_tag=TAG, timeout=1))
    assert "status=timeout" in out and "blocked" in out
    assert server._dirty_reason(TAB)
    with pytest.raises(RuntimeError, match="blocked"):
        run(server.run_bash("echo next", session=TAB, session_tag=TAG, timeout=1))
    assert len(term.ran) == 1                   # nothing typed into the running program
    assert "unblocked" in run(server.send_key("ctrl-c", session=TAB,
                                              session_tag=TAG))


# ---- the tab's working directory -------------------------------------------

@requires_bash
def test_a_git_bash_run_moves_the_tab_to_where_bash_ended(monkeypatch, lockdir,
                                                          tmp_path):
    bridge, term = make_tab(monkeypatch, lockdir, tmp_path, "powershell")
    start = tmp_path / "start"
    start.mkdir()
    dest = tmp_path / "dest"
    dest.mkdir()
    bash = RealBash(monkeypatch, start)
    out = run(server.run_bash(f"cd {shlex.quote(dest.as_posix())}", session=TAB,
                              session_tag=TAG, timeout=10))
    assert "exit=0" in out
    assert bash.synced and Path(bash.synced[0]) == dest
    sync = bash.typed[-1]
    assert sync == server._cd_cmd("powershell", str(dest))
    # the next run_bash starts in that directory
    out = run(server.run_bash("pwd -W", session=TAB, session_tag=TAG, timeout=10))
    assert dest.as_posix() in out.replace("\\", "/")
    # and so does a run_command, which gets the same tab shell
    out = run(server.run_command("pwd", session=TAB, session_tag=TAG, timeout=10))
    assert str(dest) in out


# ---- sudo and a missing Git Bash -------------------------------------------

def test_sudo_on_a_posix_tab_behaves_like_run_command(monkeypatch, lockdir,
                                                      tmp_path):
    bridge, term = make_tab(monkeypatch, lockdir, tmp_path, "posix")
    term.sudo = "ok"
    term.outputs["id -u"] = ["0"]
    out = run(server.run_bash("id -u", session=TAB, session_tag=TAG, timeout=5,
                              sudo=True))
    assert "exit=0" in out and "0" in out
    assert term.ran[0].startswith("SUDO_PROMPT=") and term.ran[0].endswith("sudo -v")
    assert term.ran[-1] == "id -u"


def test_sudo_is_refused_on_a_non_posix_tab(monkeypatch, lockdir, tmp_path):
    bridge, term = make_tab(monkeypatch, lockdir, tmp_path, "powershell")
    with pytest.raises(ValueError, match="only supported on a POSIX shell"):
        run(server.run_bash("id -u", session=TAB, session_tag=TAG, sudo=True))
    assert term.sent == []


def test_a_missing_git_bash_says_to_install_it(monkeypatch, lockdir, tmp_path):
    bridge, term = make_tab(monkeypatch, lockdir, tmp_path, "powershell")
    monkeypatch.setattr(server, "_git_bash", lambda: None)
    with pytest.raises(ValueError) as e:
        run(server.run_bash("echo hi", session=TAB, session_tag=TAG, timeout=5))
    msg = str(e.value)
    assert "Install Git for Windows" in msg and "bash.exe" in msg
    assert "run_command" in msg
    assert term.sent == []