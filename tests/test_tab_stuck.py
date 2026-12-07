"""A tab stuck in a pager: escape it with q, fall back to ctrl-c, and close an own tab
when neither works. Also the pager-disabling environment prefix on POSIX commands.

These tests pass their own session_tag (the module is not in LEGACY_TAG_MODULES).
"""
import re
from pathlib import Path

import pytest

import server
from conftest import FakeBridge, FakeTerm, run

NO_DEFAULT_SESSION_TAG = True

TAG = "stuck"
PREFIX = "cc"
OWN = "aaaa1111-0000-0000-0000-000000000001"
EXTRA = "bbbb2222-0000-0000-0000-000000000002"
USER = "cccc3333-0000-0000-0000-000000000003"
ENV_KEYS = ("TERMIUS_CLIENT", "CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "DSH_SESSION_ID")


def set_prefix(monkeypatch, prefix=PREFIX):
    for name in ENV_KEYS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TERMIUS_CLIENT", prefix)
    assert server._client_prefix() == prefix


class PagerTerm(FakeTerm):
    """A FakeTerm whose `pager_cmd` opens less and leaves the ':' cursor on screen.

    q leaves a real pager; ctrl-c is ignored by default. Both flags are what the tests
    vary: a pager with a working q, one that only answers ctrl-c, and one that answers
    neither.
    """

    def __init__(self, *args, pager_cmd="git log", q_works=True,
                 ctrl_c_works=False, pager_lines=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.pager_cmd = pager_cmd
        self.q_works = q_works
        self.ctrl_c_works = ctrl_c_works
        self.pager_lines = list(pager_lines or ["commit 1", "commit 2", "~", "~", ":"])
        self.in_pager = False
        self.pager_mark = None
        self.pager_rc = 0

    def _execute(self, cmd, mark):
        if cmd == self.pager_cmd:
            self.ran.append(cmd)
            self.lines += self.pager_lines
            self.in_pager = True
            self.pager_mark, self.pager_rc = mark, 0
            return
        super()._execute(cmd, mark)

    def stay_in_pager(self):
        self.lines += self.pager_lines
        self.in_pager = True

    def input(self, data):
        if self.in_pager:
            self.sent.append(data)
            if (data == "q" and self.q_works) or (data == "\x03" and self.ctrl_c_works):
                self.in_pager = False
                mark, rc = self.pager_mark, self.pager_rc
                self.pager_mark = None
                if mark:
                    self._finish(mark, rc)
                else:
                    self.lines.append(self.prompt + " ")
            return
        super().input(data)


class PowerShellTerm(FakeTerm):
    """A PowerShell tab whose environment persists between commands, as the real one does.

    The server wraps each command in PS_PREFIX ... PS_MIDDLE before typing it; this fake
    unwraps that wrapper and prints the exit-code marker. `git log` opens a pager unless
    the one-time pager setup already ran in this tab.
    """

    def __init__(self, *args, pager_cmd="git log", **kwargs):
        super().__init__(*args, **kwargs)
        self.pager_cmd = pager_cmd
        self.pager_env_set = False
        self.setup_runs = 0
        self.in_pager = False
        self.pager_mark = None

    def _submit(self, typed):
        m = re.search(r"(kcrc-[0-9a-f]+)=", typed)
        mark = m.group(1) if m else None
        if typed.startswith(server.PS_PREFIX) and server.PS_MIDDLE in typed:
            inner = typed[len(server.PS_PREFIX):typed.index(server.PS_MIDDLE)]
            self._execute(inner, mark)
            return
        super()._submit(typed)

    def _execute(self, cmd, mark):
        if cmd == server._pager_setup_cmd("powershell"):
            self.setup_runs += 1
            self.pager_env_set = True
            self._finish(mark, 0)
            return
        if self.pager_cmd and cmd == self.pager_cmd and not self.pager_env_set:
            self.ran.append(cmd)
            self.lines += ["commit 1", "commit 2", ":"]
            self.in_pager = True
            self.pager_mark = mark
            return
        super()._execute(cmd, mark)

    def input(self, data):
        if self.in_pager:
            self.sent.append(data)
            if data == "q":
                self.in_pager = False
                mark = self.pager_mark
                self.pager_mark = None
                if mark:
                    self._finish(mark, 0)
                else:
                    self.lines.append(self.prompt + " ")
            return
        super().input(data)


def make(monkeypatch, lockdir, *tabs):
    bridge = FakeBridge(list(tabs))
    monkeypatch.setattr(server, "Page", lambda: bridge)
    return bridge


def own(tab, primary=False):
    server._mark_opened(tab.id, title=f"{PREFIX}-{TAG}", tag=TAG, client=PREFIX)
    if primary:
        rec = server._read_opened(tab.id)
        rec["primary"] = True
        server._write_json(server._opened_path(tab.id), rec, ".otmp")
    server._write_claim(tab.id, tag=TAG, client=PREFIX)


def powershell(tab):
    """Re-seed the fake shell cache after FakeBridge seeded it as POSIX."""
    server._write_shell(tab.id, {"kind": "powershell", "family": "powershell",
                                 "version": "test", "evidence": "(fake powershell)"})


# ---- R8: automatic pager escape -------------------------------------------

def test_a_pager_is_left_with_q_and_the_tab_is_unblocked(monkeypatch, lockdir):
    set_prefix(monkeypatch)
    term = PagerTerm(OWN, name="own", prompt="me@box $")
    bridge = make(monkeypatch, lockdir, term)
    own(term)

    out = run(server.run_command("git log", timeout=3, session_tag=TAG))

    assert "status=returned" in out
    assert "pager" in out and "incomplete" in out
    assert "q" in term.sent
    assert server._dirty_reason(term.id) is None
    assert term.id in bridge.terms


def test_ctrl_c_is_tried_when_q_does_not_work(monkeypatch, lockdir):
    set_prefix(monkeypatch)
    term = PagerTerm(OWN, name="own", prompt="me@box $",
                     q_works=False, ctrl_c_works=True)
    make(monkeypatch, lockdir, term)
    own(term)

    # 3s lets _run_locked see the stable ':' cursor and return waiting-for-input;
    # that is the status that gets the full q -> ctrl-c ladder.
    out = run(server.run_command("git log", timeout=3, session_tag=TAG))

    assert "status=returned" in out
    assert "q" in term.sent and "\x03" in term.sent
    assert server._dirty_reason(term.id) is None


# ---- timeout: one conservative q, never ctrl-c / close ---------------------

def test_a_timeout_with_only_filler_rows_is_left_alone(monkeypatch, lockdir):
    """Two '~' rows are not enough: build output can contain them. A timeout must send
    no key, interrupt nothing and close nothing."""
    set_prefix(monkeypatch)
    term = FakeTerm(OWN, name="own", prompt="me@box $")
    bridge = make(monkeypatch, lockdir, term)
    own(term)

    def still_building(cmd, mark):
        term.ran.append(cmd)
        term.lines += ["building module 1", "~", "~"]

    term._execute = still_building

    out = run(server.run_command("npm install", timeout=1, session_tag=TAG))

    assert "status=timeout" in out and "blocked" in out
    assert "q" not in term.sent and "\x03" not in term.sent
    assert term.id in bridge.terms
    assert server._dirty_reason(term.id)


def test_a_timeout_with_a_strong_pager_marker_gets_one_q(monkeypatch, lockdir):
    set_prefix(monkeypatch)
    term = PagerTerm(OWN, name="own", prompt="me@box $", pager_cmd="npm install",
                     pager_lines=["installing...", "(END)"])
    bridge = make(monkeypatch, lockdir, term)
    own(term)

    out = run(server.run_command("npm install", timeout=1, session_tag=TAG))

    assert "status=returned" in out and "pager" in out
    assert "q" in term.sent
    assert "\x03" not in term.sent
    assert term.id in bridge.terms
    assert server._dirty_reason(term.id) is None


def test_a_timeout_pager_whose_q_fails_is_not_interrupted_or_closed(monkeypatch,
                                                                   lockdir):
    set_prefix(monkeypatch)
    term = PagerTerm(OWN, name="own", prompt="me@box $", pager_cmd="npm install",
                     pager_lines=["installing...", "(END)"],
                     q_works=False, ctrl_c_works=True)
    bridge = make(monkeypatch, lockdir, term)
    own(term)

    out = run(server.run_command("npm install", timeout=1, session_tag=TAG))

    assert "status=timeout" in out and "blocked" in out
    assert "q" in term.sent
    assert "\x03" not in term.sent
    assert term.id in bridge.terms
    assert server._dirty_reason(term.id)


# ---- R9: close what q and ctrl-c cannot recover ---------------------------

def test_an_own_extra_tab_is_closed_when_no_key_works(monkeypatch, lockdir):
    set_prefix(monkeypatch)
    primary = FakeTerm(OWN, name="primary", prompt="me@box $")
    extra = PagerTerm(EXTRA, name="extra", prompt="me@box $",
                      q_works=False, ctrl_c_works=False)
    bridge = make(monkeypatch, lockdir, primary, extra)
    own(primary, primary=True)
    own(extra)

    out = run(server.run_command("git log", session=extra.id[:8], timeout=3,
                                 session_tag=TAG))

    assert "CLOSED" in out
    assert extra.id not in bridge.terms
    assert server._read_opened(extra.id) is None
    assert server._read_opened(primary.id)["primary"] is True
    # the screen from before the close is part of the report
    assert "commit 1" in out and "last screen content" in out


def test_closing_the_primary_promotes_the_next_own_tab(monkeypatch, lockdir):
    set_prefix(monkeypatch)
    primary = PagerTerm(OWN, name="primary", prompt="me@box $",
                        q_works=False, ctrl_c_works=False)
    second = FakeTerm(EXTRA, name="second", prompt="me@box $")
    bridge = make(monkeypatch, lockdir, primary, second)
    own(primary, primary=True)
    own(second)

    out = run(server.run_command("git log", session=primary.id[:8], timeout=3,
                                 session_tag=TAG))

    assert "CLOSED" in out
    assert primary.id not in bridge.terms
    assert server._read_opened(second.id)["primary"] is True


def test_a_user_tab_is_never_closed_and_says_why(monkeypatch, lockdir):
    set_prefix(monkeypatch)
    user = PagerTerm(USER, name="Local Terminal", prompt="C:\\Users\\user>",
                     q_works=False, ctrl_c_works=False)
    bridge = make(monkeypatch, lockdir, user)
    server._write_claim(user.id, tag=TAG, client=PREFIX)     # claimed, not opened

    out = run(server.run_command("git log", session=user.id[:8], timeout=3,
                                 session_tag=TAG))

    assert "NOT closed" in out and "user" in out
    assert user.id in bridge.terms
    info = server._dirty_info(user.id)
    assert info and info.get("pager") is True


# ---- R10: a blocked tab accepts q / esc -----------------------------------

def test_send_key_q_is_allowed_while_blocked_and_unblocks(monkeypatch, lockdir):
    set_prefix(monkeypatch)
    term = PagerTerm(OWN, name="own", prompt="me@box $")
    make(monkeypatch, lockdir, term)
    own(term)
    term.stay_in_pager()
    server._mark_dirty(term.id, "the last command did not finish", pager=True)

    out = run(server.send_key("q", session=term.id[:8], session_tag=TAG))

    assert "unblocked" in out
    assert "q" in term.sent
    assert server._dirty_reason(term.id) is None


def test_ctrl_c_in_a_pager_falls_back_to_q(monkeypatch, lockdir):
    set_prefix(monkeypatch)
    term = PagerTerm(OWN, name="own", prompt="me@box $",
                     q_works=True, ctrl_c_works=False)
    make(monkeypatch, lockdir, term)
    own(term)
    term.stay_in_pager()
    server._mark_dirty(term.id, "the last command did not finish", pager=True)

    out = run(server.send_key("ctrl-c", session=term.id[:8], session_tag=TAG))

    assert "unblocked" in out
    assert "\x03" in term.sent and "q" in term.sent
    assert server._dirty_reason(term.id) is None


# ---- R11: the message names the key that works ----------------------------

def test_dirty_message_names_the_key_that_works(lockdir):
    s = {"id": "abcdef12-3456-7890-abcd-ef1234567890", "name": "t"}

    pager = server._dirty_message(s, "stuck", pager=True)
    other = server._dirty_message(s, "stuck", pager=False)

    assert "send_key('q'" in pager
    assert "send_key('ctrl-c'" not in pager
    assert "close_tab" in pager
    assert "send_key('ctrl-c'" in other
    assert "send_key('q'" not in other
    server._mark_dirty(s["id"], "stuck", pager=True)
    assert server._dirty_pager(s["id"]) is True


@pytest.mark.parametrize("lines", [
    ["out", ":"],
    ["out", "(END)"],
    ["lines 1-20/400", "x"],
    ["out", "--More--"],
    ["out", "~", "~"],
])
def test_pager_screens_are_recognised(lines):
    assert server._looks_like_pager({"lines": lines, "cursor_row": len(lines) - 1,
                                     "prompt_line": lines[-1]})


@pytest.mark.parametrize("lines", [
    ["out", ":"],
    ["out", "(END)"],
    ["lines 1-20/400", "x"],
    ["out", "--More--"],
])
def test_strong_pager_markers_work_without_the_weak_mode(lines):
    read = {"lines": lines, "cursor_row": len(lines) - 1, "prompt_line": lines[-1]}
    assert server._looks_like_pager(read, weak=False) is True
    assert server._looks_like_pager(read, weak=True) is True


def test_filler_rows_are_only_a_weak_pager_marker():
    read = {"lines": ["out", "~", "~"], "cursor_row": 2, "prompt_line": "~"}
    assert server._looks_like_pager(read, weak=True) is True
    assert server._looks_like_pager(read, weak=False) is False


# ---- R7: pager-disabling prefix -------------------------------------------

def test_the_prefix_does_not_change_output_or_exit_code(monkeypatch, lockdir):
    set_prefix(monkeypatch)
    term = FakeTerm(OWN, name="own", prompt="me@box $")
    make(monkeypatch, lockdir, term)
    own(term)
    term.outputs["echo hi"] = ["hi"]
    term.rcs["echo hi"] = 7

    out = run(server.run_command("echo hi", timeout=5, session_tag=TAG))

    assert "hi" in out and "exit=7" in out
    assert term.ran == ["echo hi"]
    assert term.sent[0].startswith(server.PAGER_ENV + " ")


def test_run_script_also_gets_the_prefix(monkeypatch, lockdir):
    set_prefix(monkeypatch)
    term = FakeTerm(OWN, name="own", prompt="me@box $")
    make(monkeypatch, lockdir, term)
    own(term)

    async def no_upload(p, s, data, remote, timeout):
        return "md5"

    monkeypatch.setattr(server, "_put_bytes", no_upload)

    out = run(server.run_script("echo hi\n", session=term.id[:8], interpreter="sh",
                                timeout=5, session_tag=TAG))

    assert "exit=0" in out
    assert any(x.startswith(server.PAGER_ENV + " sh /tmp/") for x in term.sent)


def test_sudo_commands_do_not_get_the_prefix(monkeypatch, lockdir):
    set_prefix(monkeypatch)
    term = FakeTerm(OWN, name="own", prompt="me@box $")
    make(monkeypatch, lockdir, term)
    own(term)
    term.outputs["id -u"] = ["0"]

    out = run(server.run_command("id -u", timeout=5, sudo=True, session_tag=TAG))

    assert "exit=0" in out and "0" in out
    assert term.ran[-1] == "id -u"
    assert all("PAGER=" not in chunk for chunk in term.sent)


def test_a_compound_command_is_not_prefixed(monkeypatch, lockdir):
    """`PAGER=cat ( ... )` is a syntax error, so compound commands stay untouched."""
    set_prefix(monkeypatch)
    term = FakeTerm(OWN, name="own", prompt="me@box $")
    make(monkeypatch, lockdir, term)
    own(term)
    term.outputs["( umask 077; echo hi )"] = ["hi"]

    out = run(server.run_command("( umask 077; echo hi )", timeout=5,
                                 session_tag=TAG))

    assert "hi" in out and "exit=0" in out
    assert term.ran == ["( umask 077; echo hi )"]
    assert not term.sent[0].startswith(server.PAGER_ENV)

# ---- Windows: PowerShell / cmd tabs and Git Bash scripts -------------------

def test_run_command_on_an_own_powershell_tab_does_not_page(monkeypatch, lockdir):
    set_prefix(monkeypatch)
    term = PowerShellTerm(OWN, name="own", prompt="PS C:\\>")
    make(monkeypatch, lockdir, term)
    powershell(term)
    own(term)
    term.outputs["git log"] = ["commit 1"]

    out = run(server.run_command("git log", timeout=5, session_tag=TAG))

    assert "exit=0" in out and "status=" not in out
    assert "q" not in term.sent
    assert term.pager_env_set is True
    assert sum("$env:PAGER" in chunk for chunk in term.sent) == 1
    # the caller's own command line stays clean: the setup was a separate line
    assert any("git log" in chunk and "$env:PAGER" not in chunk
               for chunk in term.sent)


def test_a_user_tab_is_not_given_the_pager_env(monkeypatch, lockdir):
    set_prefix(monkeypatch)
    user = PowerShellTerm(USER, name="Local Terminal", prompt="PS C:\\>",
                          pager_cmd=None)
    make(monkeypatch, lockdir, user)
    powershell(user)
    server._write_claim(user.id, tag=TAG, client=PREFIX)     # claimed, never opened
    user.outputs["git log"] = ["commit 1"]

    out = run(server.run_command("git log", session=user.id[:8], timeout=5,
                                 session_tag=TAG))

    assert "exit=0" in out
    assert not any("$env:PAGER" in chunk for chunk in user.sent)


def test_the_pager_env_is_set_once_per_tab(monkeypatch, lockdir):
    set_prefix(monkeypatch)
    term = PowerShellTerm(OWN, name="own", prompt="PS C:\\>")
    make(monkeypatch, lockdir, term)
    powershell(term)
    own(term)
    term.outputs["git log"] = ["commit 1"]

    run(server.run_command("git log", timeout=5, session_tag=TAG))
    run(server.run_command("git log", timeout=5, session_tag=TAG))

    assert term.setup_runs == 1
    assert sum("$env:PAGER" in chunk for chunk in term.sent) == 1
    assert term.ran == ["git log", "git log"]


def test_lost_ownership_state_is_not_guessed(monkeypatch, lockdir):
    set_prefix(monkeypatch)
    term = PowerShellTerm(OWN, name="own", prompt="PS C:\\>", pager_cmd=None)
    make(monkeypatch, lockdir, term)
    powershell(term)
    own(term)
    server._opened_path(term.id).unlink()          # what a reconnect can leave behind
    term.outputs["git log"] = ["commit 1"]

    out = run(server.run_command("git log", session=term.id[:8], timeout=5,
                                 session_tag=TAG))

    assert "exit=0" in out
    assert not any("$env:PAGER" in chunk for chunk in term.sent)


def test_bash_script_exports_pager_env_after_the_trap(tmp_path):
    script = server._bash_script("echo hi", tmp_path / "cwd.txt")
    lines = script.splitlines()
    export = f"export {server.PAGER_ENV}"
    assert export in lines
    assert lines.index(export) < lines.index("echo hi")
    assert any("trap" in line and "EXIT" in line for line in lines)
    assert lines[-1] == "echo hi"


def test_pager_setup_command_uses_the_shared_variables():
    ps = server._pager_setup_cmd("powershell")
    cmd = server._pager_setup_cmd("cmd")
    for name, value in (word.split("=", 1) for word in server.PAGER_ENV.split()):
        assert f"$env:{name}='{value}'" in ps
        assert f'set "{name}={value}"' in cmd


def test_run_script_bash_on_a_powershell_tab_exports_pager_env(monkeypatch, lockdir):
    set_prefix(monkeypatch)
    term = FakeTerm(OWN, name="own", prompt="PS C:\\>")
    make(monkeypatch, lockdir, term)
    powershell(term)
    own(term)
    wrappers = []

    async def capture(p, s, command, timeout, sudo=False, **kwargs):
        m = re.search(r"-File '([^']+)'", command)
        wrappers.append(Path(m.group(1)).read_text(encoding="utf-8-sig"))
        return {"status": "done", "rc": 0, "body": ["ok"]}

    monkeypatch.setattr(server, "_exec", capture)

    out = run(server.run_script("echo hi\n", session=term.id[:8], interpreter="bash",
                                timeout=5, session_tag=TAG))

    assert "exit=0" in out
    assert "$env:PAGER = 'cat'" in wrappers[0]
    assert "$env:GIT_PAGER = 'cat'" in wrappers[0]
    assert "$env:LESS = 'FRX'" in wrappers[0]
