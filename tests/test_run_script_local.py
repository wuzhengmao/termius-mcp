"""run_script on a local PowerShell tab: the script is written to a file on this machine
and run from there. These tests pin the properties that make that safe -- the script text
never reaches the terminal, the file carries the encoding the interpreter needs, the
arguments travel as separate values, and the POSIX path is untouched."""
import json
import re
from pathlib import Path

import pytest

import server
from conftest import FakeBridge, FakeTerm, run

TAB = "aaaa1111-0000-0000-0000-000000000001"


def powershell_tab(monkeypatch, lockdir, tmp_path):
    """A local tab that the runtime probe already knows to be PowerShell."""
    term = FakeTerm(TAB, name="Local Terminal", protocol="local",
                    prompt="PS C:\\Users\\me>")
    bridge = FakeBridge([term])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    monkeypatch.setattr(server, "XFER_DIR", tmp_path / "files")
    server._write_claim(TAB)
    server._write_shell(TAB, {"kind": "powershell", "family": "powershell",
                              "version": "5.1", "at": 0, "evidence": "(test)"})
    return bridge, term


# ---- argument splitting -----------------------------------------------------

def test_args_are_split_like_a_windows_command_line():
    assert server._split_win_args("one two") == ["one", "two"]
    assert server._split_win_args('one "two three"') == ["one", "two three"]
    assert server._split_win_args("'single quoted'") == ["single quoted"]
    # a Windows path must survive: a backslash is not an escape here
    assert server._split_win_args(r"C:\Users\me\file.txt") == [r"C:\Users\me\file.txt"]
    with pytest.raises(ValueError, match="unbalanced quote"):
        server._split_win_args('one "two')


# ---- choosing the interpreter ----------------------------------------------

def test_a_shebang_line_names_the_interpreter():
    assert server._shebang_words("#!/bin/sh\necho hi\n") == ["/bin/sh"]
    assert server._shebang_words("#!/usr/bin/env python3\n") == ["/usr/bin/env", "python3"]
    assert server._shebang_words("echo hi\n") == []


def test_the_plan_uses_the_named_interpreter():
    mode, exe, extra, suffix, bom = server._local_plan("echo hi\n", "powershell")
    assert mode == "powershell" and exe.lower().endswith("powershell.exe")
    assert suffix == ".ps1" and bom is True
    mode, exe, extra, suffix, bom = server._local_plan("echo hi\n", "bash")
    assert mode == "exe" and exe.lower().endswith(("bash.exe", "sh.exe"))
    assert suffix == ".sh" and bom is False
    mode, exe, extra, suffix, bom = server._local_plan("echo hi\n", "python3 -u")
    assert extra == ["-u"] and exe.lower().endswith("python3.exe")


def test_a_shebang_line_is_honoured_without_an_interpreter():
    mode, exe, extra, suffix, bom = server._local_plan("#!/bin/sh\necho hi\n", None)
    assert mode == "exe" and exe.lower().endswith(("bash.exe", "sh.exe"))
    mode, exe, extra, suffix, bom = server._local_plan(
        "#!/usr/bin/env python3\nprint('hi')\n", None)
    assert mode == "exe" and exe.lower().endswith("python3.exe")


def test_a_missing_interpreter_is_an_error_not_a_substitute():
    with pytest.raises(ValueError, match="no interpreter was named"):
        server._local_plan("echo hi\n", None)
    with pytest.raises(ValueError, match="not found on PATH"):
        server._resolve_program(["definitely-not-an-interpreter-xyz"])


def test_a_missing_posix_shell_says_what_it_looked_for(monkeypatch):
    """A POSIX script on a machine without Git Bash must say what is missing, not fall
    back to another interpreter and answer something else."""
    monkeypatch.setattr(server, "_git_bash", lambda: None)
    with pytest.raises(ValueError, match="Git Bash was not found") as e:
        server._resolve_program(["/bin/sh"])
    assert "bash.exe" in str(e.value) and "interpreter" in str(e.value)


# ---- what actually reaches the terminal ------------------------------------

def _capture_exec(monkeypatch, seen):
    async def fake_exec(p, s, command, timeout, sudo=False, **kwargs):
        seen.append(command)
        m = re.search(r"-File '([^']+)'", command)
        wrapper = Path(m.group(1))
        wrapper_bytes = wrapper.read_bytes()
        cfg_path = Path(re.search(r"-LiteralPath '([^']+)'",
                                  wrapper.read_text(encoding="utf-8-sig")).group(1))
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        script_bytes = Path(cfg["script"]).read_bytes()
        seen[-1] = {"command": command, "wrapper": wrapper_bytes,
                    "cfg": cfg, "script": script_bytes,
                    "dir": str(wrapper.parent)}
        return {"status": "done", "rc": 0, "body": ["ok"]}
    monkeypatch.setattr(server, "_exec", fake_exec)


def test_the_script_text_never_reaches_the_terminal(monkeypatch, lockdir, tmp_path):
    """PowerShell re-quotes what it is given inline (a failing script then reports exit 0),
    so the script must travel as a file and only its path may be typed."""
    powershell_tab(monkeypatch, lockdir, tmp_path)
    seen = []
    _capture_exec(monkeypatch, seen)
    body = "Write-Output 'hello 世界'\n"
    out = run(server.run_script(script=body, session=TAB, interpreter="powershell",
                               timeout=10))
    assert "exit=0" in out
    call = seen[0]
    assert body.strip() not in call["command"]
    assert "hello 世界" not in call["command"]
    assert "-File" in call["command"] and "wrapper.ps1" in call["command"]
    # PowerShell 5.1 reads a .ps1 without a BOM as GBK, so the BOM is what keeps Chinese
    # from turning into mojibake
    assert call["script"].startswith(b"\xef\xbb\xbf")
    assert call["wrapper"].startswith(b"\xef\xbb\xbf")
    assert "hello 世界" in call["script"].decode("utf-8-sig")
    # and the directory is gone once the call ends
    assert not Path(call["dir"]).exists()


def test_a_bash_script_is_written_without_a_bom(monkeypatch, lockdir, tmp_path):
    powershell_tab(monkeypatch, lockdir, tmp_path)
    seen = []
    _capture_exec(monkeypatch, seen)
    run(server.run_script(script="#!/bin/sh\necho hi\n", session=TAB, timeout=10))
    call = seen[0]
    assert call["script"].startswith(b"#!/bin/sh")
    assert b"\xef\xbb\xbf" not in call["script"][:3]
    assert call["cfg"]["mode"] == "exe"


def test_arguments_travel_as_separate_values(monkeypatch, lockdir, tmp_path):
    powershell_tab(monkeypatch, lockdir, tmp_path)
    seen = []
    _capture_exec(monkeypatch, seen)
    run(server.run_script(script="Write-Output $args\n", session=TAB,
                          interpreter="powershell", args='one "two three"', timeout=10))
    assert seen[0]["cfg"]["args"] == ["one", "two three"]


def test_a_local_powershell_tab_without_an_interpreter_is_refused(monkeypatch, lockdir,
                                                                  tmp_path):
    """No interpreter and no #! line: the call is refused rather than run under a language
    nobody named."""
    powershell_tab(monkeypatch, lockdir, tmp_path)
    with pytest.raises(ValueError, match="needs a POSIX shell"):
        run(server.run_script(script="echo hi\n", session=TAB, timeout=10))


def test_a_remote_powershell_tab_is_refused(monkeypatch, lockdir, tmp_path):
    term = FakeTerm(TAB, name="win-host", protocol="ssh", prompt="PS C:\\host>")
    bridge = FakeBridge([term])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    monkeypatch.setattr(server, "XFER_DIR", tmp_path / "files")
    server._write_claim(TAB)
    server._write_shell(TAB, {"kind": "powershell", "family": "powershell",
                              "version": "5.1", "at": 0, "evidence": "(test)"})
    with pytest.raises(ValueError, match="REMOTE PowerShell tab"):
        run(server.run_script(script="echo hi\n", session=TAB, interpreter="powershell",
                              timeout=10))


def test_a_posix_tab_still_uploads_the_script_and_runs_it_with_sh(monkeypatch, lockdir,
                                                                    tmp_path):
    """The remote path is unchanged: upload to the host, run it there, remove it."""
    term = FakeTerm(TAB, name="web-1", protocol="ssh", prompt="u@h $")
    bridge = FakeBridge([term])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    monkeypatch.setattr(server, "XFER_DIR", tmp_path / "files")
    server._write_claim(TAB)
    uploaded, commands = [], []

    async def fake_put(p, s, data, remote, timeout):
        uploaded.append((data, remote))
        return "d41d8cd98f00b204e9800998ecf8427e"

    async def fake_exec(p, s, command, timeout, sudo=False, **kwargs):
        commands.append(command)
        return {"status": "done", "rc": 0, "body": ["out"]}

    monkeypatch.setattr(server, "_put_bytes", fake_put)
    monkeypatch.setattr(server, "_exec", fake_exec)
    out = run(server.run_script(script="echo hi\n", session=TAB, timeout=10))
    assert "exit=0" in out
    assert uploaded and uploaded[0][1].startswith("/tmp/.kc-")
    assert uploaded[0][0] == b"echo hi\n"
    assert commands[0].startswith("sh /tmp/.kc-")
    assert any(c.startswith("rm -f /tmp/.kc-") for c in commands)
