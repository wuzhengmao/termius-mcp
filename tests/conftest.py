"""Shared fixtures: an isolated lock directory, and a fake Termius that stands in for
the CDP bridge so the tools can be exercised without Termius running."""
import asyncio
import functools
import hashlib
import inspect
import os
import re
import shlex
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server  # noqa: E402


TEST_SESSION_TAG = "pytest"

# These test modules were written against the old process-identity model. They are
# exercised as one persistent tag so their coverage still applies. New tests (including
# the tag-isolation suite and any external acceptance suite) are NOT auto-tagged: they
# must exercise both tagged and untagged behaviour explicitly.
LEGACY_TAG_MODULES = {
    "test_claims_and_locks.py", "test_close_tabs.py", "test_connect.py",
    "test_files.py", "test_filters.py", "test_host_refs.py", "test_hygiene.py",
    "test_multi_window.py", "test_open_local_tab.py", "test_run_on_host.py",
    "test_run_on_host_reuse.py", "test_run_script_local.py", "test_sftp_transfer.py",
    "test_shell_detection.py", "test_tab_reuse_naming.py", "test_tools.py",
    "test_windows_files.py", "test_windows_locks.py", "test_windows_origin.py",
}

TOOL_NAMES = (
    "list_hosts", "connect_host", "open_local_tab", "run_on_host", "put_file",
    "get_file", "run_script", "list_keychain", "list_terminal_sessions",
    "claim_terminal", "release_terminal", "rename_tab", "close_tab", "close_all",
    "close_extra_tabs",
    "read_terminal", "send_text", "send_key", "run_command", "run_bash",
    "shell_info", "reset_shell",
)


@pytest.fixture(autouse=True)
def _tmux_off(monkeypatch):
    """Existing tests model plain tabs. Auto tmux hosting is opt-in there; the tmux
    suite sets TERMIUS_TMUX=auto itself. This keeps every pre-tmux assertion about
    exactly what was typed intact."""
    monkeypatch.setenv("TERMIUS_TMUX", "off")
    yield


@pytest.fixture(autouse=True)
def _default_session_tag(monkeypatch, request):
    """The pre-tag suite exercises one persistent agent identity. Give it one.

    Tests that assert tag isolation (tests/test_session_tag.py) set
    NO_DEFAULT_SESSION_TAG = True and pass or omit tags themselves.
    """
    if getattr(request.module, "NO_DEFAULT_SESSION_TAG", False):
        yield
        return
    if Path(str(request.node.fspath)).name not in LEGACY_TAG_MODULES:
        yield
        return

    for name in TOOL_NAMES:
        fn = getattr(server, name)
        if "session_tag" not in fn.__code__.co_varnames[:fn.__code__.co_argcount]:
            continue

        @functools.wraps(fn)
        async def wrapper(*args, __fn=fn, **kwargs):
            if "session_tag" not in kwargs:
                kwargs["session_tag"] = TEST_SESSION_TAG
            return await __fn(*args, **kwargs)

        monkeypatch.setattr(server, name, wrapper)

    orig_mark = server._mark_opened

    def mark_opened(tab_id, target=None, title=None, tag=None, temp=None,
                    client=None):
        # A temp marker has temp= but no tag; leave it exactly as the caller asked.
        if tag is None and temp is None:
            tag = TEST_SESSION_TAG
        return orig_mark(tab_id, target, title, tag, temp, client)

    monkeypatch.setattr(server, "_mark_opened", mark_opened)

    orig_write = server._write_claim

    def write_claim(tab_id, since=None, tag=None, temp=None, client=None):
        return orig_write(tab_id, since,
                          TEST_SESSION_TAG if tag is None else tag, temp, client)

    monkeypatch.setattr(server, "_write_claim", write_claim)

    orig_mine = server._mine

    def mine(claim, tag=None, client=None):
        return orig_mine(claim, TEST_SESSION_TAG if tag is None else tag, client)

    monkeypatch.setattr(server, "_mine", mine)

    orig_require = server._require_claim

    def require_claim(s, tag=None):
        return orig_require(s, TEST_SESSION_TAG if tag is None else tag)

    monkeypatch.setattr(server, "_require_claim", require_claim)

    orig_sweep = server._sweep_markers

    def sweep(sessions, partial=False, tag=None):
        return orig_sweep(sessions, partial,
                          TEST_SESSION_TAG if tag is None else tag)

    monkeypatch.setattr(server, "_sweep_markers", sweep)
    yield


def run(coro):
    return asyncio.run(coro)


RC_TAIL = re.compile(r"; printf '\\n(kcrc-[0-9a-f]+)=%s\\n' \$\?\s*$")
RC_BG = re.compile(r" printf '\\n(kcrc-[0-9a-f]+)=%s\\n' \$\?\s*$")


def _strip_pager(cmd):
    """The server puts pager-disabling assignments in front of a POSIX command. The fake
    tab models the shell, which runs that command with the assignments applied, so the
    recorded command is the bare one; the raw prefix is still visible in `term.sent`."""
    prefix = server.PAGER_ENV + " "
    return cmd[len(prefix):] if cmd.startswith(prefix) else cmd


def _split_rc(typed):
    """(the command itself, the exit-code marker the server asked for or None)."""
    m = RC_TAIL.search(typed) or RC_BG.search(typed)
    if m:
        return _strip_pager(typed[:m.start()]), m.group(1)
    return _strip_pager(typed), None


def _split_sudo(cmd):
    """How this server spells sudo: ('preauth', prompt marker) for the validation step,
    ('run', inner command) for the command that runs as root, else (None, None)."""
    try:
        t = shlex.split(cmd)
    except ValueError:
        return None, None
    if len(t) == 3 and t[0].startswith("SUDO_PROMPT=") and t[1:] == ["sudo", "-v"]:
        return "preauth", t[0][len("SUDO_PROMPT="):]
    if len(t) >= 6 and t[0] == "sudo" and t[1] == "-n" and t[2:5] == ["--", "sh", "-c"]:
        return "run", t[5]
    return None, None


class FakeTerm:
    """One terminal tab. `input()` mimics a shell: typed text lands on the prompt
    line, "\\r" runs it. `busy=True` models a foreground command that has not
    returned (the cursor line is empty, no prompt).

    It models the two things the server adds to a command line: the exit-code suffix
    (`outputs` is keyed by the bare command, `rcs` gives it a code) and sudo, which is
    two commands -- `sudo -v` to validate, then the command under `sudo -n`.
    `sudo="ok"` prompts once and then validates, `sudo="bad"` keeps re-prompting,
    `sudo=None` is a NOPASSWD host that never prompts."""

    def __init__(self, tab_id, name="Local Terminal", protocol="local", prompt="me@box %"):
        self.id, self.name, self.protocol, self.prompt = tab_id, name, protocol, prompt
        self.lines = [prompt + " "]
        self.busy = False
        self.on_read = None
        self.sent = []                     # every chunk the SERVER wrote via input()
        self.renderer_typed = []           # what the renderer typed by itself (password)
        self.outputs = {}                  # bare command -> output lines
        self.rcs = {}                      # bare command -> exit code (default 0)
        self.ran = []                      # bare commands that actually executed
        self.sudo = None                   # None = sudo needs no password
        self.sudo_ok = False               # a password was accepted in this tab
        self.sudo_mark = None              # prompt currently on screen, if any
        self.sudo_prompt_prefix = ""       # text sudo's prompt is preceded by on its line
        self.sudo_delay = 0                # reads PAM takes to accept the password
        self.pending = None                # (what is waiting, rc marker)
        self.finish_after = None           # seconds: finish this command later

    @property
    def cursor_row(self):
        return len(self.lines) - 1

    def input(self, data):
        self.sent.append(data)
        if data == "\r":
            self._submit(self.lines[-1][len(self.prompt) + 1:])
        elif data == "\x15":
            self.lines[-1] = self.prompt + " "
        elif data == "\x03":
            self.pending, self.sudo_mark = None, None
            self.lines.append("^C")
            self.lines.append(self.prompt + " ")
        else:
            self.lines[-1] += data

    def _submit(self, typed):
        cmd, mark = _split_rc(typed)
        kind, payload = _split_sudo(cmd)
        if kind == "preauth":
            self.ran.append(cmd)
            if not self.sudo:                       # NOPASSWD: validates silently
                self.sudo_ok = True
                return self._finish(mark, 0)
            if self.sudo == "pam":
                # sudoers kept PAM's own prompt (passprompt_override off), or a PAM
                # module is asking for something else entirely. SUDO_PROMPT never
                # appears, so there is nothing this server may answer.
                self.lines.append("OTP> ")
                return
            self.sudo_mark, self.pending = payload, ("preauth", mark)
            # sudo prints the prompt with no newline, so whatever was already on that
            # line stays in front of it
            self.lines.append(self.sudo_prompt_prefix + payload)
            return
        if kind == "run":
            if self.sudo and not self.sudo_ok:      # -n never prompts
                self.ran.append(cmd)
                self.lines.append("sudo: a password is required")
                return self._finish(mark, 1)
            return self._execute(payload, mark)
        self._execute(cmd, mark)

    def _finish(self, mark, rc):
        if mark:
            self.lines += ["", f"{mark}={rc}"]
        self.lines.append(self.prompt + " ")

    def _execute(self, cmd, mark):
        self.ran.append(cmd)
        self.lines += self.outputs.get(cmd, [])
        if self.finish_after is not None:
            # A long-running command: its output is already on screen, but the exit-code
            # marker only arrives later, which is exactly what a background job models.
            loop = asyncio.get_running_loop()
            loop.call_later(self.finish_after,
                            lambda: self._finish(mark, self.rcs.get(cmd, 0)))
            return
        self._finish(mark, self.rcs.get(cmd, 0))

    def answer_password(self, password):
        """What the bridge does inside Termius: type the saved password + Enter. It goes
        in through the renderer, not through the server's own input calls, which is why
        it is recorded apart from `sent`."""
        self.renderer_typed.append(password)
        if self.sudo == "bad":
            self.lines += ["Sorry, try again.", self.sudo_mark]
            return
        kind, mark = self.pending
        self.pending, self.sudo_mark = None, None
        if self.sudo_delay:
            # What a real host does: the password is not echoed, Enter leaves a blank
            # line that gets trimmed away, and sudo's prompt stays the last line on
            # screen while PAM (or LDAP behind it) is still deciding.
            self.lines.append("")
            left = {"n": self.sudo_delay}

            def accept(t):
                left["n"] -= 1
                if left["n"] <= 0:
                    t.on_read = None
                    if kind == "preauth":
                        t.sudo_ok = True
                    t._finish(mark, 0)
            self.on_read = accept
            return
        if kind == "preauth":
            self.sudo_ok = True
            self._finish(mark, 0)


class ShellTerm(FakeTerm):
    """A tab whose commands REALLY run, through /bin/sh on this machine, INCLUDING the
    exit-code suffix the server appends. The "remote host" is the local machine, so the
    exact command strings the server types (base64 decode spellings, md5 fallbacks,
    wc -c, redirections) and the marker line itself are produced by a real shell instead
    of by a model that agrees with the server by construction."""

    def _submit(self, typed):
        self.ran.append(_split_rc(typed)[0])
        r = subprocess.run(["/bin/sh", "-c", typed], capture_output=True, text=True)
        self.lines += (r.stdout + r.stderr).splitlines()
        self.lines.append(self.prompt + " ")


class FakeBridge:
    """Quacks like server.Page for the tools (call(fn, *args))."""

    PASSWORD = "Hunter2-VAULT-ONLY-IN-THE-RENDERER"

    def __init__(self, terms, windows=1):
        self.terms = {t.id: t for t in terms}
        self.windows = windows
        self.active = terms[0].id
        self.password = self.PASSWORD
        # SFTP is a separate channel from the terminal: these tests call it through the
        # bridge and assert that nothing was typed into the tab.
        self.sftp_calls = []
        self.sftp_put_md5 = None       # override for corruption tests
        self.sftp_get_md5 = None
        self.sftp_disabled = False
        self.closed = []               # tab ids closeTab() removed
        self.titles = {}               # tab id -> title set through renameTab()
        self.rename_calls = []         # (tab id, title), in order
        # The existing end-to-end tests describe a tab whose shell was already identified
        # (what a reused tab looks like). Seeding the cache keeps their `sent` / `ran`
        # assertions about the caller's command only; test_shell_detection.py clears it
        # to exercise the probe itself. Only under the isolated test lock dir, never in
        # the real state directory.
        for t in terms:
            self._seed_shell(t)

    def _seed_shell(self, t):
        if server.LOCK_DIR == server._DEFAULT_LOCK_DIR:
            return
        try:
            server._write_shell(t.id, {"kind": "posix", "family": "sh",
                                       "version": "test", "at": time.time(),
                                       "evidence": "(seeded by the test fixture)"})
        except OSError:
            pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def call(self, fn, *args):
        result = getattr(self, "_" + fn)(*args)
        if inspect.isawaitable(result):
            result = await result
        return result

    def _sessions(self):
        return [{"id": t.id, "title": t.name, "name": t.name, "protocol": t.protocol,
                 "host": None, "host_local_id": getattr(t, "host_local_id", None),
                 "address": None, "connected": True,
                 "active": t.id == self.active, "rendered": True, "via": "pool",
                 "mounted": True} for t in self.terms.values()]

    def _read(self, tid, start=None):
        t = self.terms[tid]
        if t.on_read:
            t.on_read(t)                   # simulate a program still drawing
        top = 0 if start is None else start
        last = t.lines[-1]
        # a busy terminal has an empty cursor line
        lines = t.lines[top:] if not t.busy else t.lines[top:] + [""]
        return {"lines": lines, "prompt_row": t.cursor_row,
                "prompt_line": "" if t.busy else last,
                "before_cursor": "" if t.busy else last,   # cursor sits at the end of the line
                "cursor_x": 0 if t.busy else len(last),
                "cursor_row": t.cursor_row + (1 if t.busy else 0), "cols": 120}

    def _scrollback(self, tid):
        return {"lines": list(self.terms[tid].lines)}

    def _input(self, tid, data):
        self.terms[tid].input(data)
        return True

    # ---- SFTP ---------------------------------------------------------------
    # The fake "remote host" is this machine's filesystem, so a test can use a tmp_path
    # as the remote path. Nothing here goes through the terminal.
    def _sftp_check(self, tid):
        if self.sftp_disabled:
            raise RuntimeError("SFTP subsystem is not available")
        t = self.terms[tid]
        if t.protocol != "ssh":
            raise RuntimeError(f"SFTP needs an SSH tab; this tab is {t.protocol}")

    def _sftpStat(self, tid, remote_path, timeout):
        self._sftp_check(tid)
        self.sftp_calls.append(("stat", remote_path))
        p = Path(remote_path)
        if not p.exists():
            raise RuntimeError(f"no such file: {remote_path}")
        st = p.stat()
        return {"size": st.st_size, "mode": st.st_mode & 0o777}

    def _sftpPut(self, tid, local_path, remote_path, mode, expected_size, timeout, key=None):
        self._sftp_check(tid)
        self.sftp_calls.append(("put", remote_path))
        data = Path(local_path).read_bytes()
        if expected_size is not None and len(data) != expected_size:
            raise RuntimeError(f"local file is {len(data)} bytes, expected {expected_size}")
        dst = Path(remote_path)
        existed = dst.exists()
        try:
            dst.write_bytes(data)
        except OSError as e:
            raise RuntimeError(str(e)) from None
        if mode is not None:
            os.chmod(dst, mode)
        elif not existed:
            # The real SFTP write stream opens a new file 0600; a pre-existing file keeps
            # its mode (the same rule the old umask-077 terminal path had).
            os.chmod(dst, 0o600)
        md5 = self.sftp_put_md5 or hashlib.md5(data).hexdigest()
        return {"size": len(data), "md5": md5}

    def _sftpGet(self, tid, remote_path, local_path, expected_size, max_bytes, timeout):
        self._sftp_check(tid)
        self.sftp_calls.append(("get", remote_path))
        src = Path(remote_path)
        if not src.exists():
            raise RuntimeError(f"no such file: {remote_path}")
        full = src.read_bytes()
        if max_bytes is not None and len(full) > max_bytes:
            raise RuntimeError(f"remote file is {len(full)} bytes, over max_bytes={max_bytes}")
        want = len(full) if expected_size is None else expected_size
        if len(full) < want:
            raise RuntimeError(f"remote file shrank from {want} to {len(full)} bytes")
        data = full[:want]                  # first-n semantics for a growing log
        Path(local_path).write_bytes(data)
        os.chmod(local_path, 0o600)
        md5 = self.sftp_get_md5 or hashlib.md5(data).hexdigest()
        return {"size": len(data), "md5": md5, "remote_size": len(full)}

    def _sftpUnlink(self, tid, remote_path, timeout):
        self._sftp_check(tid)
        self.sftp_calls.append(("unlink", remote_path))
        Path(remote_path).unlink(missing_ok=True)
        return True

    def _openLocalTab(self):
        """A new Local Terminal tab: a fresh FakeTerm, never an existing one."""
        n = len([t for t in self.terms.values() if t.protocol == "local"]) + 1
        tid = str(uuid.uuid4())
        t = FakeTerm(tid, name=f"Local Terminal ({n})", protocol="local",
                     prompt="PS C:\\Users\\me>")
        self.terms[tid] = t
        self.active = tid
        if server.LOCK_DIR != server._DEFAULT_LOCK_DIR:
            server._write_shell(tid, {"kind": "powershell", "family": "powershell",
                                      "version": "test", "at": time.time(),
                                      "evidence": "(fake local)"})
        return {"id": tid, "name": t.name}

    def _renameTab(self, tid, title):
        """Real Termius updates the tab bar and session title; the fake records the title
        without changing the tab's name, so tests that locate a tab by its original host
        label keep working. Naming tests read `titles`."""
        if tid not in self.terms:
            raise RuntimeError(f"tab {str(tid)[:8]} is not open in Termius")
        if not title:
            raise RuntimeError("the new tab title is empty")
        self.titles[tid] = title
        self.rename_calls.append((tid, title))
        return {"id": tid, "path": f"/tabs/terminals/{tid}", "title": title}

    def _closeTab(self, tid):
        """Termius removed the tab from state.terminal.all/tabs; the fake removes it from
        the live session map, which is what sessions() reads."""
        if tid not in self.terms:
            raise RuntimeError(f"tab {str(tid)[:8]} is not open in Termius")
        del self.terms[tid]
        if self.active == tid:
            self.active = next(iter(self.terms), None)
        self.closed.append(tid)
        return {"id": tid, "path": f"/tabs/terminals/{tid}"}

    def _typeHostPassword(self, tid):
        """Stands in for the bridge: types the vault password inside the renderer and
        returns no secret. The password is a real string here, so a test can assert that
        this exact value never appears in what the server typed or returned -- searching
        for the word "password" would pass no matter what leaked. `no_password` models a
        key-only host."""
        if getattr(self, "no_password", False):
            raise RuntimeError("Termius has no password saved for identity 'sre-wells'")
        self.terms[tid].answer_password(self.password)
        return {"typed": True, "identity": "sre-wells"}


@pytest.fixture
def lockdir(tmp_path, monkeypatch):
    d = tmp_path / "locks"
    d.mkdir(mode=0o700)
    monkeypatch.setattr(server, "LOCK_DIR", d)
    monkeypatch.setattr(server, "LOCK_WAIT", 0.3)
    return d


@pytest.fixture
def term():
    return FakeTerm("aaaa1111-0000-0000-0000-000000000001")


@pytest.fixture
def bridge(monkeypatch, lockdir, term):
    other = FakeTerm("bbbb2222-0000-0000-0000-000000000002", name="web-1", protocol="ssh",
                     prompt="deploy@web-1 $")
    b = FakeBridge([term, other])
    monkeypatch.setattr(server, "Page", lambda: b)
    return b


def foreign_claim(tab_id, pid=None, last=None, token="someone-else"):
    """Write a claim as if another session's MCP process held it."""
    server.LOCK_DIR.mkdir(mode=0o700, exist_ok=True)
    claim = {"pid": pid if pid is not None else os.getppid(), "token": token,
             "session": "runtime-other", "since": time.time(),
             "last": last if last is not None else time.time()}
    import json
    server._claim_path(tab_id).write_text(json.dumps(claim))
    return claim
