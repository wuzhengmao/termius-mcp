"""Windows 主机上 tmux 只能在 WSL 里：探测要认得出来，脚本要放得进去、跑得起来。

这里钉的是「两个坐标」那件事：SFTP 是 Windows 的 OpenSSH 在看盘，脚本却在 WSL 的
pane 里执行。上传写 C:/...、执行念 /mnt/c/...，任一边写错，run_script 就只剩
「上传成功却找不到文件」，而那种失败在真机上极难看出来。
"""
import pytest

import server
from conftest import run

TAB = "aaaa1111-0000-0000-0000-000000000002"
SSH_SESSION = {"id": TAB, "name": "win-host", "protocol": "ssh",
               "address": "10.8.0.120", "port": 22}


# ---- 路径翻译 ---------------------------------------------------------------

@pytest.mark.parametrize("win,wsl", [
    ("C:/Users/me/AppData/Local/Temp", "/mnt/c/Users/me/AppData/Local/Temp"),
    (r"C:\Users\me\AppData\Local\Temp", "/mnt/c/Users/me/AppData/Local/Temp"),
    ("D:/data", "/mnt/d/data"),
    ("c:/already/lower", "/mnt/c/already/lower"),
])
def test_a_drive_path_gets_the_mnt_name_wsl_uses(win, wsl):
    assert server._win_drive_to_wsl(win) == wsl


@pytest.mark.parametrize("path", ["/mnt/c/Users", "relative/dir", "", "\\\\server\\share"])
def test_a_path_that_is_not_a_drive_is_left_alone(path):
    """UNC 和相对路径在 WSL 里没有 /mnt 名字；调用方据此判断「问不到」而不是瞎猜。"""
    assert server._win_drive_to_wsl(path) == path


# ---- 问 Windows 要临时目录 ---------------------------------------------------

def _fake_oob(monkeypatch, reply):
    seen = []

    async def fake(p, s, tm, script, timeout, host_side=False):
        seen.append({"script": script, "host_side": host_side})
        return {"rc": 0, "lines": reply}

    monkeypatch.setattr(server, "_tmux_oob_run_raw", fake)
    return seen


def test_the_temp_dir_is_asked_on_the_windows_side_not_in_wsl(monkeypatch):
    """问错了地方就只会得到 WSL 的 /tmp，那个路径 SFTP 根本到不了。"""
    seen = _fake_oob(monkeypatch, [r"KCTMP=C:\Users\me\AppData\Local\Temp"])
    tm = {"wsl": True}
    got = run(server._tmux_windows_temp(None, SSH_SESSION, tm, 30))
    assert got == ("C:/Users/me/AppData/Local/Temp",
                   "/mnt/c/Users/me/AppData/Local/Temp")
    assert seen[0]["host_side"] is True


def test_the_answer_is_remembered_on_the_tmux_state(monkeypatch):
    seen = _fake_oob(monkeypatch, [r"KCTMP=C:\Temp"])
    tm = {"wsl": True}
    run(server._tmux_windows_temp(None, SSH_SESSION, tm, 30))
    run(server._tmux_windows_temp(None, SSH_SESSION, tm, 30))
    assert len(seen) == 1, "第二次不该再问一遍"
    assert tm["win_temp"]["wsl"] == "/mnt/c/Temp"


def test_no_answer_means_none_rather_than_a_guess(monkeypatch):
    """猜一个 /tmp 出来只会把失败推到更晚、更难读的地方。"""
    _fake_oob(monkeypatch, ["bash: cygpath: command not found"])
    assert run(server._tmux_windows_temp(None, SSH_SESSION, {"wsl": True}, 30)) is None


def test_a_path_wsl_cannot_reach_is_treated_as_no_answer(monkeypatch):
    _fake_oob(monkeypatch, [r"KCTMP=\\server\share\tmp"])
    assert run(server._tmux_windows_temp(None, SSH_SESSION, {"wsl": True}, 30)) is None


# ---- 脚本上传/执行的两个路径 -------------------------------------------------

def _capture_script(monkeypatch, tm):
    seen = {"upload": None, "command": None}

    async def fake_put(p, s, remote, content, timeout):
        seen["upload"] = remote
        return remote

    async def fake_sftp(p, s, method, args, timeout, what):
        if method == "sftpPut":
            seen["upload"] = args[1]
            return {"size": args[3]}
        return {}

    async def fake_exec(p, s, command, timeout, sudo=False, tag=None):
        seen["command"] = command
        seen["tag"] = tag
        return {"status": "done", "rc": 0, "body": [], "oob": True}

    async def fake_temp(p, s, tmux, timeout):
        return "C:/Users/me/AppData/Local/Temp", "/mnt/c/Users/me/AppData/Local/Temp"

    monkeypatch.setattr(server, "_sftp_call", fake_sftp)
    monkeypatch.setattr(server, "_tmux_exec", fake_exec)
    monkeypatch.setattr(server, "_tmux_windows_temp", fake_temp)
    return seen


def test_the_script_is_uploaded_to_windows_and_run_from_the_mnt_name(monkeypatch):
    tm = {"wsl": True}
    seen = _capture_script(monkeypatch, tm)
    run(server._tmux_run_script(None, SSH_SESSION, tm, "echo hi\n", "", None, 30, False))
    assert seen["upload"].startswith("C:/Users/me/AppData/Local/Temp/.kc-"), seen["upload"]
    assert "/mnt/c/Users/me/AppData/Local/Temp/.kc-" in seen["command"]
    # 两个名字必须指向同一个文件：只改前缀，不许各生成一个随机名
    assert seen["upload"].rsplit("/", 1)[1] in seen["command"]


def test_an_ordinary_linux_host_still_uses_tmp(monkeypatch):
    """没有 WSL 的主机不该被这段逻辑碰到一点点。"""
    tm = {}
    seen = _capture_script(monkeypatch, tm)
    run(server._tmux_run_script(None, SSH_SESSION, tm, "echo hi\n", "", None, 30, False))
    assert seen["upload"].startswith("/tmp/.kc-")
    assert "/tmp/.kc-" in seen["command"]


def test_a_windows_host_that_cannot_name_its_temp_dir_refuses_to_run(monkeypatch):
    """宁可明确失败，也不要把脚本丢到一个 pane 永远看不到的路径里。"""
    async def fake_temp(p, s, tmux, timeout):
        return None

    async def fake_sftp(p, s, method, args, timeout, what):
        raise AssertionError("不该上传")

    monkeypatch.setattr(server, "_tmux_windows_temp", fake_temp)
    monkeypatch.setattr(server, "_sftp_call", fake_sftp)
    with pytest.raises(RuntimeError, match="WSL"):
        run(server._tmux_run_script(None, SSH_SESSION, {"wsl": True}, "echo hi\n",
                                    "", None, 30, False))