"""真机 tmux 集成验证（不依赖 Termius）。

外层 tmux 的一个 pane 扮演 Termius 的 tab：它跑着 bash，随后被 attach 到内层 tmux
会话。`LivePage` 把 server.py 需要的 input()/read() 翻译成对外层 pane 的
`tmux send-keys` / `tmux capture-pane`，所以走的是真实的 tmux 命令与真实终端。

    TMUX_TMPDIR=/tmp/... python3 -I tests/tmux_live.py

验收点：
  1. 4 个任务并发：首个工作窗 2×2（控制 pane + 3 个任务 pane），第 4 个任务开
     第 2 个工作窗；
  2. 已有工作窗全部满格时，下一个任务开新窗口；
  3. client 把焦点切到任务 pane 后再下发命令，命令不会落进那个 pane；
  4. 任务完成后 pane 复用/回收，重复几十次数量收敛；回收会整窗关掉空的工作窗；
  5. run_script 也走 pane；每个工作窗的第 0 格始终是控制 pane。
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import server  # noqa: E402

TAB = "aaaa1111-2222-3333-4444-555555555555"
TAG = "itest"
OUTER = "kctab"


def tmux(*args: str, check: bool = True, env: dict | None = None) -> str:
    """对外层 tmux 服务发命令。"""
    full_env = dict(os.environ)
    if env:
        full_env.update(env)
    r = subprocess.run(["tmux", "-L", OUTER, *args], capture_output=True, text=True,
                       env=full_env)
    if check and r.returncode != 0:
        raise RuntimeError(f"tmux {' '.join(args)}: {r.stderr.strip()}")
    return r.stdout


def _inner_socket() -> str | None:
    """内层（被测 server）的 socket 路径。

    tmux 客户端不会因为我们往子进程环境里塞 TMUX_TMPDIR 就改变连接路径：那个变量
    只在 server 建 socket 时生效，而且路径还要再套一层 `tmux-<uid>`。不加 -S 就会连
    到这台机器上默认的 agent 会话——验证的是别的服务端，断言却看起来通过。"""
    tmpdir = os.environ.get("TMUX_TMPDIR")
    if not tmpdir:
        return None
    for name in ("default", "kctab"):
        p = Path(tmpdir) / f"tmux-{os.getuid()}" / name
        if p.exists():
            return str(p)
    return None


def inner(*args: str, check: bool = True) -> str:
    """对内层（隔离 socket）tmux 发命令，用于检查 pane 布局。"""
    sock = _inner_socket()
    argv = ["tmux", *(["-S", sock] if sock else []), *args]
    r = subprocess.run(argv, capture_output=True, text=True,
                       env=dict(os.environ))
    if check and r.returncode != 0:
        raise RuntimeError(f"tmux {' '.join(args)}: {r.stderr.strip()}")
    return r.stdout


def strip_ansi(text: str) -> str:
    return server.ANSI.sub("", text)


class LivePage:
    """server.Page 的替身：一个外层 tmux pane 就是 Termius tab。"""

    def __init__(self, target: str):
        self.target = target
        self.windows = 1
        self.closed: list[str] = []
        self.titles: dict[str, str] = {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def _send(self, data: str) -> None:
        if data == "\r":
            tmux("send-keys", "-t", self.target, "Enter")
        elif data == "\x03":
            tmux("send-keys", "-t", self.target, "C-c")
        elif data == "\x15":
            tmux("send-keys", "-t", self.target, "C-u")
        else:
            tmux("send-keys", "-t", self.target, "-l", "--", data)

    def _read(self, start: int | None = None) -> dict:
        # 不用 -J：bridge 的 prompt_row/cursor_row 是缓冲区物理行号，这里必须一
        # 一对应，否则换行后的命令会让 read(start) 切错位置。
        raw = tmux("capture-pane", "-p", "-t", self.target, "-S", "-10000")
        lines = raw.splitlines()
        fmt = tmux("display-message", "-p", "-t", self.target,
                   "#{cursor_x}|#{cursor_y}|#{pane_width}|#{pane_height}").strip()
        cx, cy, cols, height = (int(x) for x in fmt.split("|"))
        visible_start = max(0, len(lines) - height)
        row = min(len(lines) - 1, visible_start + cy)
        prompt_line = strip_ansi(lines[row]) if lines else ""
        # capture-pane trims trailing spaces; the real xterm buffer keeps them, and
        # _at_prompt requires the cursor to sit after "<prompt>$ ". Pad to cursor_x.
        before = (prompt_line[:cx]).ljust(cx)
        return {"lines": lines[start:] if start is not None else lines,
                "prompt_row": row,
                "prompt_line": prompt_line,
                "before_cursor": before,
                "cursor_x": cx,
                "cursor_row": row,
                "cols": cols}

    def _sessions(self) -> list[dict]:
        return [{
            "id": TAB, "title": "itest", "name": "itest", "protocol": "ssh",
            "host": "itest", "host_local_id": 1, "address": "127.0.0.1",
            "connected": True, "active": True, "rendered": True,
            "via": "pool", "mounted": True,
        }]

    async def call(self, fn: str, *args):
        if fn == "sessions":
            return self._sessions()
        if fn == "read":
            return self._read(args[1] if len(args) > 1 else None)
        if fn == "scrollback":
            raw = tmux("capture-pane", "-p", "-t", self.target, "-S", "-10000")
            return {"lines": raw.splitlines()}
        if fn == "input":
            self._send(args[1])
            return True
        if fn == "renameTab":
            self.titles[args[0]] = args[1]
            return {"id": args[0], "title": args[1]}
        if fn == "closeTab":
            self.closed.append(args[0])
            return {"id": args[0]}
        if fn == "sftpPut":
            _tid, local, remote, _mode, _size, _timeout = args
            shutil.copyfile(local, remote)
            os.chmod(remote, 0o700)
            return {"size": os.path.getsize(remote)}
        if fn == "sftpUnlink":
            Path(args[1]).unlink(missing_ok=True)
            return True
        if fn == "typeHostPassword":
            raise RuntimeError("sudo is not part of this live test")
        raise RuntimeError(f"LivePage has no bridge method {fn}")


async def wait_for(pred, timeout=10.0, what="condition"):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if pred():
            return
        await asyncio.sleep(0.1)
    raise AssertionError(f"timed out waiting for {what}")


def pane_list() -> list[dict]:
    fmt = ("#{window_id}|#{window_name}|#{pane_id}|#{pane_index}|#{pane_left}|"
           "#{pane_top}|#{pane_width}|#{pane_height}|#{@agent_state}")
    out = inner("list-panes", "-a", "-F", fmt)
    rows = []
    for ln in out.splitlines():
        parts = ln.split("|")
        if len(parts) < 9:
            continue
        rows.append({"window": parts[0], "name": parts[1], "pane": parts[2],
                     "index": int(parts[3]), "left": int(parts[4]),
                     "top": int(parts[5]), "width": int(parts[6]),
                     "height": int(parts[7]), "state": parts[8]})
    return rows


def window_list() -> list[dict]:
    out = inner("list-windows", "-a", "-F",
                "#{window_id}|#{window_name}|#{window_index}|#{@agent_window}")
    rows = []
    for ln in out.splitlines():
        p = ln.split("|")
        if len(p) >= 4:
            rows.append({"id": p[0], "name": p[1], "index": int(p[2]), "kind": p[3]})
    return rows


def work_windows() -> list[dict]:
    return sorted((w for w in window_list() if w["kind"] == "work"),
                  key=lambda w: w["index"])


def panes_of(wid: str) -> list[dict]:
    return [p for p in pane_list() if p["window"] == wid]


def task_panes() -> list[dict]:
    return [p for p in pane_list() if p["state"] != "control"]


def assert_one_control_pane_per_window() -> None:
    for w in work_windows():
        rows = panes_of(w["id"])
        controls = [p for p in rows if p["state"] == "control"]
        assert len(controls) == 1, (w, rows)
        # 用户配置可能把 pane-base-index 设成 1：断言控制 pane 是编号最小的
        # 那一格（“第 0 格”），而不是硬编码 0。
        assert controls[0]["index"] == min(p["index"] for p in rows), (w, rows)
        assert controls[0]["left"] == min(p["left"] for p in rows), (w, rows)
        assert controls[0]["top"] == min(p["top"] for p in rows), (w, rows)


async def main() -> int:
    sock = Path(tempfile.mkdtemp(prefix="kctmux-sock-"))
    os.environ["TMUX_TMPDIR"] = str(sock)
    state = Path(tempfile.mkdtemp(prefix="kctmux-state-"))
    server.LOCK_DIR = state / "locks"
    server.LOCK_DIR.mkdir(mode=0o700)
    server._DEFAULT_LOCK_DIR = server.LOCK_DIR
    server._DEFAULT_FILE_DIR = state / "files"
    server.XFER_DIR = state / "files"
    os.environ["TERMIUS_TMUX"] = "auto"
    server.TMUX_POLL = 0.2
    server.TMUX_IDLE_TTL = 600.0

    tmux("new-session", "-d", "-s", OUTER, "-x", "160", "-y", "200",
         "--", "env", "-u", "TMUX", "bash", "--norc", "--noprofile", "-i")
    target = tmux("list-panes", "-t", OUTER, "-F", "#{pane_id}").strip().splitlines()[0]

    page = LivePage(target)
    server.Page = lambda: page
    server._mark_opened(TAB, tag=TAG)
    server._write_claim(TAB, tag=TAG)
    s = page._sessions()[0]

    # 1) 探测 + attach
    shell = await server._ensure_shell(page, s)
    probe = await server._tmux_plain_run(page, s, shell,
                                         server._tmux_probe_script(), 12)
    print("probe:", shell.get("kind"), probe)
    info = await server._tmux_after_connect(page, s, TAG)
    print("attach:", info)
    assert info.get("state"), info
    ctl = info["state"]
    print("session:", ctl["session"], "control pane:", ctl["control_pane"],
          "control window:", ctl["control_name"], "index:", ctl["control_index"])
    assert ctl["control_pane"].startswith("%")
    assert work_windows()[0]["name"] == f"dsh-{TAG}", work_windows()

    # 2) 四个任务并发：首窗 2×2（控制 + 3 任务），第 4 个开第 2 个工作窗
    tasks = [asyncio.create_task(server.run_command(
        f"sleep 15; echo TASK{i}_DONE", session=TAB[:8], timeout=40, session_tag=TAG))
        for i in range(1, 5)]

    def sleeping_panes() -> int:
        n = 0
        for p in pane_list():
            if p["state"] == "control":
                continue
            cmd = inner("display-message", "-p", "-t", p["pane"],
                        "#{pane_current_command}").strip()
            n += cmd == "sleep"
        return n

    await wait_for(lambda: sleeping_panes() == 4, timeout=25,
                   what="four task panes running at the same time")
    print("concurrent running sleeps:", sleeping_panes())
    results = await asyncio.gather(*tasks)
    for i, out in enumerate(results, 1):
        print(f"task {i}:", out.splitlines()[0])
        assert f"TASK{i}_DONE" in out and "exit=0" in out, out

    panes = task_panes()
    print("task panes after 4:", len(panes))
    assert len(panes) == 4, panes
    wins = work_windows()
    assert len(wins) == 2, wins
    assert [w["name"] for w in wins] == [f"dsh-{TAG}", f"dsh-{TAG}-2"], wins
    first = panes_of(wins[0]["id"])
    assert len(first) == 4, first                       # 控制 + 3 任务
    left = sorted(p["left"] for p in first)
    top = sorted(p["top"] for p in first)
    assert len(set(left)) == 2 and len(set(top)) == 2, first   # 2×2
    assert_one_control_pane_per_window()

    # 2b) 所有工作窗满格后，再来的任务开新窗口
    async def seventh():
        await asyncio.sleep(0.8)
        return await server.run_command("sleep 15; echo TASK7_DONE", session=TAB[:8],
                                        timeout=40, session_tag=TAG)

    seven = await asyncio.gather(
        *[server.run_command(f"sleep 15; echo AGAIN{i}", session=TAB[:8], timeout=40,
                             session_tag=TAG) for i in range(1, 7)],
        seventh())
    assert "TASK7_DONE" in seven[-1], seven[-1]
    wins = work_windows()
    print("windows after 7 concurrent:", [(w["name"], w["index"]) for w in wins])
    assert len(wins) == 3, wins
    assert [w["name"] for w in wins] == [
        f"dsh-{TAG}", f"dsh-{TAG}-2", f"dsh-{TAG}-3"], wins
    assert len(task_panes()) == 7, task_panes()
    assert_one_control_pane_per_window()

    # 3) client 切到任务窗，再下发命令：不能落进该 pane
    busy_task = asyncio.create_task(server.run_command(
        "sleep 30", session=TAB[:8], timeout=60, session_tag=TAG))
    await wait_for(
        lambda: any(inner("display-message", "-p", "-t", p["pane"],
                          "#{pane_current_command}").strip() == "sleep"
                    for p in pane_list()),
        timeout=10, what="a busy sleep pane")
    busy_pane = None
    for p in pane_list():
        cmd = inner("display-message", "-p", "-t", p["pane"],
                    "#{pane_current_command}").strip()
        if cmd == "sleep":
            busy_pane = p["pane"]
            break
    assert busy_pane, "no busy sleep pane"
    busy_win = inner("display-message", "-p", "-t", busy_pane, "#{window_id}").strip()
    inner("select-window", "-t", busy_win)
    inner("select-pane", "-t", busy_pane)      # 让 client 明确停在这个 busy pane 上
    await asyncio.sleep(0.4)
    out = await server.run_command("echo SAFE_AFTER_SWITCH", session=TAB[:8],
                                   timeout=20, session_tag=TAG)
    print("after switch:", out.splitlines()[0])
    assert "SAFE_AFTER_SWITCH" in out and "exit=0" in out, out
    busy_screen = inner("capture-pane", "-p", "-J", "-t", busy_pane, "-S", "-200")
    assert "SAFE_AFTER_SWITCH" not in busy_screen
    assert "tmux list-" not in busy_screen and "capture-pane" not in busy_screen
    # 收尾：把 busy 的 pane 中断，让它回到空闲
    note = await server.send_key("ctrl-c", session=TAB[:8], session_tag=TAG,
                                 pane=busy_pane)
    print("interrupt:", note.splitlines()[0])
    busy_task.cancel()
    with contextlib.suppress(BaseException):
        await busy_task

    # 4) 串行重复 30 次：pane 数量收敛（复用）
    before = len(pane_list())
    for i in range(30):
        out = await server.run_command(f"echo REPEAT{i}", session=TAB[:8], timeout=15,
                                       session_tag=TAG)
        assert f"REPEAT{i}" in out, out
    after = pane_list()
    print("pane count before/after 30 repeats:", before, len(after))
    # 复用后不再增长：每个工作窗最多 3 个任务 pane，控制 pane 永远在第 0 格。
    assert len(after) == before, (before, after)
    assert len(task_panes()) <= 9, after
    assert_one_control_pane_per_window()

    # 显式回收：空闲超过 TTL 的 pane 清掉；空的工作窗整窗关闭
    server.TMUX_IDLE_TTL = 1.0
    await asyncio.sleep(1.5)                 # 现在 TTL=1s
    print("status before reclaim:\n" +
          "\n".join((await server.tmux_status(session=TAB[:8],
                                              session_tag=TAG)).splitlines()[:12]))
    rec = await server.tmux_reclaim(session=TAB[:8], session_tag=TAG)
    print("reclaim:", rec.splitlines()[0])
    await asyncio.sleep(0.3)
    after = pane_list()
    print("pane count after reclaim:", len(after))
    assert len(after) == 1 and after[0]["state"] == "control", after
    # 只剩第 1 工作窗的控制 pane：第 2+ 工作窗连控制 pane 一起释放了
    assert len(work_windows()) == 1, work_windows()
    assert after[0]["pane"] == ctl["control_pane"], after

    # 5) run_script 走 pane
    script = "echo SCRIPT_HELLO\nprintf 'rc=%s\\n' \"$1\"\n"
    out = await server.run_script(script, session=TAB[:8], interpreter="sh",
                                  args="ARGS", timeout=20, session_tag=TAG)
    print("script:", out.splitlines()[0])
    assert "SCRIPT_HELLO" in out and "rc=ARGS" in out and "exit=0" in out, out
    assert_one_control_pane_per_window()

    print("LIVE OK")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(main()))
    finally:
        subprocess.run(["tmux", "-L", OUTER, "kill-server"], capture_output=True)
        subprocess.run(["tmux", "kill-server"], capture_output=True)