"""Shell identification and per-shell exit codes, against fakes that answer the probe
the way the real shells did (the strings in PROBE_OUTPUTS are recorded from PowerShell
5.1, bash 5.2, cmd.exe and sh)."""
import re

import pytest

import server
from conftest import FakeBridge, FakeTerm, _split_rc, run

TAB = "aaaa1111-0000-0000-0000-000000000001"

PROBE_OUTPUTS = {
    "posix": "@@B=5.2.15(1)-release@@P=none@@Z=none@@N={nonce}@@C=%OS%@@",
    "zsh": "@@B=none@@P=none@@Z=5.9@@N={nonce}@@C=%OS%@@",
    "sh": "@@B=none@@P=none@@Z=none@@N={nonce}@@C=%OS%@@",
    "powershell": "@@B=@@P=@@Z=@@N={nonce}@@C=%OS%@@",
    "cmd": ('"@@B=${BASH_VERSION:-none}@@P=${PSVersionTable:-none}'
            '@@Z=${ZSH_VERSION:-none}@@N={nonce}@@C=Windows_NT@@"'),
    "fish": "fish: Expected a variable name after this $.",
    "unknown": "this shell does not understand that line",
}


class ProbeTerm(FakeTerm):
    """A tab that answers the shell probe and the exit-code suffix for one shell kind.

    It models exactly what was observed in the real terminals: the probe's literal text
    (or empty values on PowerShell), the quoted output on cmd, the fish syntax error,
    and each shell's marker suffix.
    """

    def __init__(self, tab_id, kind="posix", prompt=None, name="Local Terminal", **kw):
        prompt = prompt or {"posix": "me@box %", "powershell": "PS C:\\Users\\me>",
                            "cmd": "C:\\Users\\me>"}.get(kind, "me@box %")
        super().__init__(tab_id, name=name, prompt=prompt, **kw)
        self.kind = kind
        self.probes = 0
        self.fish_probes = 0
        self.cleanups = 0

    def _submit(self, typed):
        m = re.search(r"@@N=([0-9a-f]+)@@", typed)
        if m:
            self.probes += 1
            out = PROBE_OUTPUTS[self.kind].replace("{nonce}", m.group(1))
            self.lines += [out, self.prompt + " "]
            return
        m = re.search(r"@@FISH=([0-9a-f]+)=", typed)
        if m:
            self.fish_probes += 1
            if self.kind == "fish":
                self.lines += [f"@@FISH={m.group(1)}=3.6.1@@", self.prompt + " "]
            else:
                self.lines += [PROBE_OUTPUTS["unknown"], self.prompt + " "]
            return
        if "[char]27" in typed or "\\r\\033[2K" in typed:
            self.cleanups += 1
            self.lines.append(self.prompt + " ")
            return
        if self.kind == "powershell" and "$__kcrcOK" in typed and "try { " in typed:
            body = typed.split("try { ", 1)[1]
            cmd = body.split(" } catch", 1)[0]
            mark = re.search(r"(kcrc-[0-9a-f]+)=", typed).group(1)
            self.ran.append(cmd)
            self.lines += self.outputs.get(cmd, [])
            self.lines += ["", f"{mark}={self.rcs.get(cmd, 0)}", self.prompt + " "]
            return
        if self.kind == "cmd" and " & echo.& call echo " in typed:
            cmd, tail = typed.rsplit(" & echo.& call echo ", 1)
            mark = tail.split("=", 1)[0]
            self.ran.append(cmd)
            self.lines += self.outputs.get(cmd, [])
            self.lines += ["", f"{mark}={self.rcs.get(cmd, 0)}", "", self.prompt + " "]
            return
        if self.kind == "fish" and "$status" in typed:
            m = re.search(r"; printf '\\n(kcrc-[0-9a-f]+)=%s\\n' \$status$", typed)
            if m:
                cmd = typed[:m.start()]
                mark = m.group(1)
                self.ran.append(cmd)
                self.lines += self.outputs.get(cmd, [])
                self.lines += ["", f"{mark}={self.rcs.get(cmd, 0)}", self.prompt + " "]
                return
        super()._submit(typed)


@pytest.fixture
def fast(monkeypatch):
    """The detection loop waits for a stable prompt; the fake is synchronous, so no real
    time needs to pass."""
    real = server.asyncio.sleep
    calls = {"n": 0}

    async def no_sleep(_):
        calls["n"] += 1
        await real(0)

    monkeypatch.setattr(server.asyncio, "sleep", no_sleep)
    return calls


def make(kind, monkeypatch, lockdir, fast):
    term = ProbeTerm(TAB, kind=kind)
    b = FakeBridge([term])
    monkeypatch.setattr(server, "Page", lambda: b)
    server._clear_shell(TAB)              # the fake starts unidentified
    server._write_claim(TAB)
    return term


# ---- classification and parsing -------------------------------------------

@pytest.mark.parametrize("kind,expected", [
    ("posix", ("posix", "bash")),
    ("zsh", ("posix", "zsh")),
    ("sh", ("posix", "sh")),
    ("powershell", ("powershell", "powershell")),
    ("cmd", ("cmd", "cmd")),
])
def test_the_probe_line_identifies_each_shell_kind(kind, expected):
    line = PROBE_OUTPUTS[kind].replace("{nonce}", "abc12345")
    info = server._parse_shell_probe([line], "abc12345")
    assert info is not None
    assert (info["kind"], info["family"]) == expected


def test_the_echoed_command_and_a_fish_error_are_not_probe_results():
    nonce = "abc12345"
    echoed = "$ " + server._shell_probe_cmd(nonce)
    assert server._parse_shell_probe([echoed], nonce) is None
    assert server._parse_shell_probe(["fish: Expected a variable name after this $."],
                                     nonce) is None


def test_an_unknown_line_is_unknown_not_posix():
    info = server._classify_shell_probe("", "", "", "")
    assert info["kind"] == "unknown"


def test_cmd_prompt_without_a_trailing_space_is_idle():
    assert server._at_prompt({"prompt_line": "C:\\Users\\me>",
                              "before_cursor": "C:\\Users\\me>"})
    assert not server._at_prompt({"prompt_line": "C:\\Users\\me>dir",
                                  "before_cursor": "C:\\Users\\me>dir"})
    assert not server._at_prompt({"prompt_line": "Done>", "before_cursor": "Done>"})


# ---- exit codes ------------------------------------------------------------

def test_powershell_reports_native_codes_exactly_and_cmdlets_as_success_failure():
    mark = "kcrc-abc12345"
    typed = server._with_rc('cmd /c "exit 3"', mark, "powershell")
    assert typed.startswith("$global:LASTEXITCODE = $null; $__kcrcOK = $true; try {")
    assert "try { cmd /c" in typed and "catch" in typed and "finally" in typed
    assert "$LASTEXITCODE" in typed and "$?" in typed
    body, rc = server._take_rc(["", f"{mark}=3", ""], mark)
    assert rc == 3 and body == []
    body, rc = server._take_rc(["Path", "----", "C:\\x", "", f"{mark}=0"], mark)
    assert rc == 0 and body == ["Path", "----", "C:\\x"]


def test_cmd_reports_errorlevel_after_the_command_ran():
    mark = "kcrc-abc12345"
    typed = server._with_rc('cmd /c "exit 3"', mark, "cmd")
    assert typed == f'cmd /c "exit 3" & echo.& call echo {mark}=%^ERRORLEVEL%'
    body, rc = server._take_rc(["", f"{mark}=3", ""], mark)
    assert rc == 3


def test_fish_uses_status_not_the_posix_question_mark():
    mark = "kcrc-abc12345"
    typed = server._with_rc("false", mark, "fish")
    assert typed == f"false; printf '\\n{mark}=%s\\n' $status"


@pytest.mark.parametrize("kind,command", [
    ("powershell", "Get-Item . # note"),
    ("cmd", "rem note"),
    ("fish", "echo x # note"),
    ("powershell", "Get-Item |"),
    ("cmd", "dir |"),
])
def test_a_tail_that_would_swallow_the_marker_is_refused(kind, command):
    with pytest.raises(ValueError):
        server._with_rc(command, "kcrc-x", kind)


# ---- detection, caching and use -------------------------------------------

def test_powershell_tab_is_probed_once_then_runs_with_its_own_suffix(monkeypatch, lockdir,
                                                                    fast):
    term = make("powershell", monkeypatch, lockdir, fast)
    term.outputs["Get-Location"] = ["Path", "----", "C:\\Users\\me"]
    out = run(server.run_command("Get-Location", TAB, timeout=5))
    assert out == f"[{term.name}] exit=0\nPath\n----\nC:\\Users\\me"
    assert term.probes == 1 and term.cleanups == 1
    info = server._read_shell(term.id)
    assert info["kind"] == "powershell"

    term.outputs['cmd /c "exit 3"'] = []
    term.rcs['cmd /c "exit 3"'] = 3
    out = run(server.run_command('cmd /c "exit 3"', TAB, timeout=5))
    assert "exit=3" in out
    assert term.probes == 1                  # the second call reused the cache


def test_cmd_tab_is_probed_once_and_reports_exact_exit_codes(monkeypatch, lockdir, fast):
    term = make("cmd", monkeypatch, lockdir, fast)
    term.outputs["echo hello"] = ["hello"]
    out = run(server.run_command("echo hello", TAB, timeout=5))
    assert out == f"[{term.name}] exit=0\nhello"
    assert term.probes == 1
    term.rcs['cmd /c "exit 3"'] = 3
    out = run(server.run_command('cmd /c "exit 3"', TAB, timeout=5))
    assert "exit=3" in out
    assert term.probes == 1
    assert server._read_shell(term.id)["kind"] == "cmd"


def test_posix_tab_keeps_the_existing_suffix_and_output(monkeypatch, lockdir, fast):
    term = make("posix", monkeypatch, lockdir, fast)
    term.outputs["false"] = []
    term.rcs["false"] = 1
    out = run(server.run_command("false", TAB, timeout=5))
    assert out == f"[{term.name}] exit=1\n(no output)"
    assert term.probes == 1
    # exactly the old spelling, so existing POSIX behaviour is untouched
    cmd, marker = _split_rc(term.sent[-2])
    assert cmd == "false" and marker and marker.startswith("kcrc-")
    assert server._read_shell(term.id)["family"] == "bash"


def test_a_new_tab_that_is_still_drawing_its_prompt_is_retried(monkeypatch, lockdir, fast):
    """run_on_host can reach a just-connected tab while its banner is still changing; the
    probe is safe to retry because nothing was typed yet."""
    term = make("powershell", monkeypatch, lockdir, fast)
    term.outputs["Get-Location"] = ["C:\\x"]
    real = server._run_locked
    calls = {"n": 0}

    async def flaky(p, s, command, timeout, **kw):
        if "@@N=" in command and calls["n"] < 2:
            calls["n"] += 1
            raise RuntimeError("the screen is still changing, so something is still "
                               "running in this tab; nothing was sent.")
        return await real(p, s, command, timeout, **kw)

    monkeypatch.setattr(server, "_run_locked", flaky)
    out = run(server.run_command("Get-Location", TAB, timeout=5))
    assert "exit=0" in out and "C:\\x" in out
    assert calls["n"] == 2


def test_an_unrecognized_shell_fails_fast_with_a_clear_message_and_is_cached(
        monkeypatch, lockdir, fast):
    term = make("unknown", monkeypatch, lockdir, fast)
    with pytest.raises(RuntimeError) as e:
        run(server.run_command("echo hi", TAB, timeout=5))
    msg = str(e.value)
    assert "could not identify the shell" in msg
    assert "reset_shell" in msg
    assert "fish" in msg
    assert term.probes == 1
    assert server._read_shell(term.id)["kind"] == "unknown"

    # the cached answer is used: nothing more is typed into the tab
    sent = list(term.sent)
    with pytest.raises(RuntimeError, match="could not identify the shell"):
        run(server.run_command("echo hi", TAB, timeout=5))
    assert term.sent == sent
    assert term.probes == 1


def test_a_fish_syntax_error_is_answered_by_a_second_fish_probe(monkeypatch, lockdir, fast):
    term = make("fish", monkeypatch, lockdir, fast)
    term.outputs["echo hi"] = ["hi"]
    out = run(server.run_command("echo hi", TAB, timeout=5))
    assert out.endswith("hi") and "exit=0" in out
    assert term.probes == 1                 # the POSIX probe was rejected
    assert term.fish_probes == 1            # then fish answered its own probe
    assert server._read_shell(term.id)["kind"] == "fish"


def test_reset_shell_forgets_the_answer_and_probes_again(monkeypatch, lockdir, fast):
    term = make("powershell", monkeypatch, lockdir, fast)
    term.outputs["Get-Location"] = ["C:\\x"]
    run(server.run_command("Get-Location", TAB, timeout=5))
    assert term.probes == 1

    out = run(server.reset_shell(TAB))
    assert "shell=powershell" in out
    assert term.probes == 2                 # reset forced a fresh probe

    out = run(server.reset_shell(TAB, detect=False))
    assert "forgotten" in out
    assert server._read_shell(term.id) is None


def test_shell_info_reports_the_cached_answer(monkeypatch, lockdir, fast):
    term = make("powershell", monkeypatch, lockdir, fast)
    assert "not identified yet" in run(server.shell_info(TAB))
    run(server.run_command("Get-Location", TAB, timeout=5))
    out = run(server.shell_info(TAB))
    assert "shell=powershell" in out and "kind=powershell" in out


def test_the_shell_cache_is_swept_with_a_gone_tab(monkeypatch, lockdir, fast):
    term = make("powershell", monkeypatch, lockdir, fast)
    run(server.run_command("Get-Location", TAB, timeout=5))
    assert server._read_shell(term.id) is not None
    server._sweep_markers([])
    assert server._read_shell(term.id) is None


def test_sudo_and_file_transfer_refuse_a_non_posix_shell(monkeypatch, lockdir, fast):
    term = make("powershell", monkeypatch, lockdir, fast)
    with pytest.raises(ValueError, match="only supported on a POSIX shell"):
        run(server.run_command("Get-Location", TAB, timeout=5, sudo=True))
    with pytest.raises(ValueError, match="need a POSIX shell"):
        run(server.put_file("C:\\x", content="x", session=TAB, timeout=5))
    assert term.probes == 1                 # identified once, then refused before typing