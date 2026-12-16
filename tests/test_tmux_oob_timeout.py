"""带外 tmux 的硬超时：主机侧看门狗、本机进程组清理、协议兼容。

A1/A2/A4 真的起进程（sh + sleep），所以断言一律轮询到条件成立并带明确上限，不靠
固定 sleep 猜时间。测试要在 Git Bash 里跑：Windows 版 Python 的 `shutil.which("sh")`
只有那里才有。
"""
import os
import shlex
import shutil
import subprocess
import time

import pytest

import server
from conftest import run

SH = shutil.which("sh")

pytestmark = pytest.mark.skipif(
    SH is None, reason="需要本机 POSIX sh（请从 Git Bash 里跑这套测试）")


def _q(text):
    return shlex.quote(str(text))


def _sh(script, timeout=60):
    return subprocess.run([SH, "-c", script], capture_output=True, text=True,
                          timeout=timeout)


def _hang_body(path):
    """记录 body shell、包裹 shell 和 sleep 三个 pid，然后挂住。"""
    p = _q(path.as_posix())
    return ("echo $$ > %s\n"
            "echo $PPID >> %s\n"
            "sleep 600 &\n"
            "echo $! >> %s\n"
            "wait\n") % (p, p, p)


def _read_pids(path, want=3, timeout=8.0):
    """等 body 把 pid 写完；body 刚起时文件可能只写了一半。"""
    deadline = time.monotonic() + timeout
    pids = []
    while time.monotonic() < deadline:
        try:
            text = path.read_text()
        except OSError:
            text = ""
        pids = [int(x) for x in text.split() if x.isdigit()]
        if len(pids) >= want:
            return pids
        time.sleep(0.05)
    raise AssertionError(f"pid 文件在 {timeout:g}s 内没有写全：{path} -> {pids}")


def _pgid(pid):
    """pid 的进程组号。Linux/macOS 用 ps -o；MSYS 的 ps 不认 -o，退回 ps -l 的 PGID 列。"""
    r = _sh("ps -o pgid= -p %d 2>/dev/null | awk 'NR == 1 { print $1 }'"
            % int(pid))
    pg = r.stdout.strip()
    if pg.isdigit():
        return pg
    r = _sh("ps -l -p %d 2>/dev/null" % int(pid))
    rows = r.stdout.splitlines()
    if len(rows) >= 2:
        head = rows[0].split()
        if "PGID" in head:
            cols = rows[1].split()
            if len(cols) > head.index("PGID"):
                return cols[head.index("PGID")]
    return ""


def _posix_path_for(path):
    """把 Windows 路径换成 sh 眼里的写法：MSYS 的 PATH 条目只认 /d/... 形式。"""
    raw = path.as_posix()
    conv = _sh("cygpath -u %s 2>/dev/null || printf '%%s' %s" % (_q(raw), _q(raw)))
    return conv.stdout.strip() or raw


def _wait_pids_gone(pids, timeout=10.0, interval=0.1):
    """在主机上轮询到所有 pid 都不存在。返回是否等到。"""
    targets = " ".join(str(int(p)) for p in pids)
    rounds = max(1, int(timeout / interval))
    script = (
        "i=0\n"
        "while [ \"$i\" -lt %d ]; do\n"
        "  a=\n"
        "  for p in %s; do kill -0 \"$p\" 2>/dev/null && a=1; done\n"
        "  [ -z \"$a\" ] && exit 0\n"
        "  sleep %s 2>/dev/null || sleep 1\n"
        "  i=$((i + 1))\n"
        "done\n"
        "exit 1\n") % (rounds, targets, interval)
    return _sh(script, timeout=timeout + 30).returncode == 0


# ---- A1：本机路径 ----------------------------------------------------------

def test_a_hung_local_oob_command_is_killed_with_everything_it_started(monkeypatch,
                                                                       tmp_path):
    pidfile = tmp_path / "pids"
    body = _hang_body(pidfile)
    monkeypatch.setattr(server, "_tmux_oob_argv",
                        lambda tm, script: [SH, "-c", script])

    started = time.monotonic()
    with pytest.raises(server.TmuxOobUnknown):
        run(server._tmux_oob_local({}, body, 1.0))
    elapsed = time.monotonic() - started
    assert elapsed < 3.0, f"1 秒超时没有按时上抛：{elapsed:.2f}s"

    pids = _read_pids(pidfile)
    assert _wait_pids_gone(pids, 10.0), \
        f"超时后仍有本次调用派生的进程存活：{pids}"


# ---- A2：主机侧包裹器单独跑 -------------------------------------------------

def test_the_host_wrapper_ends_the_tree_after_its_deadline(tmp_path):
    pidfile = tmp_path / "pids"
    started = time.monotonic()
    r = _sh(server._tmux_oob_wrap(_hang_body(pidfile), 1.0))
    elapsed = time.monotonic() - started

    assert r.returncode == server.OOB_TIMEOUT_RC
    assert server.OOB_TIMEOUT_MARK in r.stdout
    # 1.5s 到点；MSYS 上 ps/awk 每次启动都要几百毫秒，给足但必须有上限。
    assert elapsed < 15.0, f"看门狗没有在期限内收尾：{elapsed:.2f}s"
    pids = _read_pids(pidfile)
    assert _wait_pids_gone(pids, 10.0), \
        f"看门狗收尾后仍有进程存活：{pids}"


@pytest.mark.parametrize("body,expected", [
    ("echo hi", 0),
    ("exit 7", 7),
    ("exit 124", 124),      # 命令自己退 124 不能被当成看门狗终止
])
def test_a_normal_exit_is_not_reported_as_a_watchdog_kill(body, expected):
    r = _sh(server._tmux_oob_wrap(body, 1.0))
    assert r.returncode == expected
    assert server.OOB_TIMEOUT_MARK not in r.stdout


def test_a_normal_exit_does_not_wait_for_the_watchdog_deadline():
    """看门狗是后台子 shell：它一旦继承了 stdout 管道，communicate() 就要等它睡完整个
    deadline 才 EOF——一条 echo 会变成 timeout + 0.5 秒。带外超时正好等于 deadline，
    于是真机上每条带外命令都被判超时并降级到屏幕通道。这里用 5 秒 deadline 断言正常
    命令立刻返回，任何让看门狗重新持有管道的改动都会在这里失败。"""
    started = time.monotonic()
    r = _sh(server._tmux_oob_wrap("echo hi", 5.0))
    elapsed = time.monotonic() - started

    assert r.returncode == 0
    assert server.OOB_TIMEOUT_MARK not in r.stdout
    assert elapsed < 3.0, f"正常命令等满了看门狗 deadline：{elapsed:.2f}s"


def test_a_command_that_traps_term_is_still_reported_as_timed_out(tmp_path):
    """忽略 TERM 的命令即使自己退出 0，也仍然是一次超时——判据是看门狗的标记，
    不是命令的退出状态。"""
    pidfile = tmp_path / "pids"
    body = "trap 'exit 0' TERM\n" + _hang_body(pidfile)
    r = _sh(server._tmux_oob_wrap(body, 1.0))
    assert r.returncode == server.OOB_TIMEOUT_RC
    assert server.OOB_TIMEOUT_MARK in r.stdout
    assert _wait_pids_gone(_read_pids(pidfile), 10.0)


# ---- N1/N2：按组发信号只发给确认过的组长 --------------------------------

def test_a_group_leader_descendant_is_still_collected(tmp_path):
    """负 pid 唯一有用的场合：后代自己是一个进程组组长。Git Bash 没有 setsid，
    用 `set -m` 让后台 job 自成一个进程组（PGID == PID，两种平台都实测过），
    语义与 setsid 相同；测试会先确认它确实领先于自己的组。"""
    pidfile = tmp_path / "pids"
    p = _q(pidfile.as_posix())
    body = ("set -m\n"
            "echo $$ > %s\n"
            "echo $PPID >> %s\n"
            "sleep 600 &\n"
            "echo $! >> %s\n"
            "wait\n") % (p, p, p)
    proc = subprocess.Popen([SH, "-c", server._tmux_oob_wrap(body, 1.0)],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True)
    try:
        pids = _read_pids(pidfile)
        leader = pids[2]
        assert _pgid(leader) == str(leader), "构造的后代不是进程组组长"
        out, _ = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
    assert proc.returncode == server.OOB_TIMEOUT_RC
    assert server.OOB_TIMEOUT_MARK in out
    assert _wait_pids_gone(pids, 10.0), f"组长后代没有被收掉：{pids}"


def test_a_sibling_in_the_wrappers_process_group_survives_the_cleanup(tmp_path):
    """S1：与包裹 shell 同组、但不是本次调用后代的兄弟进程，超时收尾后必须存活。"""
    ids = tmp_path / "ids"
    q = _q(ids.as_posix())
    hang = server._tmux_oob_wrap(_hang_body(tmp_path / "pids"), 1.0)
    script = (("echo $$ > %s\n"
               "sleep 777 &\n"
               "sp=$!\n"
               "echo $sp >> %s\n") % (q, q)
              + hang + "\n"
              + 'if kill -0 "$sp" 2>/dev/null; then echo KCSIBLING=alive; '
                'else echo KCSIBLING=dead; fi\n'
              + 'kill -9 "$sp" 2>/dev/null\n')
    proc = subprocess.Popen([SH, "-c", script], stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)
    try:
        shell_pid, sibling_pid = _read_pids(ids, want=2)
        assert _pgid(shell_pid) == _pgid(sibling_pid) != "", \
            "构造的兄弟进程不在包裹 shell 的进程组里"
        out, _ = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
    assert "KCSIBLING=alive" in out, out
    assert _wait_pids_gone([sibling_pid], 10.0)


# ---- A3：KCOOBRC 协议兼容 ---------------------------------------------------

def _kcoobrc_protocol(script):
    """远端 JS 侧 `__kcOobExec` 用的同一段包裹（server.py:OOB_BRIDGE）。"""
    return ("{ " + script + "\n} 2>&1; __kcoob_rc=$?; "
            "printf \"\\nKCOOBRC=%s\\n\" \"$__kcoob_rc\"")


def test_the_kcoobrc_protocol_survives_the_wrapper():
    r = _sh(_kcoobrc_protocol(server._tmux_oob_wrap("echo hi", 2.0)))
    rc, lines = server._tmux_oob_rc_split(r.stdout, r.returncode)
    assert rc == 0 and lines == ["hi"]

    r = _sh(_kcoobrc_protocol(server._tmux_oob_wrap("exit 7", 2.0)))
    rc, lines = server._tmux_oob_rc_split(r.stdout, r.returncode)
    assert rc == 7 and lines == []


def test_a_watchdog_kill_turns_into_unknown_not_a_normal_exit_code():
    with pytest.raises(server.TmuxOobUnknown):
        server._tmux_oob_result(server.OOB_TIMEOUT_RC,
                                ["out", server.OOB_TIMEOUT_MARK], 2)
    # 同一个 124，没有标记就是命令自己的退出码
    assert server._tmux_oob_result(server.OOB_TIMEOUT_RC, ["out"], 2) == {
        "rc": server.OOB_TIMEOUT_RC, "lines": ["out"]}


class _LocalExecPage:
    """Termius 的 SSH exec 带外通道：用本机 sh 跑同一段 KCOOBRC 协议。"""

    async def oob_exec(self, tab_id, script, timeout):
        r = _sh(_kcoobrc_protocol(script))
        return {"ok": True, "rc": 0, "out": r.stdout}


def test_the_remote_branch_also_turns_a_watchdog_kill_into_unknown():
    page = _LocalExecPage()
    s = {"id": "aaaa1111-0000-0000-0000-0000000000aa", "protocol": "ssh"}
    assert run(server._tmux_oob_run_raw(page, s, {}, "echo hi", 2.0)) == {
        "rc": 0, "lines": ["hi"]}
    with pytest.raises(server.TmuxOobUnknown):
        run(server._tmux_oob_run_raw(page, s, {}, "sleep 600", 1.0))


# ---- A4：没有 coreutils timeout --------------------------------------------

def test_the_watchdog_does_not_need_coreutils_timeout(tmp_path):
    """PATH 前缀里放一个坏掉的 timeout：任何 `timeout` 调用都会失败。看门狗照常工作，
    因为它从不依赖 `timeout`（macOS / busybox / 精简容器同理）。"""
    shadow = tmp_path / "shadow"
    shadow.mkdir()
    if os.name == "nt":
        false_exe = shutil.which("false")
        assert false_exe, "Git Bash 自带的 false.exe 不见了"
        shutil.copyfile(false_exe, shadow / "timeout.exe")
    else:
        broken = shadow / "timeout"
        broken.write_text("#!/bin/sh\nexit 127\n")
        broken.chmod(0o755)
    prefix = "PATH=%s:$PATH; export PATH\n" % _q(_posix_path_for(shadow))
    assert _sh(prefix + "timeout -k 1 1 true").returncode != 0, \
        "PATH 前缀没有把 timeout 挡住"

    pidfile = tmp_path / "pids"
    r = _sh(prefix + server._tmux_oob_wrap(_hang_body(pidfile), 1.0))
    assert r.returncode == server.OOB_TIMEOUT_RC
    assert server.OOB_TIMEOUT_MARK in r.stdout
    assert _wait_pids_gone(_read_pids(pidfile), 10.0)