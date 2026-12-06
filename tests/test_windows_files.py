"""File transfer on Windows: the exact commands the server types, executed through a
real POSIX shell (Git for Windows ships sh.exe), plus the local defaults that changed
for Windows.

The remote host in these tests is still POSIX -- that is the point -- but nothing here
needs /bin/sh as a Windows path, which is what made the upstream ShellTerm unusable.
"""
import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import server
from conftest import FakeBridge, ShellTerm, _split_rc, run

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only")


def _find_sh():
    candidates = [
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git/usr/bin/sh.exe",
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
        / "Git/usr/bin/sh.exe",
        Path(r"C:\msys64\usr\bin\sh.exe"),
        Path(r"D:\msys64\usr\bin\sh.exe"),
    ]
    found = shutil.which("sh")
    if found:
        candidates.insert(0, Path(found))
    return next((str(c) for c in candidates if c.is_file()), None)


SH = _find_sh()
needs_sh = pytest.mark.skipif(SH is None, reason="no POSIX shell (Git for Windows) found")
ENV = dict(os.environ)
if SH:
    ENV["PATH"] = os.path.dirname(SH) + os.pathsep + ENV.get("PATH", "")


class WinShellTerm(ShellTerm):
    """ShellTerm through Git's sh.exe, started by absolute Windows path. Output is
    decoded as UTF-8 with replacement so a locale codec cannot break the fake tab."""

    def _submit(self, typed):
        self.ran.append(_split_rc(typed)[0])
        r = subprocess.run([SH, "-c", typed], capture_output=True, env=ENV)
        out = (r.stdout + r.stderr).decode("utf-8", "replace")
        self.lines += out.splitlines()
        self.lines.append(self.prompt + " ")


TAB = "aaaa1111-0000-0000-0000-000000000001"


@pytest.fixture
def sh(monkeypatch, lockdir, tmp_path):
    term = WinShellTerm(TAB, name="web-1", protocol="ssh", prompt="u@h $")
    b = FakeBridge([term])
    monkeypatch.setattr(server, "Page", lambda: b)
    monkeypatch.setattr(server, "XFER_DIR", tmp_path / "down")
    server._write_claim(TAB)
    return b


def term(b):
    return b.terms[TAB]


# ---- put_file ---------------------------------------------------------------

@needs_sh
def test_put_file_writes_the_bytes_and_verifies_md5(sh, tmp_path):
    dst = tmp_path / "hello.txt"
    body = "line one\nline two\n"
    out = run(server.put_file(str(dst), content=body, session=TAB, timeout=20))
    assert dst.read_text(encoding="utf-8") == body
    assert hashlib.md5(body.encode()).hexdigest() in out and "verified" in out


@needs_sh
def test_put_file_round_trips_quotes_and_non_ascii(sh, tmp_path):
    dst = tmp_path / "nasty.py"
    body = ("name = 'it\\'s here'\n"
            'other = "a $VAR and `backticks` and \'quotes\'"\n'
            "# 中文註解與 emoji 🙂\n")
    run(server.put_file(str(dst), content=body, session=TAB, timeout=20))
    assert dst.read_text(encoding="utf-8") == body


@needs_sh
def test_put_file_streams_a_payload_larger_than_one_typed_line(sh, tmp_path):
    """The old terminal path was capped at 256 KB and typed the payload in chunks. SFTP
    has neither property: the bytes go through the tab's SSH connection, so nothing is
    typed and a payload over the old cap still arrives intact."""
    dst = tmp_path / "big.txt"
    body = "x" * (server.XFER_MAX + 1)
    run(server.put_file(str(dst), content=body, session=TAB, timeout=30))
    assert dst.read_text(encoding="utf-8") == body
    assert term(sh).sent == []                  # no terminal input at all
    assert ("put", str(dst)) in sh.sftp_calls


# ---- get_file ---------------------------------------------------------------

@needs_sh
def test_get_file_writes_under_xfer_dir_and_returns_a_path(sh, tmp_path):
    src = tmp_path / "remote.log"
    body = "\n".join(f"line {i}" for i in range(400)) + "\n"
    src.write_text(body, encoding="utf-8")
    out = run(server.get_file(str(src), session=TAB, max_bytes=100_000, timeout=30))
    local = Path(out.split(" -> ")[1].split(" (")[0])
    assert local.parent == tmp_path / "down"
    assert local.read_text(encoding="utf-8") == body
    assert "line 399" not in out
    # os.chmod(local, 0o600) is accepted and must not set the read-only attribute
    with local.open("a") as f:
        f.write("writable\n")


@needs_sh
def test_get_file_can_inline_a_small_text_file(sh, tmp_path):
    src = tmp_path / "small.txt"
    src.write_text("just this\n", encoding="utf-8")
    out = run(server.get_file(str(src), session=TAB, inline=True, timeout=20))
    assert "just this" in out


@needs_sh
def test_get_file_refuses_a_file_over_max_bytes(sh, tmp_path):
    src = tmp_path / "huge.log"
    src.write_text("y" * 5000, encoding="utf-8")
    with pytest.raises(ValueError, match="over max_bytes"):
        run(server.get_file(str(src), session=TAB, max_bytes=1000, timeout=20))


# ---- run_script -------------------------------------------------------------

@needs_sh
def test_run_script_returns_output_and_exit_code(sh):
    out = run(server.run_script(script="echo one\necho two\nexit 3\n",
                                session=TAB, timeout=30))
    assert "one" in out and "two" in out and "exit=3" in out


@needs_sh
def test_run_script_honours_a_shebang(sh):
    out = run(server.run_script(script="#!/bin/sh\necho from-shebang\n",
                                session=TAB, timeout=30))
    assert "from-shebang" in out


# ---- Windows defaults -------------------------------------------------------

def test_the_lock_dir_defaults_under_localappdata():
    if os.environ.get("TERMIUS_LOCK_DIR"):
        pytest.skip("TERMIUS_LOCK_DIR is set")
    assert server.LOCK_DIR == (Path(os.environ["LOCALAPPDATA"]) / "termius-mcp" / "locks")


def test_the_file_dir_defaults_under_localappdata():
    if os.environ.get("TERMIUS_FILE_DIR"):
        pytest.skip("TERMIUS_FILE_DIR is set")
    assert server.XFER_DIR == (Path(os.environ["LOCALAPPDATA"]) / "termius-mcp" / "files")


def test_a_marker_write_creates_a_nested_lock_directory(tmp_path, monkeypatch):
    nested = tmp_path / "one" / "two" / "locks"
    monkeypatch.setattr(server, "LOCK_DIR", nested)
    server._mark_dirty("abc", "x")
    assert (nested / "abc.dirty").exists()