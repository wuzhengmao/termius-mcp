"""tmux 承载层：探测分支、控制 pane 安全切换、pane 分配/回收、只认 marker 的完成判据。

真实的 2×2 / 第 5 个窗口 / 切窗后不误投 / 复用不泄漏由 tests/tmux_live.py 用真 tmux
验证；这里用纯函数和假 Page 把每条安全规则钉住。
"""
import asyncio
import inspect
import os
import re
import shlex
import shutil
import subprocess
import time
from pathlib import Path

import pytest

import server
from conftest import FakeBridge, FakeTerm, run

TAB = "aaaa1111-0000-0000-0000-0000000000aa"
TAG = "tmux-unit"
OWNER = "dsh/" + TAG
CTRL_NAME = "dsh-tmux-unit"
CTRL_PANE = "%0"


@pytest.fixture(autouse=True)
def _stable_client_prefix(monkeypatch):
    """This suite models the DSH client; keep the prefix independent of the process
    that happens to run pytest (Claude Code exports CLAUDECODE)."""
    monkeypatch.setenv("TERMIUS_CLIENT", "dsh")


def tmux_state(index=1, prefix="C-b"):
    return {"session": "agent", "owner": OWNER, "prefix": prefix,
            "control_name": CTRL_NAME, "control_window": "@0",
            "control_index": index, "control_pane": CTRL_PANE,
            "control_rect": [0, 0, 80, 40], "work_name": CTRL_NAME,
            "version": "tmux 3.3a", "tag": TAG}


# ---- 探测 -------------------------------------------------------------------

@pytest.mark.parametrize("line,version,inside", [
    ("KCTMUX v=tmux_3.3a|in=", "tmux 3.3a", False),
    ("KCTMUX v=tmux_3.3a|in=1", "tmux 3.3a", True),
    ("KCTMUX v=none|in=", None, False),
])
def test_the_probe_line_reports_version_and_whether_it_is_inside_tmux(
        line, version, inside):
    info = server._tmux_parse_probe([line])
    assert info == {"version": version, "inside": inside, "wsl": False}


@pytest.mark.parametrize("line,wsl", [
    ("KCTMUX v=tmux_3.6|in=|w=1", True),
    ("KCTMUX v=tmux_3.6|in=|w=0", False),
    ("KCTMUX v=none|in=|w=0", False),
])
def test_the_probe_line_reports_whether_tmux_only_exists_in_wsl(line, wsl):
    """Windows 的 SSH 默认 shell 常常是 GitHub Bash：那里 `tmux -V` 必然是 none，
    只有再问一次 wsl.exe 才知道 tmux 其实可用。"""
    assert server._tmux_parse_probe([line])["wsl"] is wsl


def test_a_probe_without_the_marker_is_not_an_answer():
    assert server._tmux_parse_probe(["tmux 3.3a", "bash: tmux: not found"]) is None


def test_the_probe_script_is_one_line_and_does_not_depend_on_double_quotes():
    script = server._tmux_probe_script()
    assert "\n" not in script and '"' not in script
    assert "KCTMUX v=%s|in=%s" in script and "${TMUX:+1}" in script


def test_the_probe_sees_an_upgrade_that_landed_ahead_on_the_path(tmp_path):
    """升级器把新版装到 /usr/local/bin 之后，同一个 tab shell 里的裸 `tmux` 仍会命中
    hash 表里缓存的旧路径。真机上因此出现过「编译安装成功、安装后校验却是旧版本」的
    误报（10.168.11.40：2.9a → 3.8a，报「安装失败」，hash -r 后立刻是 3.8a）。
    这里用一个持久 shell 复现：先缓存旧路径，再把新目录插到 PATH 最前面，探测必须
    拿到新版。"""
    sh = shutil.which("sh")
    if sh is None:
        pytest.skip("需要本机 POSIX sh")
    fakebin = tmp_path / "fakebin"
    old_dir = tmp_path / "usrbin"
    new_dir = tmp_path / "localbin"
    for d in (fakebin, old_dir, new_dir):
        d.mkdir()
    # 探测脚本在 MINGW/MSYS 上会转去问 wsl.exe；给一个只说 Linux 的 uname 稳住分支。
    (fakebin / "uname").write_text("#!/bin/sh\necho Linux\n")
    (old_dir / "tmux").write_text("#!/bin/sh\necho 'tmux 2.9a'\n")
    (fakebin / "uname").chmod(0o755)
    (old_dir / "tmux").chmod(0o755)

    # MSYS 的 sh 把 `D:` 里的冒号当 PATH 分隔符，临时目录必须转成 /d/... 形式。
    def msys(p):
        s = Path(p).as_posix()
        return "/" + s[0].lower() + s[2:]

    script = (
        # 1) 父 shell 直接执行一次（不走命令替换），把旧路径记进 hash 表
        f"PATH={msys(fakebin)}:{msys(new_dir)}:{msys(old_dir)}:$PATH; "
        f"tmux -V >/dev/null; "
        # 2) 新版出现在 PATH 里更靠前的目录（/usr/local/bin）——PATH 本身没变，
        #    bash 不知道文件系统变了，hash 表仍指向旧路径
        f"cp {msys(old_dir)}/tmux {msys(new_dir)}/tmux; "
        f"chmod +x {msys(new_dir)}/tmux; sed -i s/2.9a/3.8a/ {msys(new_dir)}/tmux; "
        + server._tmux_probe_script()
    )
    r = subprocess.run([sh, "-c", script], capture_output=True, text=True,
                       timeout=60)
    assert "v=tmux_3.8a" in r.stdout, (
        f"探测被 hash 表粘在旧路径上：{r.stdout.strip()!r} / {r.stderr.strip()!r}")


def test_windows_goes_through_wsl_and_never_inlines_the_script():
    """PowerShell 5.1 的原生参数传递会在第一个内嵌双引号处截断，8 KB 的一行也等不到
    屏幕通道的回显稳定窗口；所以 Windows 的 tmux 脚本必须先落盘，命令行里只出现
    WSL 形式的路径。"""
    script = server._tmux_probe_script()
    staged = "/mnt/c/Users/me/AppData/Local/Temp/.kc-tmux-1234.sh"
    ps = server._tmux_host_cmd("powershell", script, script_path=staged)
    cmd = server._tmux_host_cmd("cmd", script, script_path=staged)
    assert ps.startswith("wsl.exe -e sh ") and cmd.startswith("wsl.exe -e sh ")
    assert staged in ps and staged in cmd
    assert "KCTMUX" not in ps and "KCTMUX" not in cmd
    # 没有路径就不发命令：内联版本会在第一个双引号处静默丢内容。
    with pytest.raises(ValueError):
        server._tmux_host_cmd("powershell", script)
    with pytest.raises(ValueError):
        server._tmux_host_cmd("cmd", script)
    assert server._tmux_host_cmd("posix", script) == script
    assert server._tmux_host_cmd("fish", script).startswith("sh -c ")


def test_open_local_tab_hosts_tmux_exactly_once(monkeypatch, lockdir):
    """自动承载只调一次。调两次时第一次的真实失败会先把 tab 弄脏，第二次只能报
    “not at a shell prompt”，把根因盖掉。"""
    bridge = FakeBridge([FakeTerm(TAB, name="Local Terminal", protocol="local")])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    monkeypatch.setenv("TERMIUS_TMUX", "auto")
    calls = []

    async def fake_after(p, s, tag, temp=False, scope=None, allow_join=True):
        calls.append(tag)
        return {"enabled": True, "version": None, "state": None, "note": "一次"}

    monkeypatch.setattr(server, "_tmux_after_connect", fake_after)
    run(server.open_local_tab(session_tag="mine"))
    assert calls == ["mine"]


CONFIGURE_LIKE_SCRIPT = (
    'case "$hl" in\n'
    '  *) printf \'KCWORK|%s\\n\' "$wid" ;;\n'
    'esac\n'
    + "".join(f'tmux set-option -t "$s" @agent_opt{i} "value {i}"\n'
              for i in range(200)))


def test_a_long_script_never_appears_in_the_command_line():
    staged = "/mnt/c/Users/me/AppData/Local/Temp/.kc-tmux-deadbeef.sh"
    for kind in ("powershell", "cmd"):
        cmd = server._tmux_host_cmd(kind, CONFIGURE_LIKE_SCRIPT,
                                    script_path=staged)
        assert staged in cmd
        assert "case" not in cmd and "set-option" not in cmd
        assert '"hl"' not in cmd and "value 199" not in cmd


def test_a_local_windows_script_is_staged_byte_for_byte_and_removed(
        tmp_path, monkeypatch):
    """落盘文件必须和调用方传的脚本逐字节一致；命令行只有路径；跑完就删。"""
    monkeypatch.setattr(server, "XFER_DIR", tmp_path)
    seen = {}

    async def fake_run_one(p, s, command, timeout, sudo_mark=None, shell=None):
        files = list(tmp_path.glob(".kc-tmux-*.sh"))
        assert len(files) == 1
        seen["file"] = files[0]
        seen["content"] = files[0].read_bytes()
        seen["command"] = command
        return {"status": "done", "rc": 0, "body": []}

    monkeypatch.setattr(server, "_run_one", fake_run_one)
    out = run(server._tmux_plain_run(
        None, {"id": TAB, "protocol": "local"}, {"kind": "powershell"},
        CONFIGURE_LIKE_SCRIPT, 8))
    assert out["status"] == "done"
    assert seen["content"] == CONFIGURE_LIKE_SCRIPT.encode("utf-8")
    assert list(tmp_path.iterdir()) == []
    assert seen["command"].startswith("wsl.exe -e sh ")
    assert CONFIGURE_LIKE_SCRIPT not in seen["command"]
    wsl_path = server._wsl_path(seen["file"])
    assert seen["command"].endswith(server._ps_quote(wsl_path))
    if re.match(r"[A-Za-z]:/", seen["file"].as_posix()):
        assert wsl_path.startswith("/mnt/")


def test_a_staged_script_is_removed_when_the_run_fails(tmp_path, monkeypatch):
    """失败路径同样清理：异常向上抛，临时文件不留在盘上。"""
    monkeypatch.setattr(server, "XFER_DIR", tmp_path)

    async def boom(*args, **kwargs):
        assert list(tmp_path.glob(".kc-tmux-*.sh"))
        raise RuntimeError("the tab died")

    monkeypatch.setattr(server, "_run_one", boom)
    with pytest.raises(RuntimeError, match="the tab died"):
        run(server._tmux_plain_run(
            None, {"id": TAB, "protocol": "local"}, {"kind": "cmd"},
            'echo "x"', 8))
    assert list(tmp_path.iterdir()) == []


def test_a_staging_failure_is_reported_and_never_falls_back_to_inline(
        tmp_path, monkeypatch):
    """落盘不可用时明确报错：退回内联就是退回已知会截断脚本的那条路。"""
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")
    monkeypatch.setattr(server, "XFER_DIR", blocker)
    called = []

    async def fake_run_one(*args, **kwargs):
        called.append(1)
        return {"status": "done", "rc": 0, "body": []}

    monkeypatch.setattr(server, "_run_one", fake_run_one)
    with pytest.raises(OSError):
        run(server._tmux_plain_run(
            None, {"id": TAB, "protocol": "local"}, {"kind": "powershell"},
            "echo hi", 8))
    assert called == []


def test_an_ssh_windows_script_is_uploaded_and_the_remote_copy_removed(
        tmp_path, monkeypatch):
    """SSH 到 Windows：SFTP 落进主机 %TEMP%，pane 侧用 /mnt/... 执行同一个文件，
    退出时远端与本地副本都删掉。"""
    monkeypatch.setattr(server, "XFER_DIR", tmp_path)
    calls = []

    async def fake_temp_dirs(p, s, kind, timeout):
        calls.append(("temp", kind))
        return "C:/Temp", "/mnt/c/Temp"

    async def fake_sftp(p, s, method, args, timeout, what):
        calls.append((method, args))
        if method == "sftpPut":
            calls.append(("content", Path(args[0]).read_bytes()))
            return {"size": args[3]}
        return True

    async def fake_exec(p, s, command, timeout, sudo=False, tag=None):
        calls.append(("exec", command))
        return {"status": "done", "rc": 0, "body": []}

    monkeypatch.setattr(server, "_tmux_windows_temp_dirs", fake_temp_dirs)
    monkeypatch.setattr(server, "_sftp_call", fake_sftp)
    monkeypatch.setattr(server, "_exec", fake_exec)
    out = run(server._tmux_install_script(
        None, {"id": TAB, "protocol": "ssh"}, "powershell",
        CONFIGURE_LIKE_SCRIPT, 60))
    assert out["status"] == "done"
    kinds = [x[0] for x in calls]
    assert kinds[0] == "temp" and kinds[1] == "sftpPut" and kinds[-1] == "sftpUnlink"
    content = next(x[1] for x in calls if x[0] == "content")
    assert content == CONFIGURE_LIKE_SCRIPT.encode("utf-8")
    exec_cmd = next(x[1] for x in calls if x[0] == "exec")
    assert exec_cmd.startswith("wsl.exe -e sh ")
    assert "/mnt/c/Temp/" in exec_cmd
    assert CONFIGURE_LIKE_SCRIPT not in exec_cmd
    assert list(tmp_path.iterdir()) == []


# ---- 进入 tmux 模式时的读屏竞态 ----------------------------------------------

def _screen_at_prompt() -> dict:
    return {"lines": ["me@box % "], "prompt_row": 0,
            "prompt_line": "me@box % ", "before_cursor": "me@box % ",
            "cursor_row": 0}


def _screen_redrawing() -> dict:
    """上一条命令的结束标记已经回来、提示符还没重绘完的中间态。"""
    return {"lines": ["KCTMUX v=tmux_3.6|in=0|w=1", "kcrc-abc=0", ""],
            "prompt_row": 2, "prompt_line": "", "before_cursor": "",
            "cursor_row": 2}


class _ScriptedPage:
    """read() 依次返回预设屏幕，用完后重复最后一张；input() 只记录。"""

    def __init__(self, screens):
        self.screens = list(screens)
        self.inputs = []
        self.reads = 0

    async def call(self, fn, *args):
        if fn == "read":
            self.reads += 1
            return self.screens[min(self.reads - 1, len(self.screens) - 1)]
        if fn == "input":
            self.inputs.append(args[1])
            return True
        raise AssertionError(f"unexpected bridge call: {fn}")


def test_an_enter_mode_read_that_lands_mid_redraw_is_retried():
    """探测的结束标记先于提示符重绘出现：紧接的 configure 第一次读屏可能不在提示符
    上。短暂重试后必须照常发出命令，而不是把整个自动承载退回 plain。"""
    page = _ScriptedPage([_screen_redrawing(), _screen_at_prompt(),
                          _screen_at_prompt()])
    out = run(server._tmux_run_marked(page, {"id": TAB}, "echo hi", 0))
    assert out["status"] == "timeout"      # timeout=0：只验证命令已发出
    assert page.reads >= 3
    assert any("echo hi" in typed for typed in page.inputs)


def test_a_tab_that_never_returns_to_a_prompt_is_never_typed_into(monkeypatch):
    """重试只针对瞬时状态，安全判据不放松：始终不在提示符上时一次 input 都不许发生。"""
    monkeypatch.setattr(server, "TMUX_READY_WAIT", 0.1)
    monkeypatch.setattr(server, "TMUX_POLL_FAST", 0.01)
    page = _ScriptedPage([_screen_redrawing()])
    with pytest.raises(RuntimeError, match="not at a shell prompt"):
        run(server._tmux_run_marked(page, {"id": TAB}, "echo hi", 5))
    assert page.inputs == []
    assert page.reads >= 2


def test_a_posix_shell_whose_tmux_lives_in_wsl_also_goes_through_wsl():
    """SSH 到 Windows 时 Termius 的默认 shell 常常是 GitHub Bash：它是 POSIX，能跑
    `sh -c`，但 tmux 不在里面。wsl=True 说的正是这件事，与 shell 种类无关。"""
    script = server._tmux_probe_script()
    wrapped = server._tmux_host_cmd("posix", script, wsl=True)
    assert wrapped.startswith("wsl.exe -e sh -c ")
    # 脚本里本来就有单引号，shlex.quote 会把它改写成 '...'"'"'...' 的形式，
    # 所以这里比的是"解出来还是原脚本"，不是原样包含。
    assert shlex.split(wrapped) == ["wsl.exe", "-e", "sh", "-c", script]
    # 没有 wsl 时行为完全不变，避免影响 Linux 主机
    assert server._tmux_host_cmd("posix", script, wsl=False) == script


# ---- Windows 本机 tab：执行端发现 tmux 只在 WSL 里 -------------------------

def _reset_wsl_probe(monkeypatch):
    monkeypatch.setattr(server, "_WSL_TMUX", {"at": 0.0, "ok": None})


def test_a_windows_local_tab_falls_back_to_wsl_when_native_tmux_is_missing(
        monkeypatch):
    """shell 是 WSL bash 时探测报 Linux；执行端在 Windows 上只能经 wsl.exe 到达
    同一个 tmux。能力探测说有，就必须给出 wsl.exe 命令，而不是返回 None。"""
    _reset_wsl_probe(monkeypatch)
    monkeypatch.setattr(server.sys, "platform", "win32")
    monkeypatch.setattr(server.shutil, "which", lambda name: None)
    monkeypatch.setattr(server, "_wsl_tmux_available", lambda: True)
    tm = {"wsl": False, "shell_kind": "posix"}
    assert server._tmux_oob_argv(tm, "tmux -V") == [
        "wsl.exe", "-e", "sh", "-c", "tmux -V"]
    assert tm["wsl"] is True          # 后续 dash 路径 / 落盘坐标也跟着切到 WSL


def test_a_windows_local_tab_with_no_tmux_anywhere_still_returns_none(
        monkeypatch):
    _reset_wsl_probe(monkeypatch)
    monkeypatch.setattr(server.sys, "platform", "win32")
    monkeypatch.setattr(server.shutil, "which", lambda name: None)
    monkeypatch.setattr(server, "_wsl_tmux_available", lambda: False)
    tm = {"wsl": False, "shell_kind": "posix"}
    assert server._tmux_oob_argv(tm, "tmux -V") is None
    assert tm["wsl"] is False


def test_native_tmux_is_preferred_over_the_wsl_fallback(monkeypatch):
    _reset_wsl_probe(monkeypatch)
    monkeypatch.setattr(server.sys, "platform", "win32")
    monkeypatch.setattr(server.shutil, "which",
                        lambda name: "/bin/tmux" if name == "tmux" else "/bin/sh")

    def must_not_probe():
        raise AssertionError("native tmux exists; wsl.exe must not be probed")

    monkeypatch.setattr(server, "_wsl_tmux_available", must_not_probe)
    assert server._tmux_oob_argv({"wsl": False}, "tmux -V") == [
        "/bin/sh", "-c", "tmux -V"]


def test_the_wsl_probe_caches_results_and_never_raises(monkeypatch):
    calls = []

    class R:
        returncode = 0

    def fake_run(argv, **kwargs):
        calls.append(argv)
        return R()

    _reset_wsl_probe(monkeypatch)
    monkeypatch.setattr(server.subprocess, "run", fake_run)
    assert server._wsl_tmux_available() is True
    assert server._wsl_tmux_available() is True
    assert len(calls) == 1            # 第二次走缓存，不再起子进程

    _reset_wsl_probe(monkeypatch)

    def boom(*args, **kwargs):
        raise server.subprocess.TimeoutExpired("wsl.exe", 5)

    monkeypatch.setattr(server.subprocess, "run", boom)
    assert server._wsl_tmux_available() is False
    assert server._wsl_tmux_available() is False


def test_host_wsl_only_applies_to_local_windows_tabs(monkeypatch):
    monkeypatch.setattr(server.sys, "platform", "win32")
    monkeypatch.setattr(server.shutil, "which", lambda name: None)
    monkeypatch.setattr(server, "_wsl_tmux_available", lambda: True)
    assert server._tmux_host_wsl({"protocol": "local"}, {"kind": "posix"},
                                 {"wsl": False}) is True
    assert server._tmux_host_wsl({"protocol": "ssh"}, {"kind": "posix"},
                                 {"wsl": False}) is False
    assert server._tmux_host_wsl({"protocol": "local"}, {"kind": "posix"},
                                 {"wsl": True}) is True
    # 本进程自己就能跑原生 tmux 时不能误判成 WSL
    monkeypatch.setattr(server.shutil, "which", lambda name: "/usr/bin/tmux")
    assert server._tmux_host_wsl({"protocol": "local"}, {"kind": "posix"},
                                 {"wsl": False}) is False
    # 非 Windows 进程没有这个歧义
    monkeypatch.setattr(server.sys, "platform", "linux")
    monkeypatch.setattr(server.shutil, "which", lambda name: None)
    assert server._tmux_host_wsl({"protocol": "local"}, {"kind": "posix"},
                                 {"wsl": False}) is False


def _posix_sh() -> str:
    """测试用的 POSIX shell。

    Windows 上 `shutil.which("sh")` 会先找到 Git 的 `bin/sh.exe` —— 那是个启动器，
    启动时把 `/usr/bin` 插到 PATH 最前面，于是这里临时目录里的假 `uname` 被真身
    盖掉。用它隔壁的 MSYS shell（`usr/bin/sh.exe`）才能让测试给的 PATH 顺序原样
    生效。"""
    sh = shutil.which("sh") or "sh"
    if os.name == "nt":
        real = Path(sh).parent.parent / "usr" / "bin" / "sh.exe"
        if real.is_file():
            return str(real)
    return sh


def _run_probe_script(uname: str, native: str | None,
                      wsl: str | None) -> list[str]:
    """用假的 tmux / wsl.exe / uname 跑一遍真正的探测脚本，看它自己怎么判断。

    native / wsl 传 None 表示这条命令根本不存在（exit 127），传字符串则原样打印。
    wsl.exe 名字里带点，不是合法的 sh 函数名，所以放一个真文件进 PATH。"""
    import os
    import subprocess
    import tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory() as td:
        bindir = Path(td)

        def fake(name: str, out: str | None) -> None:
            f = bindir / name
            f.write_text("#!/bin/sh\nexit 127\n" if out is None
                         else f"#!/bin/sh\necho '{out}'\n")
            f.chmod(0o755)

        fake("uname", uname)
        fake("tmux", native)
        fake("wsl.exe", wsl)
        # Windows 上子进程是 Git 的 sh.exe，PATH 得按 Windows 的 `;` 拼，MSYS 启动时
        # 自己会转成内部路径表；用 `:` 会把 `C:\...` 里的盘符冒号当成列表分隔符，
        # 临时目录里的假 uname 就永远找不到。
        env = dict(os.environ,
                   PATH=os.pathsep.join([td, os.environ.get("PATH", "")]))
        # 测试自身可能就跑在 tmux 里（Termius 的 tab 就是），那会让 ${TMUX:+1}
        # 变成真，和被测主机的处境不符。
        env.pop("TMUX", None)
        env.pop("TMUX_PANE", None)
        r = subprocess.run([_posix_sh()], input=server._tmux_probe_script(),
                           text=True, capture_output=True, env=env)
        assert r.returncode == 0, r.stderr
        return [ln for ln in r.stdout.splitlines() if ln.startswith("KCTMUX")]


def test_the_probe_falls_back_to_wsl_when_the_windows_shell_has_no_tmux():
    info = server._tmux_parse_probe(
        _run_probe_script("MINGW64_NT-10.0-19045", None, "tmux 3.6"))
    assert info == {"version": "tmux 3.6", "inside": False, "wsl": True}


def test_the_probe_does_not_ask_wsl_on_linux():
    """Linux 主机上 tmux 就在本机；去问 WSL 既没意义，也会在装了 wsl.exe 的机器上
    问错地方。"""
    info = server._tmux_parse_probe(_run_probe_script("Linux", "tmux 3.3a", None))
    assert info == {"version": "tmux 3.3a", "inside": False, "wsl": False}


def test_the_probe_does_not_ask_wsl_for_a_non_tmux_failure_on_linux():
    """`uname -s` 不是 MINGW/MSYS/CYGWIN 时根本不碰 wsl.exe：这里给的 wsl.exe 是
    会成功的，若脚本真去问了，wsl 标记就会是 True。"""
    info = server._tmux_parse_probe(
        _run_probe_script("Linux", None, "tmux 3.6"))
    assert info == {"version": None, "inside": False, "wsl": False}


def test_the_probe_stays_on_native_when_the_windows_shell_does_have_tmux():
    info = server._tmux_parse_probe(
        _run_probe_script("MSYS_NT-10.0", "tmux 3.4", "tmux 3.6"))
    assert info == {"version": "tmux 3.4", "inside": False, "wsl": False}


def test_the_probe_reports_none_when_wsl_has_no_tmux_either():
    info = server._tmux_parse_probe(
        _run_probe_script("MINGW64_NT-10.0", None, None))
    assert info["version"] is None and info["wsl"] is False


def test_the_probe_ignores_the_crlf_wsl_exe_appends_to_its_output():
    info = server._tmux_parse_probe(
        _run_probe_script("MINGW64_NT-10.0", None, "tmux 3.6\r"))
    assert info["version"] == "tmux 3.6" and info["wsl"] is True


# ---- tmux 承载版本门控 ------------------------------------------------------

@pytest.mark.parametrize("text,parsed", [
    ("tmux 1.8", (1, 8)),
    ("tmux 1.9a", (1, 9)),
    ("tmux 2.8", (2, 8)),
    ("tmux 3.0", (3, 0)),
    ("tmux 3.0a", (3, 0)),
    ("tmux 3.1", (3, 1)),
    ("tmux 3.3", (3, 3)),
    ("tmux 3.5a", (3, 5)),
    ("tmux next-3.6", (3, 6)),
    ("3.0a", (3, 0)),
    ("tmux 3", (3, 0)),
    ("tmux banana", None),
    ("", None),
    (None, None),
])
def test_tmux_version_is_compared_as_numbers(text, parsed):
    assert server._tmux_version_tuple(text) == parsed


@pytest.mark.parametrize("version,kind,ok,needles", [
    (None, "missing", False, ["没有 tmux", "plain"]),
    ("none", "missing", False, ["没有 tmux"]),
    ("", "unknown", False, ["没有输出", "无法识别 tmux 版本", "3.0"]),
    ("tmux 1.8", "old", False, ["1.8", "3.0", "升级后即可使用"]),
    ("tmux 1.9a", "old", False, ["1.9a", "3.0", "升级"]),
    ("tmux 2.8", "old", False, ["2.8", "3.0"]),
    ("tmux 3.0", "ok", True, []),
    ("tmux 3.0a", "ok", True, []),
    ("tmux 3.1", "ok", True, []),
    ("tmux 3.3", "ok", True, []),
    ("tmux 3.5a", "ok", True, []),
    ("tmux next-3.6", "ok", True, []),
    ("tmux banana", "unknown", False, ["无法识别 tmux 版本", "banana", "3.0"]),
])
def test_tmux_hosting_version_gate(version, kind, ok, needles):
    gate = server._tmux_host_gate(version)
    assert gate["kind"] == kind
    assert gate["ok"] is ok
    for needle in needles:
        assert needle in gate["note"], (version, gate["note"])
    if kind == "ok":
        assert gate["note"] == ""


def test_the_probe_line_marks_an_existing_tmux_without_version_output():
    """命令在但 `tmux -V` 没输出：不是「没安装」，是「无法识别版本」。"""
    info = server._tmux_parse_probe(["KCTMUX v=empty|in=|w=0"])
    assert info["version"] == ""
    gate = server._tmux_host_gate(info["version"])
    assert gate["kind"] == "unknown" and "没有输出" in gate["note"]


def test_the_probe_script_separates_empty_output_from_not_installed():
    info = server._tmux_parse_probe(_run_probe_script("Linux", "", None))
    assert info["version"] == ""
    assert server._tmux_host_gate(info["version"])["kind"] == "unknown"


def test_enter_mode_treats_a_tmux_older_than_three_as_unavailable(monkeypatch,
                                                                  lockdir):
    """1.8 的 tmux 不进 tmux 模式、不 attach，提示里报版本和最低要求。"""
    term = FakeTerm(TAB, name="web-1", protocol="ssh", prompt="u@h $")
    bridge = FakeBridge([term])
    monkeypatch.setattr(server, "Page", lambda: bridge)

    async def ensure(p, s):
        return {"kind": "posix"}

    async def plain(p, s, shell, script, timeout):
        return {"status": "done", "rc": 0, "body": ["KCTMUX v=tmux_1.8|in=|w=0"]}

    monkeypatch.setattr(server, "_ensure_shell", ensure)
    monkeypatch.setattr(server, "_tmux_plain_run", plain)
    s = {"id": TAB, "name": "web-1", "title": "web-1", "protocol": "ssh",
         "host_local_id": 7, "address": "10.0.0.1", "connected": True}
    info = run(server._tmux_enter_mode(
        bridge, s, "mine", False,
        scope={"scope": "host", "host_local_id": 7,
               "address": "10.0.0.1", "label": "web-1"}))
    assert info["state"] is None
    assert info["version"] == "tmux 1.8"
    assert "1.8" in info["note"] and "3.0" in info["note"]
    assert "没有 tmux" not in info["note"]
    assert term.sent == []                 # no attach / no typing


def test_install_tmux_upgrades_an_old_version_instead_of_reusing_it(monkeypatch,
                                                                    lockdir):
    term = FakeTerm(TAB, name="web-1", protocol="ssh", prompt="u@h $")
    bridge = FakeBridge([term])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    server._write_claim(TAB, tag="mine")

    async def ensure(p, s):
        return {"kind": "posix"}

    async def plain(p, s, shell, script, timeout):
        return {"status": "done", "rc": 0, "body": ["KCTMUX v=tmux_1.8|in=|w=0"]}

    called = {}

    async def install(p, s, shell, tag, temp, package_path, package_url, timeout):
        called["hit"] = True
        return "INSTALL-RAN"

    monkeypatch.setattr(server, "_ensure_shell", ensure)
    monkeypatch.setattr(server, "_tmux_plain_run", plain)
    monkeypatch.setattr(server, "_install_tmux_now", install)

    out = run(server.install_tmux(session=TAB[:8], session_tag="mine"))

    assert called.get("hit") is True          # not treated as "already installed"
    assert "1.8" in out and "3.0" in out and "INSTALL-RAN" in out


def test_the_install_result_names_the_version_once(monkeypatch):
    """探测结果本身就带 `tmux ` 前缀（`tmux_3.8a` → `tmux 3.8a`）。结果文案再拼一次
    就会印出「tmux tmux 3.8a」——真机 10.168.11.40 升级成功后就是这样。"""
    async def apply(*a, **kw):
        return "tmux 3.8a"

    async def attach(*a, **kw):
        return {"kind": "hosted", "version": "tmux 3.8a", "session": "agent"}

    monkeypatch.setattr(server, "_install_tmux_apply", apply)
    monkeypatch.setattr(server, "_tmux_after_connect", attach)
    out = run(server._install_tmux_now(object(), {"id": "t", "name": "web-1"},
                                       {"kind": "posix"}, "mine", False,
                                       None, None, 60))
    assert "tmux tmux" not in out
    assert "tmux 3.8a 安装完成" in out


def test_install_tmux_does_not_reuse_a_legacy_low_version_tab(monkeypatch,
                                                              lockdir):
    """旧 .tmux 状态里记着 2.x 时，不能把安装命令键入可能仍 attach 的旧会话。"""
    term = FakeTerm(TAB, name="web-1", protocol="ssh", prompt="u@h $")
    bridge = FakeBridge([term])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    server._write_claim(TAB, tag="mine")
    owner = server._tmux_owner("mine", False)
    server._write_tmux(TAB, {"session": "agent", "owner": owner, "tag": "mine",
                             "version": "tmux 1.8", "prefix": "C-b",
                             "work_name": "cc-mine", "work_base": "cc-mine",
                             "temp": False})

    called = {}

    async def install(*a, **kw):
        called["hit"] = True
        return "INSTALL-RAN"

    monkeypatch.setattr(server, "_install_tmux_now", install)

    out = run(server.install_tmux(session=TAB[:8], session_tag="mine"))

    assert "1.8" in out and "3.0" in out
    assert "detach" in out and "install_tmux" in out
    assert called == {}                       # no unsafe install into the old tab
    assert term.sent == []


@pytest.mark.parametrize("key,raw", [("C-b", b"\x02"), ("C-a", b"\x01"),
                                     ("C-Space", b"\x00"), ("C-[", b"\x1b")])
def test_the_prefix_is_read_and_turned_into_bytes(key, raw):
    assert server._tmux_key_bytes(key) == raw


def test_an_unknown_prefix_is_refused_instead_of_assumed():
    assert server._tmux_parse_prefix(["prefix C-b"]) == "C-b"
    assert server._tmux_parse_prefix(["nothing here"]) is None
    assert server._tmux_key_bytes("S-Tab") is None


# ---- 控制 pane 切换：确认失败就报错，绝不盲打 -----------------------------------

class SwitchPage:
    """只模拟 client 所在窗口/活动 pane 和键入通道。obey=False 时 tmux 不理会切换。"""

    def __init__(self, active="dsh-tmux-unit-2", pane="%9", obey=True):
        self.active = active
        self.pane = pane
        self.obey = obey
        self.typed: list[str] = []
        self._prefix = False
        self._command = False
        self._buf = ""
        self.was_switched = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def _screen(self):
        lines = ["task output", "│ border │",
                 f"{server.TMUX_STATUS_SENTINEL}>>KC:{self.active}<<"
                 f">>KCP:{self.pane}<<"]
        return {"lines": lines, "prompt_row": 0, "prompt_line": "me@box $",
                "before_cursor": "me@box $ ", "cursor_row": 0, "cursor_x": 0,
                "cols": 80}

    async def call(self, fn, *args):
        if fn == "read":
            return self._screen()
        if fn != "input":
            raise RuntimeError(f"unexpected bridge call {fn}")
        data = args[1]
        self.typed.append(data)
        if data == "\x02" or data == b"\x02":
            self._prefix = True
            return True
        if self._prefix:
            self._prefix = False
            if data == ":":
                self._command = True
            elif self.obey and str(data).isdigit():
                # 切窗口只把窗口设为当前窗口，焦点仍停在该窗口原来的 pane 上。
                self.active = CTRL_NAME
            return True
        if self._command:
            if data == "\r":
                self._command = False
                if self.obey and "select-pane" in self._buf:
                    self.active = CTRL_NAME
                    self.pane = CTRL_PANE
                    self.was_switched = True
                self._buf = ""
            else:
                self._buf += data
            return True
        return True


def test_switching_back_to_the_control_pane_is_confirmed(monkeypatch, lockdir):
    """# 新契约 D4: 切窗口后必须再 select-pane，窗口与 pane 标记都确认才算切回。"""
    page = SwitchPage(active="dsh-tmux-unit-2", pane="%9", obey=True)
    s = {"id": TAB, "name": "itest"}
    run(server._tmux_enter_control(page, s, tmux_state()))
    assert page.active == CTRL_NAME and page.pane == CTRL_PANE
    # 先发 prefix + 序号快速切窗，再用 tmux 命令行 select-pane 定位第 0 格。
    assert page.typed[0] == "\x02" and page.typed[1] == "1"
    sent = "".join(str(x) for x in page.typed)
    assert f"select-pane -t {CTRL_PANE}" in sent
    assert "select-window" not in sent
    assert all("echo" not in str(x) for x in page.typed)


def test_an_unconfirmed_switch_raises_and_types_no_command(monkeypatch, lockdir):
    """# 新契约 D4: 切 pane 得不到确认就报错，绝不向任何 pane 盲打命令。"""
    page = SwitchPage(active="dsh-tmux-unit-2", pane="%9", obey=False)
    s = {"id": TAB, "name": "itest"}
    monkeypatch.setattr(server, "TMUX_SWITCH_WAIT", 0.01)

    async def _bomb(*a, **kw):
        raise AssertionError("a command was typed after the switch failed")
    monkeypatch.setattr(server, "_run_locked", _bomb)

    with pytest.raises(RuntimeError, match="无法确认"):
        run(server._tmux_control_locked(page, s, tmux_state(), "echo SHOULD_NOT_RUN"))
    assert all("SHOULD_NOT_RUN" not in str(x) for x in page.typed)
    # 旧控制 pane 切不过去时，懒建立也只走 tmux command mode（prefix + ':' 后的
    # 裸命令），不是敲进 shell 的 `tmux ...`；SHOULD_NOT_RUN 始终没有发出去。
    sent = "".join(str(x) for x in page.typed)
    assert "select-pane" in sent and "new-window" in sent
    assert "tmux " not in sent


def test_a_tmux_tab_is_accepted_even_when_the_user_is_on_a_task_pane(monkeypatch,
                                                                     lockdir):
    """# 新契约 D3: 状态栏在就说明 attach 正常，用户焦点在任务 pane 也不影响接命令。"""
    server._write_tmux(TAB, tmux_state())
    s = {"id": TAB, "name": "itest"}
    data = {"lines": ["│ border │",
                      f"{server.TMUX_STATUS_SENTINEL}>>KC:{CTRL_NAME}<<>>KCP:%7<<"],
            "prompt_row": 0, "prompt_line": "│ border │",
            "before_cursor": "", "cursor_row": 0, "cols": 80}
    # 提示符认不出来（坑 B），但 tmux 状态栏在，就算可接命令
    assert server._at_prompt(data) is False
    assert server._tab_accepts_input(s, data) is True


# ---- 活动 pane 判定：状态栏标记优先，cursor 矩形兜底 -------------------------

def screen(active=CTRL_NAME, pane=CTRL_PANE, row=0, col=0, marker=True):
    line = f"{server.TMUX_STATUS_SENTINEL}>>KC:{active}<<"
    if marker:
        line += f">>KCP:{pane}<<"
    return {"lines": [line], "cursor_row": row, "cursor_x": col}


def test_the_active_pane_marker_names_the_focused_pane():
    """# 新契约 D3: 活动 pane 只从状态栏的 >>KCP:%N<< 取。"""
    assert server._tmux_active_pane(screen(pane="%7")) == "%7"
    assert server._tmux_active_pane(screen(marker=False)) is None
    assert server._tmux_active_pane({"lines": []}) is None


def test_on_control_needs_both_the_window_and_the_pane_marker():
    """# 新契约 D3: 窗口与 pane 两个条件同时成立才算在控制 pane 上。"""
    tm = tmux_state()
    assert server._tmux_on_control(screen(pane=CTRL_PANE), tm) is True
    assert server._tmux_on_control(screen(pane="%7"), tm) is False
    assert server._tmux_on_control(screen(active="dsh-tmux-unit-2"), tm) is False


def test_without_the_pane_marker_the_cursor_rectangle_decides():
    """# 新契约 D3: 标记被外部改掉时，用绝对 cursor 坐标与 control_rect 兜底。"""
    tm = tmux_state()                       # control_rect = [0, 0, 80, 40]
    assert server._tmux_on_control(screen(marker=False, row=5, col=10), tm) is True
    assert server._tmux_on_control(screen(marker=False, row=40, col=10), tm) is False
    assert server._tmux_on_control(screen(marker=False, row=5, col=80), tm) is False
    # 别的窗口同坐标的 pane 不能因为矩形重合被误判
    assert server._tmux_on_control(
        screen(active="dsh-tmux-unit-2", marker=False, row=5, col=10), tm) is False
    tm["control_rect"] = None
    assert server._tmux_on_control(screen(marker=False, row=5, col=10), tm) is False


# ---- pane 规划：顺序、每窗 3 个任务 pane、满窗开新工作窗 ---------------------

def win(wid, index, name, kind=server.TMUX_WORK_KIND, owner=OWNER):
    return {"id": wid, "index": str(index), "name": name, "kind": kind,
            "owner": owner}


def pane(wid, pid, left=0, top=0, state="busy", cmd="bash", mode="0", since=1.0,
         owner=None):
    return {"window": wid, "id": pid,
            "index": "0" if state == server.TMUX_CONTROL_STATE else "1",
            "cmd": cmd, "mode": mode,
            "state": state, "since": since, "task": "", "left": left, "top": top,
            "width": 80, "height": 40,
            "owner": ("" if state == "" else OWNER) if owner is None else owner}


WORK = win("@0", 1, "dsh-unit")
WORK2 = win("@2", 3, "dsh-unit-2")
OTHER = "cc/other-tag"
OTHER_WORK = win("@4", 5, "cc-other", owner=OTHER)


def test_work_window_names_carry_the_client_prefix_and_the_session_tag():
    """# 新契约 D1: 工作窗口名 <client-prefix>-<slug(tag)>，临时 tab 用 <prefix>-tmp-<token>。"""
    assert server._tmux_work_name("tmux-unit", False) == "dsh-tmux-unit"
    assert server._tmux_work_name("my tag!", False) == "dsh-my-tag"
    assert server._tmux_work_name(None, True) == f"dsh-tmp-{server.OWNER['token'][:8]}"
    assert server._tmux_work_name(TAG, True) == f"dsh-tmp-{server.OWNER['token'][:8]}"


def test_work_window_names_distinguish_the_client_prefix(monkeypatch):
    """同一个 tag，DSH 和 Claude Code 得到不同的窗口名，共享会话里一眼可辨。"""
    monkeypatch.setenv("TERMIUS_CLIENT", "cc")
    assert server._tmux_work_name("mti-platform", False) == "cc-mti-platform"
    monkeypatch.setenv("TERMIUS_CLIENT", "agent")
    assert server._tmux_work_name("mti-platform", False) == "agent-mti-platform"


def test_only_windows_marked_work_are_managed():
    """# 新契约 D1: @agent_window 统一写 work，用户窗口不参与分配。"""
    user = win("@9", 9, "user", "", owner="")
    assert server._tmux_work_windows([WORK, user], OWNER) == [WORK]


def test_work_windows_are_scoped_to_this_owner_in_a_shared_session():
    """同一个 agent 会话里，别的客户端的 work 窗口不是我的工作窗口。"""
    assert server._tmux_work_windows([WORK, OTHER_WORK], OWNER) == [WORK]
    assert server._tmux_work_windows([WORK, OTHER_WORK], OTHER) == [OTHER_WORK]


def test_the_tmux_session_is_always_agent_for_every_identity(monkeypatch):
    """不同 tag / 临时 tab 都共用 agent，不再产生 agent-<tag> 这类变体。"""
    calls = []

    async def fake(p, s, shell, script, timeout):
        calls.append(script)
        return {"status": "done", "rc": 0, "body": ["KCSESS|1"]}

    monkeypatch.setattr(server, "_tmux_plain_run", fake)
    for tag, temp in ((TAG, False), (None, True), ("another-tag", False)):
        sess, exists, owner = run(server._tmux_pick_session(
            None, {"id": TAB}, {"kind": "posix"}, tag, temp))
        assert sess == "agent" and exists
        assert owner == server._tmux_owner(tag, temp)
    assert all("agent-" not in script for script in calls)


def test_window_and_pane_records_carry_the_owner():
    win_row = server._tmux_parse_windows(["@0|1|cc-x|work|cc/tag"])[0]
    assert win_row["owner"] == "cc/tag"
    # 旧格式没有 owner 字段：按无主处理，交给迁移逻辑认领。
    assert server._tmux_parse_windows(["@0|1|cc-x|work"])[0]["owner"] == ""
    pane_row = server._tmux_parse_panes(
        ["@0|%1|1|bash|0|idle|1|t|0|0|80|40||cc/tag"])[0]
    assert pane_row["owner"] == "cc/tag"
    assert server._tmux_parse_panes(
        ["@0|%1|1|bash|0|idle|1|t|0|0|80|40|"])[0]["owner"] == ""


def test_new_work_windows_are_numbered_from_two():
    """# 新契约 D1: 第 2 个工作窗 dsh-<tag>-2，第 3 个 -3。"""
    assert server._tmux_next_work_name([], "dsh-unit") == "dsh-unit"
    assert server._tmux_next_work_name([WORK], "dsh-unit") == "dsh-unit-2"
    assert server._tmux_next_work_name([WORK, WORK2], "dsh-unit") == "dsh-unit-3"


# ---- 旧窗口改名到新格式 ------------------------------------------------------

def test_a_legacy_work_window_is_renamed_to_the_new_format():
    old = win("@0", 3, "work")
    assert server._tmux_work_renames([old], OWNER, CTRL_NAME, "@0") == [
        ("@0", CTRL_NAME)]


def test_multiple_legacy_work_windows_take_the_next_free_names():
    old = [win("@0", 3, "work"), win("@2", 4, "work-2"),
           win("@3", 5, "work-3")]
    assert server._tmux_work_renames(old, OWNER, CTRL_NAME, "@0") == [
        ("@0", CTRL_NAME), ("@2", CTRL_NAME + "-2"),
        ("@3", CTRL_NAME + "-3")]


def test_a_window_already_in_the_new_format_is_not_renamed():
    windows = [win("@0", 1, CTRL_NAME), win("@2", 2, CTRL_NAME + "-2")]
    assert server._tmux_work_renames(windows, OWNER, CTRL_NAME, "@0") == []


def test_another_owners_legacy_work_window_is_never_renamed():
    other = win("@4", 5, "work", owner=OTHER)
    assert server._tmux_work_renames([win("@0", 3, "work"), other],
                                     OWNER, CTRL_NAME, "@0") == [
        ("@0", CTRL_NAME)]
    # 没有自己的窗口时，看到别人的旧窗口也不做任何事
    assert server._tmux_work_renames([other], OWNER, CTRL_NAME, None) == []


def test_a_user_window_is_never_renamed():
    user = {"id": "@9", "index": "9", "name": "work", "kind": "", "owner": ""}
    assert server._tmux_work_renames([win("@0", 3, "work"), user],
                                     OWNER, CTRL_NAME, "@0") == [
        ("@0", CTRL_NAME)]


def test_a_name_taken_by_another_window_is_skipped():
    """别的客户端的窗口已经占了 base：旧 work 窗退到 -2，不制造重名。"""
    foreign = win("@4", 5, CTRL_NAME, owner=OTHER)
    assert server._tmux_work_renames([win("@0", 3, "work"), foreign],
                                     OWNER, CTRL_NAME, "@0") == [
        ("@0", CTRL_NAME + "-2")]


def test_duplicate_new_format_names_are_disambiguated():
    """两个窗口都叫 base（tmux 允许重名）：只保留一个，另一个退到 -2。"""
    windows = [win("@0", 1, CTRL_NAME), win("@2", 2, CTRL_NAME)]
    assert server._tmux_work_renames(windows, OWNER, CTRL_NAME, "@0") == [
        ("@2", CTRL_NAME + "-2")]


def test_a_legacy_window_does_not_displace_a_valid_suffix_window():
    """已有 base 和 base-2 时，旧 work 窗只能拿 base-3，合法窗口一个都不动。"""
    windows = [win("@0", 1, "work"), win("@2", 2, CTRL_NAME),
               win("@3", 3, CTRL_NAME + "-2")]
    assert server._tmux_work_renames(windows, OWNER, CTRL_NAME, "@2") == [
        ("@0", CTRL_NAME + "-3")]


def test_the_first_task_splits_left_and_right():
    """# 新契约 D2: n=1 时从唯一的 pane 往右拆，原 pane 留在左上。"""
    plan = server._tmux_plan_pane([WORK],
                                  [pane("@0", "%0", state=server.TMUX_CONTROL_STATE)],
                                  OWNER)
    assert plan == {"action": "split", "window": "@0", "target": "%0", "dir": "-h"}


def test_the_second_task_splits_the_right_pane_down():
    """# 新契约 D2: n=2 时拆右侧（left 最大 = 任务1），任务1 右上、任务2 右下。"""
    panes = [pane("@0", "%0", state=server.TMUX_CONTROL_STATE),
             pane("@0", "%1", left=41)]
    plan = server._tmux_plan_pane([WORK], panes, OWNER)
    assert plan["action"] == "split" and plan["dir"] == "-v"
    assert plan["target"] == "%1"                 # 右侧那一格（任务1）


def test_the_third_task_splits_the_left_pane_down():
    """# 新契约 D2: n=3 时拆左侧（left 最小 = 控制 pane），任务3 落到左下。"""
    panes = [pane("@0", "%0", state=server.TMUX_CONTROL_STATE),
             pane("@0", "%1", left=41, top=0),
             pane("@0", "%2", left=41, top=21)]
    plan = server._tmux_plan_pane([WORK], panes, OWNER)
    assert plan["action"] == "split" and plan["dir"] == "-v"
    assert plan["target"] == "%0"                 # 左侧那一格（控制 pane）


def test_the_four_pane_limit_opens_a_new_work_window_for_the_next_task():
    """# 新契约 D1/D2: 每窗 3 个任务 pane；唯一 dashboard 在最前面的工作窗口；
    满窗后开 dsh-<tag>-2。"""
    panes = [pane("@0", "%0", state=server.TMUX_CONTROL_STATE)] + [
        pane("@0", f"%{i}", left=(i - 1) % 2 * 41, top=(i - 1) // 2 * 21)
        for i in range(1, 4)]
    plan = server._tmux_plan_pane([WORK], panes, OWNER)
    assert plan == {"action": "new-window"}


def test_an_idle_pane_is_reused_before_splitting():
    """# 新契约 D2/D5: 空闲任务 pane 优先复用；控制 pane 永不被当成任务。"""
    panes = [pane("@0", "%0", state=server.TMUX_CONTROL_STATE),
             pane("@0", "%1"), pane("@0", "%2", state="idle", since=5)]
    plan = server._tmux_plan_pane([WORK], panes, OWNER)
    assert plan == {"action": "reuse", "pane": "%2", "window": "@0"}


def test_a_pane_a_human_opened_is_never_used_or_split_into():
    """# 新契约 D1: state 为空的 pane 不是本服务器的，整个窗口都不碰。"""
    panes = [pane("@0", "%0", state=server.TMUX_CONTROL_STATE),
             pane("@0", "%1", state="")]          # 没有 @agent_state：不是我们的
    assert server._tmux_plan_pane([WORK], panes, OWNER) == {"action": "new-window"}


def test_a_pane_running_a_program_or_in_copy_mode_is_not_idle():
    """# 新契约 D2: vim / copy-mode 的 pane 不可复用，但仍可继续拆控制 pane。"""
    panes = [pane("@0", "%0", state=server.TMUX_CONTROL_STATE),
             pane("@0", "%1", state="idle", cmd="vim"),
             pane("@0", "%2", state="idle", mode="1")]
    # 这两个 pane 不能复用；但同窗口还能拆（拆本身不会往 pane 里键入）
    assert server._tmux_plan_pane([WORK], panes, OWNER) == {
        "action": "split", "window": "@0", "target": "%0", "dir": "-v"}


# ---- 回收器 -----------------------------------------------------------------

def test_reclaim_kills_only_panes_past_their_idle_ttl():
    """# 新契约 D5: 只回收超过 TTL 的空闲任务 pane。"""
    panes = [pane("@0", "%0", state=server.TMUX_CONTROL_STATE),
             pane("@0", "%1", state="idle", since=900),      # 100s 前
             pane("@0", "%2", state="idle", since=990),      # 10s 前
             pane("@0", "%3", state="busy", since=0)]
    assert server._tmux_reclaim_plan([WORK], panes, now=1000, ttl=60,
                                     control_window="@0", owner=OWNER) == {
        "panes": ["%1"], "windows": []}


def test_reclaim_never_touches_busy_or_copy_mode_panes_even_when_old():
    """# 新契约 D5: busy / copy-mode / 控制 pane 永不被回收。"""
    panes = [pane("@0", "%0", state=server.TMUX_CONTROL_STATE, since=1),
             pane("@0", "%1", state="busy", since=1),
             pane("@0", "%2", state="idle", mode="1", since=1)]
    assert server._tmux_reclaim_plan([WORK], panes, now=1000, ttl=60,
                                     control_window="@0", owner=OWNER) == {
        "panes": [], "windows": []}


def test_a_control_pane_is_never_reclaimed_even_with_an_ancient_since():
    """# 新契约 D5: state=control 不是 idle，显式钉住控制 pane 不进回收名单。"""
    panes = [pane("@0", "%0", state=server.TMUX_CONTROL_STATE, since=-10 ** 9)]
    assert server._tmux_reclaim_plan([WORK], panes, now=1000, ttl=0,
                                     control_window="@0", owner=OWNER) == {
        "panes": [], "windows": []}


def test_reclaim_removes_the_surplus_idle_panes_above_four_per_window():
    """# 新契约 D5: 每窗上限 3 个任务 pane，多出的空闲 pane 从最旧的开始回收。"""
    panes = [pane("@0", "%0", state=server.TMUX_CONTROL_STATE)] + [
        pane("@0", f"%{i}", state="idle", since=i) for i in range(1, 7)]
    plan = server._tmux_reclaim_plan([WORK], panes, now=1000, ttl=10 ** 9,
                                     control_window="@0", owner=OWNER)
    assert plan["panes"] == ["%1", "%2", "%3"]      # 7 格里多出的 3 个
    assert plan["windows"] == []


def test_reclaim_never_empties_the_primary_work_window():
    """主窗 pane 全是 idle 时也要留一格：清空会让 tmux 关窗，唯一窗口时还会杀会话。"""
    panes = [pane("@0", "%0", state="idle", since=1),
             pane("@0", "%1", state="idle", since=2)]
    assert server._tmux_reclaim_plan([WORK], panes, now=1000, ttl=60,
                                     control_window="@0", owner=OWNER) == {
        "panes": ["%0"], "windows": []}


def test_a_foreign_pane_is_never_reclaimed():
    """# 新契约 D5: 用户手工开的 pane 不回收，也不因它关闭窗口。"""
    panes = [pane("@0", "%0", state=server.TMUX_CONTROL_STATE),
             pane("@0", "%1", state="", since=1)]
    assert server._tmux_reclaim_plan([WORK], panes, now=1000, ttl=0,
                                     control_window="@0", owner=OWNER) == {
        "panes": [], "windows": []}


def test_a_secondary_window_goes_away_when_its_tasks_are_all_idle():
    """# 新契约 D5: 第 2+ 工作窗任务 pane 全回收时只关窗口。"""
    panes = [pane("@0", "%0", state=server.TMUX_CONTROL_STATE),
             pane("@2", "%10", state=server.TMUX_CONTROL_STATE),
             pane("@2", "%11", state="idle", since=1)]
    plan = server._tmux_reclaim_plan([WORK, WORK2], panes, now=1000, ttl=60,
                                     control_window="@0", owner=OWNER)
    assert plan == {"panes": [], "windows": ["@2"]}


def test_cleanup_never_kills_a_pane_a_human_opened(monkeypatch, lockdir):
    """销毁路径的最后一层：cleanup 只 kill idle；foreign pane 还挡住整窗和会话。"""
    kills = []

    async def live(p, s, tm):
        return [WORK, WORK2], [
            pane("@0", "%0", state="idle"),
            pane("@2", "%10", state=""),          # 用户手工开的
            pane("@2", "%11", state="idle"),
        ]

    async def control(p, s, tm, script, timeout=server.TMUX_SHELL_TIMEOUT,
                      readonly=False):
        kills.append(script)
        return {"status": "done", "rc": 0, "body": []}

    monkeypatch.setattr(server, "_tmux_live", live)
    monkeypatch.setattr(server, "_tmux_control", control)
    rec = run(server._tmux_cleanup(None, {"id": TAB}, tmux_state(),
                                   kill_session=True))
    assert rec["foreign"] == ["%10"]
    assert rec["closed"] == [] and rec["session_killed"] is False
    assert all("%10" not in x for x in kills)
    # 主窗只剩空闲 pane 时保留一格锚点，不清空窗口
    assert all("kill-pane -t %0" not in x for x in kills)
    assert all("kill-window" not in x or "@2" not in x for x in kills)


def test_the_primary_window_is_never_closed_even_when_only_control_remains():
    """# 新契约 D5: 第 1 工作窗是任务池锚点，只剩控制 pane 也保留。"""
    panes = [pane("@0", "%0", state=server.TMUX_CONTROL_STATE)]
    assert server._tmux_reclaim_plan([WORK], panes, now=1000, ttl=0,
                                     control_window="@0", owner=OWNER) == {
        "panes": [], "windows": []}


def test_a_secondary_window_with_a_busy_task_is_left_alone():
    """# 新契约 D5: 第 2+ 工作窗还有 busy 任务时不关窗。"""
    panes = [pane("@0", "%0", state=server.TMUX_CONTROL_STATE),
             pane("@2", "%10", state=server.TMUX_CONTROL_STATE),
             pane("@2", "%11", state="busy", since=1)]
    assert server._tmux_reclaim_plan([WORK, WORK2], panes, now=1000, ttl=60,
                                     control_window="@0", owner=OWNER) == {
        "panes": [], "windows": []}


# ---- 共享会话：一个客户端绝不碰另一个客户端的 pane / 窗口 ---------------------

def test_reclaim_never_kills_another_owners_idle_pane():
    """共享 agent 会话里，TTL 到期的别的 owner 的 idle pane 不在回收名单里。"""
    panes = [pane("@0", "%0", state="busy"),                # ours, keeps primary alive
             pane("@0", "%1", state="idle", since=1),        # ours, expired
             pane("@4", "%40", state="idle", since=1, owner=OTHER)]
    plan = server._tmux_reclaim_plan([WORK, OTHER_WORK], panes, now=1000, ttl=60,
                                     owner=OWNER)
    assert plan == {"panes": ["%1"], "windows": []}


def test_reclaim_never_closes_another_owners_work_window():
    """第 2+ 窗口即使全是 idle，只要不是自己的 owner，就不关。"""
    panes = [pane("@0", "%0", state="busy"),
             pane("@4", "%40", state="idle", since=1, owner=OTHER)]
    assert server._tmux_reclaim_plan([WORK, OTHER_WORK], panes, now=1000, ttl=0,
                                     owner=OWNER) == {"panes": [], "windows": []}


def test_plan_never_reuses_another_owners_idle_pane():
    """别的 owner 的窗口再空，也不能拿它的 pane 跑自己的任务。"""
    full = [pane("@0", f"%{i}", left=(i % 2) * 41, top=(i // 2) * 21)
            for i in range(4)]
    other = [pane("@4", "%40", state="idle", since=1, owner=OTHER)]
    assert server._tmux_plan_pane([WORK, OTHER_WORK], full + other, OWNER) == {
        "action": "new-window"}


def test_plan_never_splits_a_work_window_owned_by_someone_else():
    """没有自己的窗口时开新窗口，绝不去拆别人的 work 窗口。"""
    assert server._tmux_plan_pane(
        [OTHER_WORK], [pane("@4", "%40", state="idle", owner=OTHER)], OWNER) == {
        "action": "new-window"}


def test_cleanup_in_a_shared_session_leaves_the_other_owner_alone(monkeypatch,
                                                                   lockdir):
    """回收 / 关标签时别的 owner 的 pane 和窗口原样保留，会话也不能被端掉。"""
    kills = []

    async def live(p, s, tm):
        return [WORK, OTHER_WORK], [
            pane("@0", "%0", state="idle"),              # ours
            pane("@4", "%40", state="idle", owner=OTHER),
        ]

    async def control(p, s, tm, script, timeout=server.TMUX_SHELL_TIMEOUT,
                      readonly=False):
        kills.append(script)
        return {"status": "done", "rc": 0, "body": []}

    monkeypatch.setattr(server, "_tmux_live", live)
    monkeypatch.setattr(server, "_tmux_control", control)
    rec = run(server._tmux_cleanup(None, {"id": TAB}, tmux_state(),
                                   kill_session=True))
    assert rec["foreign"] == ["%40"]
    assert rec["killed"] == [] and rec["closed"] == []
    assert rec["session_killed"] is False
    assert all("%40" not in x for x in kills)
    assert all("@4" not in x for x in kills)


def test_reclaim_keeps_the_primary_anchor_when_all_panes_are_ours():
    """隔离不能把原有的锚点规则弄丢：主窗全是 idle 时仍留一格。"""
    panes = [pane("@0", "%0", state="idle", since=1),
             pane("@4", "%40", state="idle", since=1, owner=OTHER)]
    plan = server._tmux_reclaim_plan([WORK, OTHER_WORK], panes, now=1000, ttl=60,
                                     owner=OWNER)
    assert plan == {"panes": [], "windows": []}


# ---- 完成判据只认 marker，不认提示符 ----------------------------------------

def test_extraction_needs_only_the_end_marker_not_a_prompt():
    lines = ["│─ border ─│", "KCS-kcrc-abc", "hello", "kcrc-abc=0", "│─ border ─│"]
    got = server._tmux_extract(lines, "KCS-kcrc-abc", server._rc_re("kcrc-abc"))
    assert got == (["hello"], 0)


def test_extraction_returns_none_while_the_marker_is_absent():
    lines = ["│─ border ─│", "still working", "│─ border ─│"]
    assert server._tmux_extract(lines, "KCS-kcrc-abc",
                                server._rc_re("kcrc-abc")) is None


class BorderTerm(FakeTerm):
    """命令跑完后只画边框和 marker，不再出现提示符：tmux 分屏后的真实观感。"""

    def _finish(self, mark, rc):
        if mark:
            self.lines += ["", f"{mark}={rc}"]
        self.lines.append("│ " + "─" * 20 + " │")


def test_run_locked_marker_only_finishes_without_a_prompt(monkeypatch, lockdir):
    term = BorderTerm(TAB, prompt="me@box %")
    bridge = FakeBridge([term])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    term.outputs["echo hi"] = ["hi"]
    mark = server._rc_mark()
    status, last, _ = run(server._run_locked(
        bridge, {"id": TAB, "name": "itest", "connected": True},
        server._with_rc_posix("echo hi", mark), 2,
        rc_re=server._rc_re(mark), marker_only=True))
    assert status == "done"
    assert any(line.strip() == f"{mark}=0" for line in last)


def test_without_marker_only_the_same_screen_times_out(monkeypatch, lockdir):
    term = BorderTerm(TAB, prompt="me@box %")
    bridge = FakeBridge([term])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    term.outputs["echo hi"] = ["hi"]
    mark = server._rc_mark()
    status, _, _ = run(server._run_locked(
        bridge, {"id": TAB, "name": "itest", "connected": True},
        server._with_rc_posix("echo hi", mark), 1,
        rc_re=server._rc_re(mark), marker_only=False))
    assert status == "timeout"


# ---- 离线安装命令 -----------------------------------------------------------

@pytest.mark.parametrize("path,needle", [
    ("/tmp/tmux.deb", "apt-get install -y"),
    ("/tmp/tmux.rpm", "rpm -Uvh"),
    ("/tmp/tmux.tar.gz", "tar xzf"),
])
def test_offline_package_install_commands_are_chosen_by_suffix(path, needle):
    assert needle in server._tmux_package_install_cmd(path)


def test_tmux_note_tells_the_agent_plain_mode_is_still_usable():
    note = server._tmux_note({"enabled": True, "version": None, "state": None,
                              "note": "该主机没有 tmux"})
    assert "没有 tmux" in note and "plain" not in note
    note = server._tmux_note({"enabled": True, "version": None, "state": None,
                              "error": "探测失败"})
    assert "plain 模式继续" in note


def _note_state(oob_ok, **extra):
    st = {"session": "agent", "oob": {"ok": oob_ok, "kind": "local"}}
    st.update(extra)
    return {"enabled": True, "version": "3.3a", "state": st, "note": ""}


def test_tmux_note_never_reports_a_control_pane_the_oob_channel_makes_useless():
    """带外通道正常时控制 pane 不参与编排：状态文件里的 control_pane 可能是早已被
    kill 掉的残留（要等下一次 live 查询才清），报告它会让 agent 以为还有个活的控制窗。
    降级时正相反——控制 pane 就是编排通道，必须如实报出来。"""
    stale = _note_state(True, control_pane="%3", control_name="work")
    note = server._tmux_note(stale)
    assert "%3" not in note
    assert "不需要控制 pane" in note

    down = server._tmux_note(
        _note_state(False, control_pane="%7", control_name="kcctl-abcd1234"))
    assert "%7" in down and "kcctl-abcd1234" in down

    missing = server._tmux_note(_note_state(False))
    assert "尚未建立" in missing


# ---- 只读快路径 / 自适应轮询 / 批量轮询 ------------------------------------

class ControlPage:
    """控制 pane 的假屏：read 返回稳定提示符，input 到 Enter 时把开始/结束标记画上去。
    `change_on_read` 让第 N 次 read 返回另一块画面，用来验证写路径的 SETTLE 检查。"""

    def __init__(self, lines=None, prompt_line="me@box $", before="me@box $ ",
                 status=True, active=CTRL_NAME, active_pane=CTRL_PANE,
                 change_on_read=None):
        self.lines = list(lines or ["old output"])
        self.prompt_line = prompt_line
        self.before = before
        self.status = status
        self.active = active
        self.active_pane = active_pane
        self.change_on_read = change_on_read or {}
        self.typed = []
        self.reads = 0
        self.after = False           # 命令执行后（同窗结构下画面会被右侧边框污染）
        self._buf = ""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def _screen(self):
        lines = list(self.lines)
        if self.status:
            lines.append(f"{server.TMUX_STATUS_SENTINEL}>>KC:{self.active}<<"
                         f">>KCP:{self.active_pane}<<")
        return {"lines": lines, "prompt_row": 0, "prompt_line": self.prompt_line,
                "before_cursor": self.before, "cursor_row": 0, "cursor_x": 0,
                "cols": 120}

    async def call(self, fn, *args):
        if fn == "read":
            self.reads += 1
            if self.reads in self.change_on_read:
                self.lines = list(self.change_on_read[self.reads])
            return self._screen()
        if fn != "input":
            raise RuntimeError(f"unexpected bridge call {fn}")
        data = args[1]
        self.typed.append(data)
        if isinstance(data, bytes):
            return True
        if data == server.TMUX_CLEAR_INPUT:
            # 行编辑键只清输入行；没有提示符（有程序在跑）时清不出提示符。
            self._buf = ""
            if self.prompt_line.startswith("me@box $"):
                self.prompt_line, self.before = "me@box $", "me@box $ "
            return True
        self._buf += data
        while "\r" in self._buf:
            buf, self._buf = self._buf.split("\r", 1)
            m = re.search(r"KCS-(kcrc-[0-9a-f]+)", buf)
            if m:
                mark = m.group(1)
                # 控制命令末尾会打印自己的几何行（TMUX_GEOM_CMD）；它不在
                # start..mark 正文区间内，只用来校准裁剪范围。
                self.lines += [f"KCS-{mark}", "control output", f"{mark}=0",
                               "KCG|0|0|80|40"]
                self.after = True
        return True


class RowControlPage(ControlPage):
    """ControlPage whose read() also carries physical rows (raw_lines).

    The first `height` rows are the control pane (self.lines, blank-padded); the rows
    after them simulate a pane split below the control pane. `neighbor_on_read` swaps
    those neighbour rows on a given read, which is exactly the pollution the row crop
    must ignore. ControlPage's KCG line says 80x40, so the fake pane is 40 rows tall."""

    def __init__(self, neighbor=(), neighbor_on_read=None, height=40,
                 cursor_y=0, *a, **kw):
        super().__init__(*a, **kw)
        self.neighbor = list(neighbor)
        self.neighbor_on_read = neighbor_on_read or {}
        self.height = height
        self.cursor_y = cursor_y

    def _screen(self):
        data = super()._screen()
        rows = list(self.lines)
        rows += [""] * max(0, self.height - len(rows))
        rows += list(self.neighbor)
        data["raw_lines"] = rows
        data["base_y"] = 0
        data["cursor_y"] = self.cursor_y
        data["cols"] = 120
        return data

    async def call(self, fn, *args):
        if fn == "read":
            change = self.neighbor_on_read.get(self.reads + 1)
            if change is not None:
                self.neighbor = list(change)
        return await super().call(fn, *args)


def record_sleeps(monkeypatch):
    sleeps = []
    real = asyncio.sleep

    async def fake(delay, *a, **kw):
        sleeps.append(delay)
        await real(0)

    monkeypatch.setattr(server.asyncio, "sleep", fake)
    return sleeps


def test_a_readonly_control_command_does_not_pay_the_settle_wait(monkeypatch, lockdir):
    """# 新契约 D3: 只读命令仍确认控制 pane，但不付 SETTLE 双读。"""
    page = ControlPage()
    sleeps = record_sleeps(monkeypatch)
    out = run(server._tmux_control_locked(
        page, {"id": TAB, "name": "itest"}, tmux_state(), "tmux list-windows",
        readonly=True))
    assert out["status"] == "done" and out["rc"] == 0
    # 只读路径：进入控制 pane 一次 read + 第一次轮询一次 read，没有 SETTLE 双读。
    assert page.reads == 2
    assert all(d < server.SETTLE for d in sleeps)
    assert server.SETTLE not in sleeps
    assert sleeps == [server.TMUX_POLL_FAST]


def test_a_control_command_types_the_body_and_the_enter_in_one_input(monkeypatch, lockdir):
    """# 新契约 D4: 控制 pane 一直用单次 input 送达正文与回车。"""
    page = ControlPage()
    record_sleeps(monkeypatch)
    out = run(server._tmux_control_locked(
        page, {"id": TAB, "name": "itest"}, tmux_state(), "tmux list-windows",
        readonly=True))
    assert out["status"] == "done"
    # 正文与回车同一次 input：中间没有可被外部 select-window 插进来的空档。
    assert len(page.typed) == 1
    assert "KCS-" in page.typed[0] and page.typed[0].endswith("\r")


def test_a_half_typed_command_on_the_control_line_is_cleared(monkeypatch, lockdir):
    """# 新契约 D4: 控制 pane 输入行的残留仍用编辑键清掉，绝不补回车。"""
    page = ControlPage(prompt_line="me@box $ tmux list-",
                       before="me@box $ tmux list-")
    record_sleeps(monkeypatch)
    monkeypatch.setattr(server, "TMUX_PROMPT_WAIT", 0.01)
    out = run(server._tmux_control_locked(
        page, {"id": TAB, "name": "itest"}, tmux_state(), "tmux list-windows",
        readonly=True))
    assert out["status"] == "done"
    assert page.typed[0] == server.TMUX_CLEAR_INPUT
    assert any("KCS-" in str(x) and str(x).endswith("\r") for x in page.typed[1:])


def test_a_write_control_command_still_does_the_settle_stability_check(monkeypatch, lockdir):
    """# 新契约 D3: 写命令仍要求控制 pane 画面在 SETTLE 后保持稳定。"""
    page = ControlPage()
    sleeps = record_sleeps(monkeypatch)
    out = run(server._tmux_control_locked(
        page, {"id": TAB, "name": "itest"}, tmux_state(),
        "tmux set-option -p -t %3 @agent_state idle"))
    assert out["status"] == "done"
    assert sleeps[0] == server.SETTLE
    assert page.reads == 3                 # 进入控制 pane + SETTLE 前 + SETTLE 后


def test_a_write_control_command_still_refuses_a_moving_screen(monkeypatch, lockdir):
    """# 新契约 D3: 控制 pane 画面仍在变化时拒绝键入。"""
    page = ControlPage(change_on_read={2: ["something changed"]})
    sleeps = record_sleeps(monkeypatch)
    with pytest.raises(RuntimeError, match="画面仍在变化"):
        run(server._tmux_control_locked(
            page, {"id": TAB, "name": "itest"}, tmux_state(),
            "tmux set-option -p -t %3 @agent_state idle"))
    assert server.SETTLE in sleeps
    assert all("KCS-" not in str(x) for x in page.typed)


def test_the_settle_check_ignores_output_in_panes_below_the_control_pane(monkeypatch, lockdir):
    """# 新契约 D3: split -v 之后，控制 pane 的列范围下方是另一个任务 pane；它的
    输出变化不能算控制 pane 画面变化（真实 CDP：新会话第 4 条并发命令被误拒）。"""
    page = RowControlPage(neighbor=["", ""],
                          neighbor_on_read={2: ["task1_DONE", "kcrc-next=0"]})
    record_sleeps(monkeypatch)
    out = run(server._tmux_control_locked(
        page, {"id": TAB, "name": "itest"}, tmux_state(),
        "tmux set-option -p -t %3 @agent_state idle"))
    assert out["status"] == "done"
    assert any("KCS-" in str(x) and str(x).endswith("\r") for x in page.typed)


def test_the_settle_check_still_refuses_a_change_inside_the_control_pane(
        monkeypatch, lockdir):
    page = RowControlPage(change_on_read={2: ["control pane changed"]})
    record_sleeps(monkeypatch)
    with pytest.raises(RuntimeError, match="画面仍在变化"):
        run(server._tmux_control_locked(
            page, {"id": TAB, "name": "itest"}, tmux_state(),
            "tmux set-option -p -t %3 @agent_state idle"))
    assert all("KCS-" not in str(x) for x in page.typed)


def test_control_view_crops_rows_and_columns_to_the_pane():
    """# 新契约 D3: 行（下方邻居 pane）和列（右侧邻居 pane）都必须裁掉。"""
    tm = tmux_state()
    tm["control_rect"] = [0, 0, 10, 3]
    read = {"raw_lines": ["me@box $ ", "old output" + "│ TASK_SIDE", "",
                          "TASK_BELOW", "TASK_BELOW2"],
            "lines": ["joined logical line"], "prompt_line": "me@box $ ",
            "before_cursor": "me@box $ ", "cursor_row": 0, "cursor_y": 0,
            "base_y": 0, "cursor_x": 9, "cols": 120}
    view = server._tmux_control_view(read, tm)
    assert view["lines"] == ["me@box $ ", "old output", ""]
    assert server._at_prompt(view) is True


def test_extract_never_returns_lines_from_a_pane_below_the_control_pane():
    """# 新契约 D3: 行裁剪后，邻居 pane 里同名的结束标记不会抢走控制 pane 的正文。"""
    tm = tmux_state()
    tm["control_rect"] = [0, 0, 80, 4]
    read = {"raw_lines": ["KCS-kcrc-abc", "control output", "kcrc-abc=0", "",
                          "kcrc-abc=99", "TASK_BELOW"],
            "lines": [], "prompt_line": "me@box $ ", "before_cursor": "me@box $ ",
            "cursor_row": 0, "cursor_y": 0, "base_y": 0, "cursor_x": 9, "cols": 120}
    view = server._tmux_control_view(read, tm)
    got = server._tmux_extract(server._clean(view["lines"]), "KCS-kcrc-abc",
                               server._rc_re("kcrc-abc"))
    assert got == (["control output"], 0)


def test_a_rect_that_does_not_fit_the_screen_is_refused_without_typing(
        monkeypatch, lockdir):
    """# 新契约 D3: 几何行还没校准、rect 越界时不能拿它当控制 pane 判据，拒绝键入。"""
    tm = tmux_state()
    tm["control_rect"] = [0, 0, 80, 99]
    page = RowControlPage()
    record_sleeps(monkeypatch)
    with pytest.raises(RuntimeError, match="几何与画面不一致"):
        run(server._tmux_control_locked(
            page, {"id": TAB, "name": "itest"}, tm, "tmux list-windows",
            readonly=True))
    assert page.typed == []


def test_on_control_fallback_uses_the_visible_cursor_row():
    """# 新契约 D3: control_rect 是可见屏坐标；scrollback 后的 cursor_row 要先减 baseY。"""
    tm = tmux_state()
    read = screen(marker=False, row=47, col=10)
    read["base_y"], read["cursor_y"] = 25, 22
    assert server._tmux_on_control(read, tm) is True
    read["cursor_y"] = 47
    assert server._tmux_on_control(read, tm) is False


def test_a_control_command_is_refused_when_the_control_pane_is_not_at_a_prompt(
        monkeypatch, lockdir):
    """# 新契约 D3: 控制 pane 被程序占用时只发编辑键，然后报错。"""
    page = ControlPage(prompt_line="", before="")
    record_sleeps(monkeypatch)
    monkeypatch.setattr(server, "TMUX_PROMPT_WAIT", 0.01)
    for readonly in (True, False):
        with pytest.raises(RuntimeError, match="不在 shell 提示符"):
            run(server._tmux_control_locked(
                page, {"id": TAB, "name": "itest"}, tmux_state(),
                "tmux list-windows", readonly=readonly))
    # 只试行编辑键（清不掉说明真有程序占着），命令正文一个字都没发。
    assert page.typed == [server.TMUX_CLEAR_INPUT] * 2
    assert all("KCS-" not in str(x) for x in page.typed)


def test_a_control_command_is_refused_when_the_tab_left_tmux(monkeypatch, lockdir):
    """# 新契约 D3: 状态栏消失（已离开 tmux）时不键入任何东西。"""
    page = ControlPage(status=False, active=None)
    record_sleeps(monkeypatch)
    with pytest.raises(RuntimeError, match="不在 tmux 界面"):
        run(server._tmux_control_locked(
            page, {"id": TAB, "name": "itest"}, tmux_state(),
            "tmux list-windows", readonly=True))
    assert page.typed == []


def test_a_readonly_command_still_confirms_the_active_pane(monkeypatch, lockdir):
    """# 新契约 D3/D4: 窗口对但活动 pane 不是控制 pane，仍算未切回。"""
    page = ControlPage(active=CTRL_NAME, active_pane="%9")
    record_sleeps(monkeypatch)
    monkeypatch.setattr(server, "TMUX_SWITCH_WAIT", 0.01)
    with pytest.raises(RuntimeError, match="无法确认"):
        run(server._tmux_control_locked(
            page, {"id": TAB, "name": "itest"}, tmux_state(),
            "tmux list-windows", readonly=True))
    assert all("list-windows" not in str(x) for x in page.typed)


def test_control_markers_survive_the_pane_border_and_adjacent_output(monkeypatch,
                                                                    lockdir):
    """# 新契约 D3/D4: 控制 pane 只占左半时，整屏行右侧的 │ 边框和相邻任务 pane
    内容会让 marker 行变成 `kcrc-...=0 │ ...`；命令末尾的 KCG 几何行必须先校准
    裁剪范围，开始/结束标记与正文才读得到（同窗结构并发分配超时的根因）。"""
    class SplitScreen(ControlPage):
        def _screen(self):
            data = super()._screen()
            data["cols"] = 200             # 整窗宽 160 必须先于 KCG 校准通过边界检查
            if not self.after:
                return data                # 命令前控制 pane 还是整窗宽
            data["lines"] = [ln.ljust(80) + "│ TASK_SIDE" for ln in data["lines"]]
            data["prompt_line"] = (data["prompt_line"] or "").ljust(80) + "│ TASK_SIDE"
            return data

    page = SplitScreen()
    tm = tmux_state()
    tm["control_rect"] = [0, 0, 160, 40]   # 命令开始前的旧布局（整窗宽）
    record_sleeps(monkeypatch)
    out = run(server._tmux_control_locked(
        page, {"id": TAB, "name": "itest"}, tm, "tmux list-windows", readonly=True))
    assert out["status"] == "done" and out["rc"] == 0
    assert out["body"] == ["control output"]
    assert all("TASK_SIDE" not in ln for ln in out["body"])
    assert tm["control_rect"] == [0, 0, 80, 40]


def test_the_control_view_crops_the_prompt_at_a_stale_pane_border():
    """# 新契约 D3: rect 过期时提示符行在光标右侧的 │ 处截断，_at_prompt 不被
    相邻 pane 的内容骗过。"""
    tm = tmux_state()
    tm["control_rect"] = [0, 0, 160, 40]      # 比实际窗格宽：列裁剪救不了
    read = {"lines": ["me@box $ " + " " * 60 + "│ TASK SIDE"],
            "prompt_line": "me@box $ " + " " * 60 + "│ TASK SIDE",
            "before_cursor": "me@box $ ", "cursor_row": 0, "cursor_x": 9}
    view = server._tmux_control_view(read, tm)
    assert view["prompt_line"] == "me@box $ " + " " * 60
    assert server._at_prompt(view) is True


def test_strip_removes_the_control_pane_marker_and_borders():
    """# 新契约 D6: 状态栏上的 >>KCP:%N<< 和 pane 边框都不回给 agent。"""
    lines = ["out", "│" + "─" * 10 + "│",
             f"{server.TMUX_STATUS_SENTINEL}>>KC:{CTRL_NAME}<<>>KCP:%0<<",
             "KC:dsh-tmux-unit-2", ">>KCP:%3<<", "KCG|0|0|80|40 │ TASK SIDE"]
    assert server._tmux_strip(lines) == ["out"]


def test_configure_marks_pane_zero_idle_and_installs_the_pane_marker(monkeypatch):
    """# 新契约: 正常路径没有控制 pane；工作窗口第 0 格是普通任务 pane（idle）。"""
    scripts = []

    async def fake(p, s, shell, script, timeout):
        scripts.append(script)
        return {"status": "done", "rc": 0,
                "body": ["KCPREFIX", "prefix C-b", "KCCONTROL||",
                         "KCWINDOWS", f"@0|1|dsh-tmux-unit|work|{OWNER}"]}

    monkeypatch.setattr(server, "_tmux_plain_run", fake)
    tm = run(server._tmux_configure(None, {"id": TAB}, {"kind": "posix"}, "agent",
                                    OWNER, True, TAG, False))
    assert tm["work_name"] == CTRL_NAME
    assert tm["control_pane"] is None and tm["control_rect"] is None
    assert tm["control_window"] is None and tm["control_name"] is None
    script = scripts[0]
    assert "status-right" in script and server.TMUX_PANE_MARK in script
    assert "status-interval" in script and "status-right-length" in script
    # 会话级鼠标模式，不碰 global
    assert "mouse on" in script
    assert "@agent_state idle" in script
    assert "@agent_window work" in script
    assert f"@agent_owner {OWNER}" in script
    assert "pane_index" in script
    # 末尾冒号让 tmux 追加窗口；只给会话名在 base-index 1 的机器上会撞索引。
    assert "new-window -d -t agent: -n" in script
    # 已有窗口只迁移 control 标记，不会把用户自己的 pane 标成 idle
    assert 'fresh=0' in script and '$2=="control"' in script
    assert sh_syntax_ok(script)[0]


def test_configure_never_claims_another_owners_work_window(monkeypatch):
    """共享会话里只按 @agent_owner 找窗口；别人的 work 窗口不会被认成自己的。"""
    scripts = []

    async def fake(p, s, shell, script, timeout):
        scripts.append(script)
        return {"status": "done", "rc": 0,
                "body": ["KCPREFIX", "prefix C-b", "KCCONTROL||",
                         "KCWINDOWS", f"@4|4|cc-other|work|{OTHER}"]}

    monkeypatch.setattr(server, "_tmux_plain_run", fake)
    tm = run(server._tmux_configure(None, {"id": TAB}, {"kind": "posix"}, "agent",
                                    OWNER, True, TAG, False))
    assert tm["work_name"] == CTRL_NAME
    script = scripts[0]
    assert f'$3=="work" && $4=="{OWNER}"' in script
    assert f'$4=="" && $2=="{CTRL_NAME}"' in script
    # 旧的“只要是 work 就是我的”条件必须消失
    assert '$3=="work"{print $1; exit}' not in script
    # 别人的 control 窗口同样不认领
    assert f'$2=="control" && $3=="{OWNER}"' in script
    assert sh_syntax_ok(script)[0]


def test_configure_renames_an_adopted_legacy_work_window(monkeypatch):
    """旧版本的工作窗名字停在 work：认领后要就地改成 <prefix>-<tag>。"""
    scripts = []

    async def fake(p, s, shell, script, timeout):
        scripts.append(script)
        name = CTRL_NAME if "tmux rename-window" in script else "work"
        return {"status": "done", "rc": 0,
                "body": ["KCPREFIX", "prefix C-b", "KCCONTROL||",
                         "KCWORK|@0", "KCWINDOWS",
                         f"@0|3|{name}|work|{OWNER}"]}

    monkeypatch.setattr(server, "_tmux_plain_run", fake)
    tm = run(server._tmux_configure(None, {"id": TAB}, {"kind": "posix"}, "agent",
                                    OWNER, True, TAG, False))
    assert len(scripts) == 2
    assert f"tmux rename-window -t @0 {CTRL_NAME}" in scripts[1]
    assert tm["work_name"] == CTRL_NAME and tm["work_base"] == CTRL_NAME
    assert sh_syntax_ok(scripts[1])[0]


def test_configure_renames_multiple_legacy_work_windows_without_collisions(
        monkeypatch):
    """多个旧 work 窗口依次拿 base / -2，且不会和已有名字撞。"""
    scripts = []

    async def fake(p, s, shell, script, timeout):
        scripts.append(script)
        if "tmux rename-window" in script:
            rows = [f"@0|3|{CTRL_NAME}|work|{OWNER}",
                    f"@2|4|{CTRL_NAME}-2|work|{OWNER}"]
        else:
            rows = [f"@0|3|work|work|{OWNER}",
                    f"@2|4|work-2|work|{OWNER}"]
        return {"status": "done", "rc": 0,
                "body": ["KCPREFIX", "prefix C-b", "KCCONTROL||",
                         "KCWORK|@0", "KCWINDOWS", *rows]}

    monkeypatch.setattr(server, "_tmux_plain_run", fake)
    tm = run(server._tmux_configure(None, {"id": TAB}, {"kind": "posix"}, "agent",
                                    OWNER, True, TAG, False))
    assert len(scripts) == 2
    assert f"tmux rename-window -t @0 {CTRL_NAME}" in scripts[1]
    assert f"tmux rename-window -t @2 {CTRL_NAME}-2" in scripts[1]
    assert tm["work_name"] == CTRL_NAME
    assert sh_syntax_ok(scripts[1])[0]


def test_configure_does_not_rename_an_already_new_work_window(monkeypatch):
    """名字已经是新格式时保持幂等：不额外发 rename-window，也不多一次往返。"""
    scripts = []

    async def fake(p, s, shell, script, timeout):
        scripts.append(script)
        return {"status": "done", "rc": 0,
                "body": ["KCPREFIX", "prefix C-b", "KCCONTROL||",
                         "KCWORK|@0", "KCWINDOWS",
                         f"@0|1|{CTRL_NAME}|work|{OWNER}"]}

    monkeypatch.setattr(server, "_tmux_plain_run", fake)
    tm = run(server._tmux_configure(None, {"id": TAB}, {"kind": "posix"}, "agent",
                                    OWNER, True, TAG, False))
    assert len(scripts) == 1
    assert "tmux rename-window" not in scripts[0]
    assert tm["work_name"] == CTRL_NAME


def test_the_early_dashboard_switch_defaults_on_and_can_be_disabled(monkeypatch):
    monkeypatch.delenv("TERMIUS_TMUX_EARLY_DASH", raising=False)
    assert server._tmux_early_dashboard() is True
    for value in ("off", "0", "no", "false"):
        monkeypatch.setenv("TERMIUS_TMUX_EARLY_DASH", value)
        assert server._tmux_early_dashboard() is False
    monkeypatch.setenv("TERMIUS_TMUX_EARLY_DASH", "on")
    assert server._tmux_early_dashboard() is True


def _configure_script(monkeypatch):
    scripts = []

    async def fake(p, s, shell, script, timeout):
        scripts.append(script)
        return {"status": "done", "rc": 0,
                "body": ["KCPREFIX", "prefix C-b", "KCCONTROL||", "",
                         "KCWORK|@0", "KCWINDOWS",
                         f"@0|1|{CTRL_NAME}|work|{OWNER}"]}

    monkeypatch.setattr(server, "_tmux_plain_run", fake)
    return scripts


def test_configure_probes_an_existing_window_for_the_early_dashboard(
        monkeypatch):
    scripts = _configure_script(monkeypatch)
    monkeypatch.setenv("TERMIUS_TMUX_EARLY_DASH", "1")
    run(server._tmux_configure(None, {"id": TAB}, {"kind": "posix"}, "agent",
                               OWNER, True, TAG, False))
    script = scripts[0]
    assert "pane_current_command" in script
    assert "@agent_state idle" in script
    assert sh_syntax_ok(script)[0]


def test_configure_still_creates_the_dashboard_for_a_new_session(monkeypatch):
    """新会话照旧建 dashboard；脚本里必须先查“是否已有 dashboard”再决定。"""
    scripts = _configure_script(monkeypatch)
    run(server._tmux_configure(None, {"id": TAB}, {"kind": "posix"}, "agent",
                               OWNER, False, TAG, False))
    script = scripts[0]
    assert "new-session -d -s agent" in script
    assert "fresh=1" in script
    assert "kc_hasdash" in script
    assert "@agent_state dashboard" in script
    assert "KCDASHPANE" in script
    assert sh_syntax_ok(script)[0]


def test_configure_skips_the_early_dashboard_probe_when_disabled(monkeypatch):
    scripts = _configure_script(monkeypatch)
    monkeypatch.setenv("TERMIUS_TMUX_EARLY_DASH", "off")
    run(server._tmux_configure(None, {"id": TAB}, {"kind": "posix"}, "agent",
                               OWNER, True, TAG, False))
    script = scripts[0]
    assert "pane_current_command" not in script
    assert sh_syntax_ok(script)[0]


def test_configure_never_renames_other_owners_or_user_windows(monkeypatch):
    """改名只作用于认领到的、owner 是自己的 work 窗口。"""
    scripts = []

    async def fake(p, s, shell, script, timeout):
        scripts.append(script)
        ours = CTRL_NAME if "tmux rename-window" in script else "work"
        return {"status": "done", "rc": 0,
                "body": ["KCPREFIX", "prefix C-b", "KCCONTROL||",
                         "KCWORK|@0", "KCWINDOWS",
                         f"@0|3|{ours}|work|{OWNER}",
                         f"@4|4|work|work|{OTHER}",
                         "@9|5|work||"]}

    monkeypatch.setattr(server, "_tmux_plain_run", fake)
    tm = run(server._tmux_configure(None, {"id": TAB}, {"kind": "posix"}, "agent",
                                    OWNER, True, TAG, False))
    assert len(scripts) == 2
    assert "tmux rename-window -t @0" in scripts[1]
    assert "rename-window -t @4" not in scripts[1]
    assert "rename-window -t @9" not in scripts[1]
    assert tm["work_name"] == CTRL_NAME


def test_configure_adopts_an_existing_dedicated_control_window(monkeypatch):
    """降级路径留下的独立控制窗（@agent_window=control）在重连时要找回来。"""
    async def fake(p, s, shell, script, timeout):
        return {"status": "done", "rc": 0,
                "body": ["KCPREFIX", "prefix C-b", "KCCONTROL|@7|%9|0|0|80|40",
                         "KCWINDOWS", f"@0|1|dsh-tmux-unit|work|{OWNER}",
                         f"@7|2|kcctl-abcdef|control|{OWNER}"]}

    monkeypatch.setattr(server, "_tmux_plain_run", fake)
    tm = run(server._tmux_configure(None, {"id": TAB}, {"kind": "posix"}, "agent",
                                    OWNER, True, TAG, False))
    assert tm["control_name"] == "kcctl-abcdef"
    assert tm["control_window"] == "@7" and tm["control_pane"] == "%9"
    assert tm["control_rect"] == [0, 0, 80, 40]


def test_a_batch_new_window_creates_the_first_dashboard_and_splits_the_task_beside_it():
    """本身份还没有 dashboard：第一个新窗口第 0 格建成 dashboard，任务从右边 split。"""
    class Req:
        def __init__(self, send):
            self.send = send

    panes = [pane("@0", f"%{i}", state="busy",
                  left=(i % 2) * 41, top=(i // 2) * 21) for i in range(4)]
    reqs = [Req("echo one"), Req("echo two")]
    plans = server._tmux_batch_plans([WORK], panes, reqs, 100, "dsh-unit", OWNER)
    assert plans[0]["plan"] == {"action": "new-window"}
    assert plans[0]["new_name"] == "dsh-unit-2"
    assert plans[0]["new_window"] == "@batch0"
    assert plans[0]["pane"] == "%batch0"
    assert plans[0]["new_dash"] == "%batchd0"
    # 新窗口在快照里是 dashboard + 一个 busy 任务：第二个请求拆右侧任务 pane。
    assert plans[1]["plan"] == {"action": "split", "window": "@batch0",
                                "target": "%batch0", "dir": "-v"}
    script = server._tmux_batch_script(plans, "agent", 100, OWNER)
    assert "@agent_state control" not in script
    assert 'split-window -d -h -t "$c0"' not in script
    assert "new-window -d" in script
    assert "new-window -d -t agent: -n" in script
    assert 'split-window -h -d -t "$d0"' in script
    assert "@agent_state dashboard" in script
    assert 'tmux set-option -p -t "$p0" @agent_state busy' in script
    assert f'@agent_owner {OWNER}' in script
    # 焦点跟随：判定当前 pane 归属后，只在 agent 自己的 pane 上才 select 新格。
    assert 'show-options -p -t "$kc_cur" @agent_state' in script
    assert 'show-options -p -t "$kc_cur" @agent_owner' in script
    assert 'select-window -t "$w0"' in script
    assert 'select-pane -t "$p0"' in script
    assert "dsh-unit-2" in script
    # tmux 创建失败时 target 为空；空 target 会落到当前窗口/pane 上，必须先判空。
    assert 'if [ -n "$w0" ] && [ -n "$p0" ]' in script
    assert 'if [ -n "$p1" ]' in script


def test_a_batch_new_window_has_no_dashboard_when_one_already_exists():
    """新契约 D1: 已有唯一 dashboard 时，新工作窗口全部是任务格——第一格直接当
    任务 pane 用，脚本里不为它起渲染循环。"""
    class Req:
        def __init__(self, send):
            self.send = send

    panes = [pane("@0", "%d", state=server.TMUX_DASHBOARD_STATE, cmd="sh"),
             pane("@0", "%1", left=41, top=0),
             pane("@0", "%2", left=41, top=21),
             pane("@0", "%3", left=0, top=21)]
    reqs = [Req("echo one"), Req("echo two")]
    plans = server._tmux_batch_plans([WORK], panes, reqs, 100, "dsh-unit", OWNER)
    assert plans[0]["plan"] == {"action": "new-window"}
    assert plans[0]["new_window"] == "@batch0"
    assert plans[0]["new_dash"] == ""
    assert plans[0]["pane"] == "%batch0"
    # 新窗口的快照里只有第一格任务 pane：第二个请求往右拆它，而不是拆 dashboard。
    assert plans[1]["plan"] == {"action": "split", "window": "@batch0",
                                "target": "%batch0", "dir": "-h"}
    script = server._tmux_batch_script(plans, "agent", 100, OWNER)
    assert 'split-window -h -d -t "$d0"' not in script
    assert "@agent_state dashboard" not in script
    assert 'tmux set-option -p -t "$p0" @agent_state busy' in script
    assert 'tmux set-option -p -t "$p1" @agent_state busy' in script


def test_a_batch_new_window_with_no_work_window_still_creates_the_dashboard():
    """新会话 / 首个工作窗口照旧建 dashboard：第一个窗口没有可复用的 pane 时也建。"""
    class Req:
        def __init__(self, send):
            self.send = send

    plans = server._tmux_batch_plans([], [], [Req("echo one")], 100,
                                     "dsh-unit", OWNER)
    assert plans[0]["plan"] == {"action": "new-window"}
    assert plans[0]["new_name"] == "dsh-unit"
    assert plans[0]["new_dash"] == "%batchd0"
    script = server._tmux_batch_script(plans, "agent", 100, OWNER)
    assert 'split-window -h -d -t "$d0"' in script
    assert "@agent_state dashboard" in script


def test_batch_placeholders_map_to_the_new_shell_variables():
    """# 新契约 D1: 批量脚本里任务 pane 用 $pN，窗口用 $wN。"""
    assert server._tmux_batch_expr("%batch1") == '"$p1"'
    assert server._tmux_batch_expr("@batch2") == '"$w2"'


def test_the_batch_poll_script_asks_once_per_pane_and_marks_only_the_end_marker():
    waiters = [server._TmuxPaneWaiter("%3", "KCS-kcrc-aaaa", "kcrc-aaaa", None),
               server._TmuxPaneWaiter("%4", "KCS-kcrc-bbbb", "kcrc-bbbb", None)]
    script = server._tmux_poll_script(waiters)
    assert script.count("tmux capture-pane") == 2
    assert "%3" in script and "%4" in script
    assert "KCS-kcrc-aaaa" in script and "KCS-kcrc-bbbb" in script
    assert "KCP|" in script
    assert server._tmux_parse_poll(
        ["noise", "KCP|%3|done", "KCP|%4|running"]) == {"%3"}


def test_the_hint_poll_reads_every_pane_with_one_list_panes():
    script = server._tmux_poll_hint_script({"session": "agent"})
    assert script.count("list-panes") == 1 and "capture-pane" not in script
    assert server._tmux_parse_hint(["%3|1", "%4|", "%5|1"],
                                   {"%3", "%4"}) == {"%3"}


def test_the_task_wrapper_sets_the_done_hint_after_the_rc_marker():
    start, wrapped = server._tmux_wrap("echo hi", "kcrc-abcdef12")
    assert start in wrapped
    assert wrapped.index("kcrc-abcdef12=") < wrapped.index("@agent_done 1")


def test_the_batch_finish_parser_distributes_bodies_and_marks_fallbacks():
    parsed = server._tmux_parse_finish([
        "KCBF-abcd1234|%3|0", "hello", "KCEF-abcd1234|%3",
        "KCBF-abcd1234|%4|!", "KCEF-abcd1234|%4",
    ], "abcd1234")
    assert parsed["%3"] == (["hello"], 0)
    assert parsed["%4"] is None


def test_poll_backoff_is_fast_first_and_capped(monkeypatch):
    monkeypatch.setattr(server, "TMUX_POLL", 0.5)
    monkeypatch.setattr(server, "TMUX_POLL_FAST", 0.05)
    assert server._tmux_next_poll(server.TMUX_POLL_FAST) == 0.1
    assert server._tmux_next_poll(0.1) == 0.2
    assert server._tmux_next_poll(0.2) == 0.4
    assert server._tmux_next_poll(0.4) == 0.5
    assert server._tmux_next_poll(0.5) == 0.5


def test_a_short_pane_command_is_decided_without_a_fixed_poll_wait(monkeypatch, lockdir):
    page = ControlPage()
    sleeps = record_sleeps(monkeypatch)
    mark = "kcrc-abcdef12"
    start = f"KCS-{mark}"

    async def done(p, s, tm, pane, start_mark, mark_arg, deadline):
        return ["hello"], 0

    async def idle(p, s, tm, pane, rc=None):
        return None

    monkeypatch.setattr(server, "_tmux_wait_pane_done", done)
    monkeypatch.setattr(server, "_tmux_mark_idle", idle)
    out = run(server._tmux_pane_exec(
        page, {"id": TAB, "name": "itest"}, tmux_state(), "%3", "echo hello", 5,
        mark=mark, start=start, sent=True))
    assert out["status"] == "done" and out["rc"] == 0
    assert out["body"] == ["hello"]
    assert sleeps == []                    # 判定完成不需要任何固定等待


# ---- 共享轮询器的生命周期：remove 不许 await、add 不许复活退场中的任务 ------

def test_remove_returns_even_when_the_poller_swallows_cancellation(monkeypatch):
    monkeypatch.setattr(server, "_TMUX_POLLERS", {})
    release = None

    async def swallow_cancels(self, stop):
        while not release.is_set():
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                continue

    monkeypatch.setattr(server._TmuxPanePoller, "_run", swallow_cancels)

    async def body():
        nonlocal release
        release = asyncio.Event()
        tab = "poller-tab"
        poller = server._TmuxPanePoller(tab, {}, {}, None)
        server._TMUX_POLLERS[tab] = poller
        waiter = server._TmuxPaneWaiter("%3", "KCS-m", "m", None)
        poller.add(waiter)
        # 旧实现会 await 这条吞掉取消、永不结束的任务，这里会超时。
        await asyncio.wait_for(poller.remove(waiter), timeout=0.5)
        assert tab not in server._TMUX_POLLERS
        assert poller.task.cancelling() >= 1
        release.set()
        poller.task.cancel()
        for _ in range(3):
            await asyncio.sleep(0)
        assert poller.task.done()

    run(body())


def test_a_poller_that_lost_its_cancellation_still_exits(monkeypatch, lockdir):
    monkeypatch.setattr(server, "_TMUX_POLLERS", {})

    async def body():
        poller = server._TmuxPanePoller("poller-tab", {"id": "poller-tab"}, {}, None)
        await asyncio.sleep(0)             # 停到 wake.wait()
        # 模拟 remove 已置 stop、cancel 被 3.11 的 wait_for 吞掉：只送达 stop。
        poller._stop.set()
        poller.wake.set()
        await asyncio.wait_for(poller.task, timeout=0.5)
        assert poller.task.done()

    run(body())


def test_remove_leaves_no_pending_poller_task(monkeypatch, lockdir):
    monkeypatch.setattr(server, "_TMUX_POLLERS", {})

    async def body():
        tab = "poller-tab"
        poller = server._TmuxPanePoller(tab, {"id": tab}, {}, None)
        server._TMUX_POLLERS[tab] = poller
        waiter = server._TmuxPaneWaiter("%3", "KCS-m", "m", None)
        poller.add(waiter)
        await asyncio.sleep(0)
        await poller.remove(waiter)
        await asyncio.wait_for(poller.task, timeout=0.5)
        assert poller.task.done()
        assert tab not in server._TMUX_POLLERS

    run(body())


def test_add_replaces_a_cancelling_poller_task(monkeypatch):
    monkeypatch.setattr(server, "_TMUX_POLLERS", {})

    async def wait_forever(self, stop):
        await asyncio.Event().wait()

    monkeypatch.setattr(server._TmuxPanePoller, "_run", wait_forever)

    async def body():
        tab = "poller-tab"
        poller = server._TmuxPanePoller(tab, {}, {}, None)
        old = poller.task
        old.cancel()
        assert old.cancelling() == 1 and not old.done()
        server._TMUX_POLLERS[tab] = poller
        poller.add(server._TmuxPaneWaiter("%3", "KCS-m", "m", None))
        assert poller.task is not old
        assert not poller.task.done() and poller.task.cancelling() == 0
        assert server._TMUX_POLLERS[tab] is poller
        poller.task.cancel()
        for _ in range(3):
            await asyncio.sleep(0)
        assert old.done() and poller.task.done()

    run(body())


def test_add_does_not_overwrite_another_pollers_registration(monkeypatch):
    monkeypatch.setattr(server, "_TMUX_POLLERS", {})

    async def wait_forever(self, stop):
        await asyncio.Event().wait()

    monkeypatch.setattr(server._TmuxPanePoller, "_run", wait_forever)

    async def body():
        tab = "poller-tab"
        stale = server._TmuxPanePoller(tab, {}, {}, None)
        stale.task.cancel()
        current = server._TmuxPanePoller(tab, {}, {}, None)
        server._TMUX_POLLERS[tab] = current
        stale.add(server._TmuxPaneWaiter("%3", "KCS-m", "m", None))
        assert stale.task is not current.task and not stale.task.done()
        assert server._TMUX_POLLERS[tab] is current
        stale.task.cancel()
        current.task.cancel()
        for _ in range(3):
            await asyncio.sleep(0)
        assert stale.task.done() and current.task.done()

    run(body())


# ---- 带外通道：协议隔离、零读屏、降级、不重放 --------------------------------

def test_the_protocol_decides_which_out_of_band_channel_is_used():
    """# 安全约束: local 只能驱动本机，ssh 只能走 Termius 的 SSH 连接。"""
    assert server._tmux_oob_kind({"protocol": "local"}) == "local"
    assert server._tmux_oob_kind({"protocol": "SSH"}) == "ssh"
    for proto in (None, "", "mosh", "telnet", "stream"):
        assert server._tmux_oob_kind({"protocol": proto}) is None


def test_windows_local_oob_goes_through_wsl():
    assert server._tmux_oob_argv({"wsl": True}, "tmux -V") == [
        "wsl.exe", "-e", "sh", "-c", "tmux -V"]


@pytest.mark.skipif(server.shutil.which("tmux") is None, reason="tmux not installed")
def test_posix_local_oob_runs_the_script_with_sh():
    argv = server._tmux_oob_argv({}, "tmux -V")
    assert argv is not None and argv[-2:] == ["-c", "tmux -V"]
    assert argv[0].endswith("sh")


def test_local_oob_without_tmux_is_unavailable(monkeypatch):
    monkeypatch.setattr(server.shutil, "which", lambda name: None)
    # Windows 上还有 wsl.exe 的兜底；这里明确模拟"哪里都没有 tmux"。
    monkeypatch.setattr(server, "_wsl_tmux_available", lambda: False)
    assert server._tmux_oob_argv({}, "tmux -V") is None


def test_a_local_tab_never_calls_the_ssh_exec_channel(monkeypatch):
    async def local(tm, script, timeout):
        return {"rc": 0, "out": "local-only\n"}

    async def remote(*a, **kw):
        raise AssertionError("a local tab reached the SSH exec channel")

    monkeypatch.setattr(server, "_tmux_oob_local", local)
    monkeypatch.setattr(server, "_tmux_oob_remote", remote)
    res = run(server._tmux_oob_run_raw(None, {"id": TAB, "protocol": "local"},
                                      tmux_state(), "tmux list-windows", 2))
    assert res == {"rc": 0, "lines": ["local-only"]}


def test_an_ssh_tab_never_runs_tmux_on_this_machine(monkeypatch):
    async def local(*a, **kw):
        raise AssertionError("an SSH tab ran tmux on this machine")

    async def remote(p, s, tm, script, timeout):
        return {"rc": 0, "out": "remote\n"}

    monkeypatch.setattr(server, "_tmux_oob_local", local)
    monkeypatch.setattr(server, "_tmux_oob_remote", remote)
    res = run(server._tmux_oob_run_raw(None, {"id": TAB, "protocol": "ssh"},
                                      tmux_state(), "tmux list-windows", 2))
    assert res == {"rc": 0, "lines": ["remote"]}


def test_an_out_of_band_control_command_reads_and_types_nothing(monkeypatch,
                                                               lockdir):
    page = ControlPage()
    tm = tmux_state()

    async def ready(p, s, tm_arg):
        return "local", ""

    async def oob(p, s, tm_arg, script, timeout):
        return {"status": "done", "rc": 0, "body": ["from tmux"], "oob": True}

    monkeypatch.setattr(server, "_tmux_oob_ready", ready)
    monkeypatch.setattr(server, "_tmux_oob_run", oob)
    out = run(server._tmux_control_locked(
        page, {"id": TAB, "name": "itest", "protocol": "local"}, tm,
        "tmux list-windows", readonly=True))
    assert out["body"] == ["from tmux"] and out["rc"] == 0
    assert page.reads == 0 and page.typed == []


def test_a_dead_reader_channel_falls_back_with_a_degraded_flag(monkeypatch,
                                                               lockdir):
    page = ControlPage()
    tm = tmux_state()

    async def ready(p, s, tm_arg):
        return "local", ""

    async def oob(*a, **kw):
        raise server.TmuxOobUnavailable("no channel")

    monkeypatch.setattr(server, "_tmux_oob_ready", ready)
    monkeypatch.setattr(server, "_tmux_oob_run", oob)
    out = run(server._tmux_control_locked(
        page, {"id": TAB, "name": "itest", "protocol": "local"}, tm,
        "tmux list-windows", readonly=True))
    assert out["status"] == "done" and out["degraded"] is True
    assert "no channel" in out["degraded_reason"]
    assert any("KCS-" in str(x) for x in page.typed)


def test_a_write_is_not_replayed_when_the_channel_breaks_after_sending(
        monkeypatch, lockdir):
    page = ControlPage()
    tm = tmux_state()

    async def ready(p, s, tm_arg):
        return "local", ""

    async def oob(*a, **kw):
        raise server.TmuxOobUnknown("lost after send")

    monkeypatch.setattr(server, "_tmux_oob_ready", ready)
    monkeypatch.setattr(server, "_tmux_oob_run", oob)
    with pytest.raises(RuntimeError, match="没有改走屏幕通道"):
        run(server._tmux_control_locked(
            page, {"id": TAB, "name": "itest", "protocol": "local"}, tm,
            "tmux set-option -p -t %3 @agent_state idle"))
    assert page.typed == []


def test_the_remote_wrapper_recovers_the_real_exit_code():
    rc, body = server._tmux_oob_rc_split("out\nKCOOBRC=7\n", 0)
    assert rc == 7 and body == ["out"]
    rc, body = server._tmux_oob_rc_split("no marker", 3)
    assert rc == 3 and body == ["no marker"]


def test_a_transient_channel_failure_is_retried_after_the_backoff(monkeypatch,
                                                                  lockdir):
    tm = tmux_state()
    s = {"id": TAB, "protocol": "local"}
    calls = []

    async def probe(p, s_arg, tm_arg):
        calls.append(1)
        raise server.TmuxOobUnavailable("not yet")

    monkeypatch.setattr(server, "_tmux_oob_probe", probe)
    kind, why = run(server._tmux_oob_ready(None, s, tm))
    assert kind is None and "not yet" in why
    assert len(calls) == 1 and tm["oob"]["ok"] is False
    kind, _ = run(server._tmux_oob_ready(None, s, tm))
    assert kind is None and len(calls) == 1          # cached failure, no re-probe
    tm["oob"]["retry_at"] = 0
    run(server._tmux_oob_ready(None, s, tm))
    assert len(calls) == 2


def test_read_terminal_reads_the_active_pane_with_capture_pane(monkeypatch):
    scripts = []

    async def fake(p, s, tm, script, timeout=server.TMUX_SHELL_TIMEOUT,
                   readonly=False, retire=True):
        scripts.append(script)
        return {"status": "done", "rc": 0,
                "body": ["KCHEAD|%3|dsh-tmux-unit", "line one", "line two"]}

    monkeypatch.setattr(server, "_tmux_control", fake)
    out = run(server._read_terminal_tmux(
        None, {"id": TAB, "name": "itest"}, tmux_state(), 10, False, False))
    assert "capture-pane" in scripts[0] and "KCHEAD" in scripts[0]
    assert "line one" in out and "line two" in out
    assert "tmux window: dsh-tmux-unit" in out and "pane: %3" in out


def test_send_text_in_tmux_uses_send_keys_without_enter(monkeypatch):
    scripts = []

    async def shell(p, s, tm, pane=None):
        return True, "bash|0", {}

    async def fake(p, s, tm, script, timeout=server.TMUX_SHELL_TIMEOUT,
                   readonly=False, retire=True):
        scripts.append(script)
        return {"status": "done", "rc": 0, "body": ["me@box $ hello"]}

    monkeypatch.setattr(server, "_control_pane_shell", shell)
    monkeypatch.setattr(server, "_tmux_control", fake)
    out = run(server._send_text_tmux_oob(
        None, {"id": TAB, "name": "itest"}, tmux_state(), "hello"))
    assert any("send-keys" in s and "-l -- hello" in s for s in scripts)
    assert all("Enter" not in s for s in scripts)
    assert "hello" in out


def test_send_key_in_tmux_targets_the_control_pane_without_switching(monkeypatch):
    sent = []

    async def shell(p, s, tm, pane=None):
        return True, "bash|0", {}

    async def send_key(p, s, tm, pane, key):
        sent.append((pane, key))

    async def capture(p, s, tm, pane, extra=0):
        return ["me@box $"]

    monkeypatch.setattr(server, "_control_pane_shell", shell)
    monkeypatch.setattr(server, "_tmux_send_key", send_key)
    monkeypatch.setattr(server, "_tmux_capture", capture)
    run(server._send_key_tmux_oob(
        None, {"id": TAB, "name": "itest"}, tmux_state(), "enter", None))
    assert sent == [(CTRL_PANE, "enter")]


def test_send_text_without_a_control_pane_targets_the_active_agent_pane(monkeypatch):
    """正常路径没有控制 pane：send_text 落到 client 正在看的任务 pane。"""
    tm = tmux_state()
    tm["control_pane"] = None
    seen = []

    async def control(p, s, tm, script, timeout=server.TMUX_SHELL_TIMEOUT,
                      readonly=False):
        seen.append(script)
        if "display-message" in script:
            return {"status": "done", "rc": 0, "body": ["%3"]}
        return {"status": "done", "rc": 0, "body": ["me@box $ hello"]}

    async def live(p, s, tm):
        return [WORK], [pane("@0", "%3", state="idle")]

    async def shell(p, s, tm, target=None):
        assert target == "%3"
        return True, "bash|0", {}

    monkeypatch.setattr(server, "_tmux_control", control)
    monkeypatch.setattr(server, "_tmux_live", live)
    monkeypatch.setattr(server, "_control_pane_shell", shell)
    out = run(server._send_text_tmux_oob(
        None, {"id": TAB, "name": "itest"}, tm, "hello"))
    assert any("send-keys -t %3 -l -- hello" in s for s in seen)
    assert "hello" in out


def test_send_text_refuses_a_pane_a_human_opened(monkeypatch):
    """焦点在用户自己的 pane（没有 @agent_state）上时不投递文本。"""
    tm = tmux_state()
    tm["control_pane"] = None

    async def control(p, s, tm, script, timeout=server.TMUX_SHELL_TIMEOUT,
                      readonly=False):
        return {"status": "done", "rc": 0, "body": ["%3"]}

    async def live(p, s, tm):
        return [WORK], [pane("@0", "%3", state="")]

    monkeypatch.setattr(server, "_tmux_control", control)
    monkeypatch.setattr(server, "_tmux_live", live)
    with pytest.raises(RuntimeError, match="用户自己的 pane"):
        run(server._send_text_tmux_oob(
            None, {"id": TAB, "name": "itest"}, tm, "hello"))


class LazyControlPage:
    """只支持 tmux command mode 的假屏：prefix + ':' 后面的裸 tmux 命令生效。"""

    def __init__(self):
        self.windows = {CTRL_NAME: "%0"}
        self.active = CTRL_NAME
        self.pane = CTRL_PANE
        self.typed = []
        self._prefix = False
        self._command = False
        self._buf = ""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def _screen(self):
        lines = [f"{server.TMUX_STATUS_SENTINEL}>>KC:{self.active}<<"
                 f">>KCP:{self.pane}<<"]
        return {"lines": lines, "prompt_line": "me@box $",
                "before_cursor": "me@box $ ", "cursor_row": 0, "cursor_x": 0,
                "cols": 80}

    async def call(self, fn, *args):
        if fn == "read":
            return self._screen()
        if fn != "input":
            raise RuntimeError(f"unexpected bridge call {fn}")
        data = args[1]
        self.typed.append(data)
        if data == "\x02":
            self._prefix = True
        elif self._prefix:
            self._prefix = False
            if data == ":":
                self._command = True
        elif self._command:
            if data == "\r":
                self._command = False
                self._run(self._buf)
                self._buf = ""
            else:
                self._buf += data
        return True

    def _run(self, buf):
        for text in buf.split(";"):
            toks = shlex.split(text)
            if not toks:
                continue
            if toks[0] == "new-window":
                name = toks[toks.index("-n") + 1]
                pane = f"%{len(self.windows) + 10}"
                self.windows[name] = pane
                self.active, self.pane = name, pane
            elif toks[0] == "select-window":
                name = toks[toks.index("-t") + 1]
                if name in self.windows:
                    self.active, self.pane = name, self.windows[name]
            elif toks[0] == "select-pane":
                target = toks[toks.index("-t") + 1]
                for name, pane in self.windows.items():
                    if pane == target:
                        self.active, self.pane = name, pane


def test_a_control_pane_is_created_lazily_without_touching_a_shell(monkeypatch,
                                                                  lockdir):
    """没有控制 pane 时，用 tmux command mode 另建一个独立窗口的控制 pane。"""
    page = LazyControlPage()
    s = {"id": TAB, "name": "itest"}
    tm = {"session": "agent", "owner": OWNER, "prefix": "C-b",
          "work_name": CTRL_NAME}
    data = run(server._tmux_enter_control(page, s, tm))
    assert tm["control_pane"].startswith("%")
    assert tm["control_name"].startswith("kcctl-")
    assert page.active == tm["control_name"]
    assert server._tmux_on_control(data, tm)
    sent = "".join(str(x) for x in page.typed)
    assert f"new-window -d -n {tm['control_name']}" in sent
    assert "tmux " not in sent          # 全是 command mode 裸命令，没有 shell 命令
    state = server._read_tmux(TAB)
    assert state["control_pane"] == tm["control_pane"]


def test_apply_control_finds_a_pane_in_the_dedicated_control_window():
    tm = {"control_pane": None, "owner": OWNER}
    control_win = win("@7", 2, "kcctl-abcdef", server.TMUX_CONTROL_KIND)
    panes = [pane("@0", "%1", state="idle"),
             pane("@7", "%9", state=server.TMUX_CONTROL_STATE, left=0, top=0)]
    assert server._tmux_apply_control(tm, [WORK, control_win], panes,
                                      OWNER) is True
    assert tm["control_window"] == "@7"
    assert tm["control_name"] == "kcctl-abcdef"
    assert tm["control_pane"] == "%9"


def test_apply_control_ignores_another_owners_control_window():
    """共享会话里别的客户端的 control pane 不能被当成自己的控制 pane。"""
    tm = {"control_pane": None, "owner": OWNER}
    other_win = win("@9", 6, "kcctl-other", server.TMUX_CONTROL_KIND, owner=OTHER)
    panes = [pane("@9", "%9", state=server.TMUX_CONTROL_STATE, owner=OTHER)]
    assert server._tmux_apply_control(tm, [WORK, other_win], panes,
                                      OWNER) is False
    assert not tm.get("control_pane")


def test_apply_control_clears_a_dead_record_and_reports_the_change():
    tm = tmux_state()
    assert server._tmux_apply_control(
        tm, [WORK], [pane("@0", "%1", state="idle")], OWNER) is True
    assert "control_pane" not in tm and "control_rect" not in tm
    # 已经清空过就不再报告变化，避免每次 live 都写状态文件
    assert server._tmux_apply_control(
        tm, [WORK], [pane("@0", "%1", state="idle")], OWNER) is False


def test_live_demotes_a_legacy_control_pane_that_lives_in_a_work_window(
        monkeypatch, lockdir):
    """服务重启后 tab 仍 attach 时不会走 configure：live 查询必须自己完成迁移。"""
    scripts = []

    async def fake(p, s, tm, script, timeout=server.TMUX_SHELL_TIMEOUT,
                   readonly=False, retire=True):
        scripts.append(script)
        if "list-windows" in script:
            rows = [f"@0|1|{CTRL_NAME}|work|", "KCLIST",
                    "@0|%0|0|bash|0|control|1||0|0|80|40||"]
            return {"status": "done", "rc": 0, "body": rows}
        return {"status": "done", "rc": 0, "body": []}

    monkeypatch.setattr(server, "_tmux_control_locked", fake)
    tm = tmux_state()
    _windows, panes = run(server._tmux_live_locked(
        None, {"id": TAB}, tm))
    # 旧 control 先迁移成 idle，随后这个窗口唯一的空闲 pane 被提升为 dashboard。
    assert panes[0]["state"] == server.TMUX_DASHBOARD_STATE
    assert panes[0]["owner"] == OWNER
    migration = [x for x in scripts if "@agent_state idle" in x]
    assert migration and "@agent_since" in migration[0]
    assert f"@agent_owner {OWNER}" in migration[0]
    assert any("@agent_state dashboard" in x and "@agent_dash" in x
               for x in scripts)
    assert "control_pane" not in tm


def test_live_renames_a_legacy_work_window(monkeypatch, lockdir):
    """已 attach 的旧 tab 不再走 configure：live 查询也要把 work 改成新名字。"""
    scripts = []

    async def fake(p, s, tm, script, timeout=server.TMUX_SHELL_TIMEOUT,
                   readonly=False, retire=True):
        scripts.append(script)
        if "list-windows" in script:
            rows = [f"@0|3|work|work|{OWNER}", "KCLIST",
                    f"@0|%0|0|bash|0|idle|1||0|0|80|40||{OWNER}"]
            return {"status": "done", "rc": 0, "body": rows}
        return {"status": "done", "rc": 0, "body": []}

    monkeypatch.setattr(server, "_tmux_control_locked", fake)
    tm = tmux_state()
    windows, _panes = run(server._tmux_live_locked(None, {"id": TAB}, tm))
    assert windows[0]["name"] == CTRL_NAME
    assert tm["work_name"] == CTRL_NAME and tm["work_base"] == CTRL_NAME
    rename = next(x for x in scripts if "tmux rename-window" in x)
    assert f"tmux rename-window -t @0 {CTRL_NAME}" in rename


@pytest.fixture
def real_tmux(tmp_path, monkeypatch):
    """隔离的 tmux server：TMUX_TMPDIR 指到临时目录，TMUX 从环境里摘掉。"""
    if shutil.which("tmux") is None:
        pytest.skip("tmux not installed")
    monkeypatch.setenv("TMUX_TMPDIR", str(tmp_path))
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)

    def tmx(*args):
        return subprocess.run(["tmux", *args], capture_output=True, text=True)

    tmx("new-session", "-d", "-s", "retire", "-n", "work", "--", "sh")
    try:
        yield tmx
    finally:
        subprocess.run(["tmux", "kill-server"], capture_output=True, text=True)


def _fake_oob_runs_locally(monkeypatch):
    """把带外 exec 换成本机 sh：脚本里的 tmux 落到 real_tmux 的隔离 server。"""
    async def fake(p, s, tm, script, timeout):
        r = subprocess.run(["sh", "-c", script], capture_output=True, text=True)
        return {"status": "done", "rc": r.returncode,
                "body": (r.stdout + r.stderr).splitlines()}

    monkeypatch.setattr(server, "_tmux_oob_run", fake)


def test_configure_renames_a_legacy_work_window_on_a_real_tmux(real_tmux,
                                                               monkeypatch):
    """真实 tmux：认领名为 work 的旧窗口后就地改名，pane 和会话标记都不受影响。"""
    async def fake_plain(p, s, shell, script, timeout):
        r = subprocess.run(["sh", "-c", script], capture_output=True, text=True)
        return {"status": "done", "rc": r.returncode,
                "body": (r.stdout + r.stderr).splitlines()}

    monkeypatch.setattr(server, "_tmux_plain_run", fake_plain)
    wid = real_tmux("list-windows", "-t", "retire",
                    "-F", "#{window_id}").stdout.split()[0]
    pid = real_tmux("list-panes", "-t", wid,
                    "-F", "#{pane_id}").stdout.split()[0]
    real_tmux("set-option", "-w", "-t", wid, "@agent_window", "work")
    real_tmux("set-option", "-w", "-t", wid, "@agent_owner", OWNER)
    real_tmux("set-option", "-p", "-t", pid, "@agent_state", "idle")
    real_tmux("set-option", "-p", "-t", pid, "@agent_owner", OWNER)
    tm = run(server._tmux_configure(
        None, {"id": TAB}, {"kind": "posix"}, "retire", OWNER, True, TAG, False))
    assert tm["work_name"] == CTRL_NAME and tm["work_base"] == CTRL_NAME
    names = real_tmux("list-windows", "-t", "retire",
                      "-F", "#{window_name}").stdout.split()
    assert CTRL_NAME in names and "work" not in names
    assert pid in real_tmux("list-panes", "-t", wid,
                            "-F", "#{pane_id}").stdout.split()


def test_a_successful_oob_command_retires_the_control_window_after_the_grace(
        monkeypatch, lockdir):
    """回收挂在 _tmux_control_locked 成功走带外之后；过了宽限期就发 kill-window。"""
    tm = tmux_state()
    tm["oob_ok_since"] = time.time() - server.TMUX_CONTROL_RETIRE_GRACE - 1
    s = {"id": TAB, "name": "itest"}
    scripts = []

    async def ready(p, s, tm):
        return "local", ""

    async def fake_oob(p, s, tm, script, timeout):
        scripts.append(script)
        if "kill-window" in script:
            return {"status": "done", "rc": 0, "body": ["KCKILLED"]}
        return {"status": "done", "rc": 0, "body": ["ok"]}

    monkeypatch.setattr(server, "_tmux_oob_ready", ready)
    monkeypatch.setattr(server, "_tmux_oob_run", fake_oob)
    out = run(server._tmux_control_locked(None, s, tm, "tmux list-windows"))
    assert out["body"] == ["ok"]                    # 原命令结果不受回收影响
    retire = next(x for x in scripts if "kill-window" in x)
    assert "kill-pane" in retire and "-u @agent_window" in retire
    assert "control_pane" not in tm and "oob_ok_since" not in tm


def test_a_degradation_restarts_the_retire_grace(monkeypatch, lockdir):
    """宽限期内再降级一次：计时清零，从最近一次恢复重新算；控制窗保留。"""
    tm = tmux_state()
    tm["oob_ok_since"] = time.time() - 30
    s = {"id": TAB, "protocol": "local"}
    calls = []

    async def fake_oob(*args, **kwargs):
        calls.append(1)
        return {"status": "done", "rc": 0, "body": ["KCKILLED"]}

    monkeypatch.setattr(server, "_tmux_oob_run", fake_oob)
    server._tmux_oob_mark(s, tm, False, "exec unavailable", "local")
    assert "oob_ok_since" not in tm
    server._tmux_oob_mark(s, tm, True, "", "local")
    assert time.time() - tm["oob_ok_since"] < 5
    run(server._tmux_maybe_retire_control(None, s, tm, "local"))
    assert calls == []                              # 新宽限期还没走完
    assert tm["control_pane"] == CTRL_PANE


def test_resuming_a_tab_calibrates_a_stale_control_pane(monkeypatch, lockdir):
    """复用一个已经在 tmux 里的 tab 时要顺手校准一次：降级过、控制窗又被回收之后，
    状态文件里的 control_pane 还指着那个早已不存在的 pane。不校准，连接应答就会把它
    当成活的报出来，agent 会以为还有个控制窗在看屏幕。"""
    tm = tmux_state()                      # 含 control_pane=%0
    s = {"id": TAB, "name": "itest", "protocol": "local"}
    server._write_tmux(TAB, tm)
    calibrated = []
    monkeypatch.setenv("TERMIUS_TMUX", "auto")

    async def ready(p, s, tm):
        tm["oob"] = {"ok": True, "kind": "local"}
        server._write_tmux(TAB, tm)
        return "local", ""

    async def live(p, s, tm):
        calibrated.append(tm.get("control_pane"))
        server._tmux_clear_control(tm)      # 现场确实没有控制 pane
        server._write_tmux(TAB, tm)
        return [], []

    monkeypatch.setattr(server, "_tmux_oob_ready", ready)
    monkeypatch.setattr(server, "_tmux_live", live)
    out = run(server._tmux_after_connect(None, s, "tag"))
    assert calibrated == [CTRL_PANE]        # 校准发生在报告之前
    assert "control_pane" not in out["state"]
    assert CTRL_PANE not in server._tmux_note(out)


def test_resuming_a_tab_does_not_pay_for_calibration_on_the_screen_path(
        monkeypatch, lockdir):
    """带外通道不可用时不做这次 live 查询：那要多一次屏幕往返，而控制 pane 正要靠它
    显示，多读一次屏只会把画面搅乱。"""
    tm = tmux_state()
    s = {"id": TAB, "name": "itest", "protocol": "local"}
    server._write_tmux(TAB, tm)
    live_calls = []
    monkeypatch.setenv("TERMIUS_TMUX", "auto")

    async def ready(p, s, tm):
        tm["oob"] = {"ok": False, "kind": "local", "error": "exec unavailable"}
        server._write_tmux(TAB, tm)
        return "local", "exec unavailable"

    async def live(p, s, tm):
        live_calls.append(1)
        return [], []

    monkeypatch.setattr(server, "_tmux_oob_ready", ready)
    monkeypatch.setattr(server, "_tmux_live", live)
    out = run(server._tmux_after_connect(None, s, "tag"))
    assert live_calls == []
    assert out["state"]["control_pane"] == CTRL_PANE
    assert CTRL_PANE in server._tmux_note(out)


def test_a_failed_early_dashboard_does_not_fail_the_connection(
        monkeypatch, lockdir):
    """面板提前创建失败只留一句说明；连接本身仍然成功返回。"""
    s = {"id": TAB, "name": "itest", "protocol": "local"}
    bridge = FakeBridge([FakeTerm(TAB)])
    monkeypatch.setenv("TERMIUS_TMUX", "auto")

    async def boom(p, s, tag, temp=False, scope=None, allow_join=True):
        raise RuntimeError("dashboard create failed")

    monkeypatch.setattr(server, "_tmux_enter_mode", boom)
    out = run(server._tmux_after_connect(bridge, s, "tag"))
    assert out["enabled"] is True
    assert "dashboard create failed" in out["error"]


def test_retire_leaves_a_busy_control_pane_alone(monkeypatch, lockdir):
    """控制 pane 前台还在跑程序（或处于 copy-mode）时只推迟回收，不 kill。"""
    tm = tmux_state()
    old = time.time() - server.TMUX_CONTROL_RETIRE_GRACE - 1
    tm["oob_ok_since"] = old

    async def fake_oob(p, s, tm, script, timeout):
        return {"status": "done", "rc": 0, "body": ["KCSKIP"]}

    monkeypatch.setattr(server, "_tmux_oob_run", fake_oob)
    run(server._tmux_maybe_retire_control(
        None, {"id": TAB, "name": "itest"}, tm, "local"))
    assert tm["control_pane"] == CTRL_PANE
    assert tm["oob_ok_since"] > old            # 重新等一个宽限期


def test_retire_never_touches_a_control_pane_in_a_work_window(
        real_tmux, monkeypatch, lockdir):
    """旧状态可能把工作窗第 0 格记成 control；工作窗的标记和 pane 绝不能被动。"""
    wid = real_tmux("list-windows", "-t", "retire",
                    "-F", "#{window_id}").stdout.split()[0]
    pid = real_tmux("list-panes", "-t", wid,
                    "-F", "#{pane_id}").stdout.split()[0]
    real_tmux("set-option", "-w", "-t", wid, "@agent_window", "work")
    real_tmux("set-option", "-w", "-t", wid, "@agent_owner", OWNER)
    real_tmux("set-option", "-p", "-t", pid, "@agent_state", "control")
    real_tmux("set-option", "-p", "-t", pid, "@agent_owner", OWNER)
    _fake_oob_runs_locally(monkeypatch)
    tm = {"session": "retire", "owner": OWNER, "control_window": wid,
          "control_pane": pid,
          "oob_ok_since": time.time() - server.TMUX_CONTROL_RETIRE_GRACE - 1}
    run(server._tmux_maybe_retire_control(
        None, {"id": TAB, "name": "itest"}, tm, "local"))
    assert pid in real_tmux("list-panes", "-t", wid,
                            "-F", "#{pane_id}").stdout.split()
    marker = real_tmux("display-message", "-p", "-t", wid,
                       "#{@agent_window}").stdout.strip()
    assert marker == "work"
    assert tm["control_pane"] == pid


def test_retire_never_kills_another_owners_control_pane(
        real_tmux, monkeypatch, lockdir):
    """共享会话里，记录若指向别的客户端的控制 pane：只清记录，绝不 kill。"""
    created = real_tmux("new-window", "-d", "-t", "retire", "-n", "kcctl-other",
                        "-P", "-F", "#{window_id}|#{pane_id}",
                        "--", "sh").stdout.strip()
    wid, pid = created.split("|")
    real_tmux("set-option", "-w", "-t", wid, "@agent_window", "control")
    real_tmux("set-option", "-w", "-t", wid, "@agent_owner", OTHER)
    real_tmux("set-option", "-p", "-t", pid, "@agent_state", "control")
    real_tmux("set-option", "-p", "-t", pid, "@agent_owner", OTHER)
    _fake_oob_runs_locally(monkeypatch)
    tm = {"session": "retire", "owner": OWNER, "control_window": wid,
          "control_pane": pid, "control_name": "kcctl-other",
          "oob_ok_since": time.time() - server.TMUX_CONTROL_RETIRE_GRACE - 1}
    run(server._tmux_maybe_retire_control(
        None, {"id": TAB, "name": "itest"}, tm, "local"))
    assert pid in real_tmux("list-panes", "-t", wid,
                            "-F", "#{pane_id}").stdout.split()
    marker = real_tmux("display-message", "-p", "-t", wid,
                       "#{@agent_window}|#{@agent_owner}").stdout.strip()
    assert marker == f"control|{OTHER}"
    assert "control_pane" not in tm       # 只是清掉自己的过期记录


def test_retire_kills_the_whole_control_window_when_it_is_alone(
        real_tmux, monkeypatch, lockdir):
    created = real_tmux("new-window", "-d", "-t", "retire", "-n", "kcctl-test",
                        "-P", "-F", "#{window_id}|#{pane_id}",
                        "--", "sh").stdout.strip()
    wid, pid = created.split("|")
    real_tmux("set-option", "-w", "-t", wid, "@agent_window", "control")
    real_tmux("set-option", "-w", "-t", wid, "@agent_owner", OWNER)
    real_tmux("set-option", "-p", "-t", pid, "@agent_state", "control")
    real_tmux("set-option", "-p", "-t", pid, "@agent_owner", OWNER)
    _fake_oob_runs_locally(monkeypatch)
    tm = {"session": "retire", "owner": OWNER, "control_window": wid,
          "control_pane": pid,
          "oob_ok_since": time.time() - server.TMUX_CONTROL_RETIRE_GRACE - 1}
    run(server._tmux_maybe_retire_control(
        None, {"id": TAB, "name": "itest"}, tm, "local"))
    windows = real_tmux("list-windows", "-t", "retire",
                        "-F", "#{window_id}").stdout.split()
    assert wid not in windows
    assert "control_pane" not in tm
    state = server._read_tmux(TAB)
    assert state is not None and "control_pane" not in state


def test_retire_keeps_the_window_when_a_human_pane_lives_there(
        real_tmux, monkeypatch, lockdir):
    created = real_tmux("new-window", "-d", "-t", "retire", "-n", "kcctl-test",
                        "-P", "-F", "#{window_id}|#{pane_id}",
                        "--", "sh").stdout.strip()
    wid, pid = created.split("|")
    real_tmux("set-option", "-w", "-t", wid, "@agent_window", "control")
    real_tmux("set-option", "-w", "-t", wid, "@agent_owner", OWNER)
    real_tmux("set-option", "-p", "-t", pid, "@agent_state", "control")
    real_tmux("set-option", "-p", "-t", pid, "@agent_owner", OWNER)
    user = real_tmux("split-window", "-d", "-t", pid, "-P",
                     "-F", "#{pane_id}", "--", "sh").stdout.strip()
    _fake_oob_runs_locally(monkeypatch)
    tm = {"session": "retire", "owner": OWNER, "control_window": wid,
          "control_pane": pid,
          "oob_ok_since": time.time() - server.TMUX_CONTROL_RETIRE_GRACE - 1}
    run(server._tmux_maybe_retire_control(
        None, {"id": TAB, "name": "itest"}, tm, "local"))
    windows = real_tmux("list-windows", "-t", "retire",
                        "-F", "#{window_id}").stdout.split()
    assert wid in windows                            # 用户 pane 还在，窗口保留
    panes = real_tmux("list-panes", "-t", wid, "-F", "#{pane_id}").stdout.split()
    assert pid not in panes and user in panes
    marker = real_tmux("show-options", "-w", "-t", wid, "@agent_window")
    assert marker.stdout.strip() == ""               # 不再被认成控制窗
    assert "control_pane" not in tm


def test_degraded_output_names_the_fallback_and_reason():
    text = server._fmt_result("itest", {
        "status": "done", "rc": 0, "body": ["hi"],
        "degraded": True, "degraded_reason": "exec unavailable"}, 10)
    assert "已降级" in text and "exec unavailable" in text


def test_configure_raises_the_session_history_limit(monkeypatch, lockdir):
    scripts = []

    async def fake(p, s, shell, script, timeout):
        scripts.append(script)
        return {"status": "done", "rc": 0,
                "body": ["KCPREFIX", "prefix C-b", "KCCONTROL|@0|%0|0|0|80|40",
                         "KCWINDOWS", f"@0|1|dsh-tmux-unit|work|{OWNER}"]}

    monkeypatch.setattr(server, "_tmux_plain_run", fake)
    run(server._tmux_configure(None, {"id": TAB}, {"kind": "posix"}, "agent",
                               OWNER, True, TAG, False))
    assert "history-limit" in scripts[0] and "50000" in scripts[0]


def sh_syntax_ok(script: str) -> tuple[bool, str]:
    """sh -n 只解析不执行：拼接少一个分号这类错，真机上是整条带外通道不可用。"""
    import subprocess
    r = subprocess.run(["sh", "-n"], input=script, text=True, capture_output=True)
    return r.returncode == 0, r.stderr.strip()


def test_history_ensure_only_raises_never_lowers():
    """用户自己设过更大的值时不能被我们降回 50000。"""
    script = server._tmux_history_ensure("agent")
    assert "show-options" in script and "-ge 50000" in script
    assert sh_syntax_ok(script)[0]


def test_history_ensure_covers_both_the_global_default_and_the_session():
    """全局决定用户之后新开的会话，会话决定我们这一个，两处都要看。

    history-limit 是上限、按需增长，调大不预占内存，所以统一拉高是安全的；
    但用户已经设得更大时必须原样保留。"""
    script = server._tmux_history_ensure("agent")
    assert "show-options -g history-limit" in script
    assert "set-option -g history-limit 50000" in script
    assert "show-options -t agent history-limit" in script
    assert "set-option -t agent history-limit 50000" in script
    # 非数字（例如 "default"）不许当成 0 去覆盖
    assert "*[!0-9]*" in script
    assert sh_syntax_ok(script)[0]


def test_history_ensure_script_behaves_on_a_real_shell():
    """把脚本真的跑一遍：空值/更小/更大/非数字四种情况下的决定都要对。"""
    import subprocess
    script = server._tmux_history_ensure("s1")
    for initial, expect_set in [(None, True), ("2000", True), ("50000", False),
                                ("100000", False), ("default", False)]:
        # `set` 是 sh 的内建保留名，函数必须换个名字
        fake = script.replace("tmux show-options", "myshow").replace(
            "tmux set-option", "myset")
        shim = (
            'myshow() { printf "%s\\n" "history-limit ' + (initial or "") + '"; }\n'
            'myset() { echo "SET $*"; }\n'
            + fake + "\n"
        )
        r = subprocess.run(["sh"], input=shim, text=True, capture_output=True)
        assert r.returncode == 0, r.stderr
        got = "SET" in r.stdout
        assert got is expect_set, (initial, r.stdout)


def test_history_ensure_never_treats_a_non_numeric_value_as_zero():
    """`default` 这类值用 [ "$hl" -ge N ] 比较会落 2，必须被 *[!0-9*] 挡在前面，
    否则用户写下的 default 会被我们改掉。"""
    script = server._tmux_history_ensure("agent")
    nested = script.index("*[!0-9]*")
    compare = script.index("-ge 50000")
    assert nested < compare


def test_history_ensure_is_embedded_as_valid_shell_wherever_it_is_used(
        monkeypatch, lockdir):
    """每个拼接点都要能被 sh 解析：少个分号就会让带外通道整体不可用，
    命令悄悄降级到屏幕通道，长输出于是取不回开头。"""
    seen = []

    async def fake_plain(p, s, shell, script, timeout):
        seen.append(script)
        return {"status": "done", "rc": 0,
                "body": ["KCPREFIX", "prefix C-b", "KCCONTROL|@0|%0|0|0|80|40",
                         "KCWINDOWS", f"@0|1|dsh-tmux-unit|work|{OWNER}"]}

    monkeypatch.setattr(server, "_tmux_plain_run", fake_plain)
    run(server._tmux_configure(None, {"id": TAB}, {"kind": "posix"}, "agent",
                               OWNER, True, TAG, False))

    # 带外探测脚本：把执行端换成记录脚本、并假装 has-session 成功。
    async def fake_raw(p, s, tm, script, timeout):
        seen.append(script)
        return {"rc": 0, "lines": ["%0"]}

    monkeypatch.setattr(server, "_tmux_oob_run_raw", fake_raw)
    run(server._tmux_oob_probe(
        None, {"id": TAB, "protocol": "local"}, tmux_state()))
    assert any("has-session" in x for x in seen)

    # 分配脚本：split 与 new-window 两条分支。
    class Req:
        def __init__(self, send):
            self.send = send

    for extra in ({"plan": {"action": "split", "dir": "-v",
                            "target": "%0", "window": "@0"}},
                  {"plan": {"action": "new-window"}, "new_name": "w"}):
        item = {"req": Req("echo hi"), "task": "task-x", **extra}
        seen.append(server._tmux_batch_script([item], "agent", 100, OWNER))

    bad = [(s, e) for s in seen for ok, e in [sh_syntax_ok(s)] if not ok]
    assert not bad, bad[0][1]


# ---- 安装路径：tmux 到底要装进哪一边 ---------------------------------------

def _needs_wsl(monkeypatch, skind, uname=None):
    asked = []

    async def fake_plain_run(p, s, shell, script, timeout):
        asked.append(script)
        return {"status": "done", "rc": 0, "body": [uname]}

    monkeypatch.setattr(server, "_tmux_plain_run", fake_plain_run)
    return run(server._tmux_needs_wsl(None, {"id": TAB}, skind)), asked


@pytest.mark.parametrize("skind", ["powershell", "cmd"])
def test_install_goes_into_wsl_for_native_windows_shells(monkeypatch, skind):
    got, asked = _needs_wsl(monkeypatch, skind)
    assert got is True
    assert asked == []          # 不必再去问 uname


@pytest.mark.parametrize("uname", ["MINGW64_NT-10.0-19045", "MSYS_NT-10.0",
                                   "CYGWIN_NT-10.0"])
def test_install_goes_into_wsl_for_a_windows_shell_that_reports_itself_posix(
        monkeypatch, uname):
    """SSH 连 Windows 时 shell 探测结果是 posix（Git Bash），可 tmux 只能在 WSL 里。"""
    got, asked = _needs_wsl(monkeypatch, "posix", uname)
    assert got is True
    assert "uname -s" in asked[0]


@pytest.mark.parametrize("uname", ["Linux", "Darwin", "none", ""])
def test_install_stays_native_everywhere_else(monkeypatch, uname):
    got, _ = _needs_wsl(monkeypatch, "posix", uname)
    assert got is False


def test_install_treats_a_fish_tab_as_native(monkeypatch):
    """fish 是 Linux/macOS 上的 shell；它走的是 fish 自己那条 NOPASSWD 路径。"""
    got, asked = _needs_wsl(monkeypatch, "fish")
    assert got is False
    assert asked == []

# --- pane 表解析：@agent_done 优先于残留的 @agent_state -------------------------

def test_a_pane_that_already_reported_done_counts_as_idle():
    """收尾那次 set-option 没跑到（进程被重启、tab 掉线）时，@agent_state 会永远停在
    busy。@agent_done 已经置上就说明结束标记回来过，必须按空闲算，否则这个 pane 再也
    不会被复用，只能等 idle TTL 收走。"""
    rows = ["@0|%1|1|bash|0|busy|1797000000|task-dead|0|0|80|40|1"]
    got = server._tmux_parse_panes(rows)
    assert got[0]["state"] == "idle"


def test_a_busy_pane_without_the_done_mark_stays_busy():
    rows = ["@0|%1|1|bash|0|busy|1797000000|task-live|0|0|80|40|"]
    got = server._tmux_parse_panes(rows)
    assert got[0]["state"] == "busy"


def test_the_control_pane_survives_the_extra_field():
    rows = ["@0|%0|0|bash|0|control|1797000000||0|0|80|40|"]
    got = server._tmux_parse_panes(rows)
    assert got[0]["state"] == server.TMUX_CONTROL_STATE
    assert got[0]["window"] == "@0"


def test_the_paused_field_is_its_own_pane_field():
    """18 字段、borrowed 为空、paused=1：paused 不能被并进 borrowed。"""
    row = ("@0|%33|0|sh|0|idle|1700000000||0|0|80|24||dsh/tag|"
           "/tmp/dash|6||1")
    got = server._tmux_parse_panes([row])[0]
    assert got["dash"] == "/tmp/dash"
    assert got["dash_ver"] == "6"
    assert got["borrowed"] == ""
    assert got["paused"] == "1"


def test_the_borrowed_field_is_its_own_pane_field():
    """18 字段、borrowed=1、paused 为空：borrowed 不能被并进 paused。"""
    row = ("@0|%33|0|sh|0|idle|1700000000||0|0|80|24||dsh/tag|"
           "/tmp/dash|6|1|")
    got = server._tmux_parse_panes([row])[0]
    assert got["dash"] == "/tmp/dash"
    assert got["dash_ver"] == "6"
    assert got["borrowed"] == "1"
    assert got["paused"] == ""


def test_the_pane_parser_maxsplit_tracks_the_format_field_count():
    """格式串与解析器字段数必须一起改，防止 paused 再次被并进 borrowed。

    字段数从 TMUX_PANE_FMT 本身推算；split 上限从解析器源码里取。最后做一次
    「按格式串拼值 → split → parse」的完整往返，确认末尾四个字段各归其位。
    """
    fields = server.TMUX_PANE_FMT.split("|")
    assert len(fields) == 18, "TMUX_PANE_FMT 字段数变了，必须同步修改解析器与本断言"
    m = re.search(r'\.split\("\|",\s*(\d+)\)',
                  inspect.getsource(server._tmux_parse_panes))
    assert m is not None, "解析器必须按 | split pane 行"
    assert int(m.group(1)) == len(fields) - 1

    values = ["0"] * len(fields)
    values[fields.index("#{@agent_dash}")] = "/tmp/a/b"
    values[fields.index("#{@agent_dash_ver}")] = "6"
    values[fields.index("#{@agent_ctrl_borrowed}")] = ""
    values[fields.index("#{@agent_dash_paused}")] = "1"
    parsed = server._tmux_parse_panes(["|".join(values)])[0]
    assert parsed["dash"] == "/tmp/a/b"
    assert parsed["dash_ver"] == "6"
    assert parsed["borrowed"] == ""
    assert parsed["paused"] == "1"
    # @agent_done 只用来覆盖 state，不单独成键；其余字段各有一个键。
    assert len(parsed) == len(fields) - 1
