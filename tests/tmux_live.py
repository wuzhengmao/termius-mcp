"""真机 tmux 集成验证（不依赖 Termius）。

外层 tmux 的一个 pane 扮演 Termius 的 tab：它跑着 bash，随后被 attach 到内层 tmux
会话。`LivePage` 把 server.py 需要的 input()/read() 翻译成对外层 pane 的
`tmux send-keys` / `tmux capture-pane`，所以走的是真实的 tmux 命令与真实终端。

    python3 -I tests/tmux_live.py

验收点：
  1. 4 个任务并发：首个工作窗 2×2（dashboard/控制锚点 + 3 个任务 pane），第 4 个
     任务开第 2 个工作窗；
  2. 已有工作窗全部满格时，下一个任务开新窗口；
  3. client 把焦点切到任务 pane 后再下发命令，命令不会落进那个 pane；
  4. 任务完成后 pane 复用/回收，重复几十次数量收敛；回收会整窗关掉空的工作窗；
  5. run_script 也走 pane。带外通道可用时没有控制 pane；降级时主工作窗的 dashboard
     被借作控制 pane（借不到才建独立控制窗），断言按实际模式分支。
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import server  # noqa: E402

TAB = "aaaa1111-2222-3333-4444-555555555555"
TAG = "itest"
OUTER = "kctab"

# 没有 pid 的历史目录（旧版脚本留下的）多久没人碰才认为可以回收。有 pid 的新目录
# 不需要这个宽限：pid 不在就说明归属进程已死。
_STALE_DIR_GRACE = 60.0


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        # 本脚本依赖 POSIX 的 tmux / uid；Windows 上只做语法与导入检查，不猜 pid。
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class LiveCleanup:
    """tmux_live.py 与 tmux_oob_live.py 共用的一份运行期资源与清理。

    资源：两个 mkdtemp 目录（socket 根目录、状态目录）和本次运行创建的所有 tmux
    server（外层展示端 + 内层被测端）。清理必须覆盖成功、异常、SIGTERM / SIGHUP /
    SIGINT；SIGKILL 捕获不到，由下一次启动的 heal() 兜底。

    杀 server 一律 `tmux -S <本次目录里的精确 socket> kill-server`：不带 -S / -L 的
    裸 kill-server 会跟随环境里的 TMUX_TMPDIR，在 mkdtemp 之前崩溃时退化成连宿主
    默认 socket，可能误伤别人的 tmux server。"""

    def __init__(self, prefix: str):
        self.prefix = prefix
        self.sock: Path | None = None
        self.state: Path | None = None
        self._signals: list[int] = []
        self._cleaning = False

    # ---- 信号 ---------------------------------------------------------------
    def install_signals(self) -> None:
        """SIGTERM / SIGHUP / SIGINT 都转成 SystemExit，走 run_live() 的 finally。

        SIGINT 默认是 KeyboardInterrupt，同样会经过 finally；这里统一成一种路径，
        退出码按 128+signum。SIGKILL 无法捕获，交给 heal()。"""
        def _terminate(signum, _frame):
            raise SystemExit(128 + signum)

        for name in ("SIGTERM", "SIGHUP", "SIGINT"):
            sig = getattr(signal, name, None)
            if sig is None:                 # Windows 没有 SIGHUP
                continue
            try:
                signal.signal(sig, _terminate)
            except (ValueError, OSError):
                continue
            self._signals.append(sig)

    # ---- 目录 ---------------------------------------------------------------
    def make_dirs(self) -> None:
        """目录名带自己的 pid：SIGKILL 之后下一次运行能立刻判断归属进程已不在。"""
        self.sock = Path(tempfile.mkdtemp(
            prefix=f"{self.prefix}-sock-{os.getpid()}-"))
        self.state = Path(tempfile.mkdtemp(
            prefix=f"{self.prefix}-state-{os.getpid()}-"))
        os.environ["TMUX_TMPDIR"] = str(self.sock)

    # ---- 清理 ---------------------------------------------------------------
    def cleanup(self) -> None:
        """成功与失败都走这里：先按精确 socket 杀 server，再删两个临时目录。"""
        if self._cleaning:                  # 清理过程中再来一个信号不能打断它
            return
        self._cleaning = True
        for sig in self._signals:
            with contextlib.suppress(Exception):
                signal.signal(sig, signal.SIG_IGN)
        for path in (self.sock, self.state):
            if path is not None:
                self._kill_servers_under(path)
        for path in (self.sock, self.state):
            if path is not None:
                shutil.rmtree(path, ignore_errors=True)

    @staticmethod
    def _sock_files(root: Path) -> list[Path]:
        """目录里所有 tmux socket。Unix socket 不是普通文件：`is_file()` 对它返回
        False，只用 is_file 会把真正要杀的 server 全部漏掉，然后 rmtree 只删掉
        socket 名字、server 继续活着。"""
        try:
            return sorted(p for p in root.glob("tmux-*/*")
                          if p.is_socket() or p.is_file())
        except OSError:
            return []

    def _kill_servers_under(self, root: Path) -> None:
        for sock in self._sock_files(root):
            try:
                subprocess.run(["tmux", "-S", str(sock), "kill-server"],
                               capture_output=True, text=True, timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                continue

    # ---- 自愈（SIGKILL 兜底） ------------------------------------------------
    def heal(self) -> None:
        """启动时清理本脚本前缀下、归属进程已经不在的遗留目录与其 server。

        判据：
          - 名字以 `<prefix>-` 开头、且目录属于当前 uid（/tmp 是共享的）；
          - 新命名 `<prefix>-sock-<pid>-...` / `<prefix>-state-<pid>-...`：pid 就是
            判据，活着就跳过，死了就精确杀 socket 再删目录；
          - 历史命名 `<prefix>-sock-...` / `-state-...` / 裸 `<prefix>-<随机串>` 没有
            pid：有活着的 live 脚本进程把该目录当作自己的 TMUX_TMPDIR（读 /proc/
            <pid>/environ，且 cmdline 必须是 tmux_live.py / tmux_oob_live.py ——
            tmux server 和它拉起的 bash 也继承这个变量，它们不是归属进程）就跳过；
            没有归属进程就精确杀掉目录里的 server 再删目录。唯一的例外是刚建好、
            还没有任何 socket、且 60 秒内刚创建的目录：那可能是并发运行正在启动，
            先放过。
        """
        base = Path(tempfile.gettempdir())
        try:
            entries = sorted(base.iterdir())
        except OSError:
            return
        proc_available = Path("/proc").is_dir()
        for entry in entries:
            try:
                if not entry.is_dir() or not self._is_ours(entry.name):
                    continue
                if os.name != "nt" and entry.stat().st_uid != os.getuid():
                    continue            # /tmp 是共享的：别的用户的同名目录不碰
                if entry in (self.sock, self.state):
                    continue
                pid = self._owner_pid(entry.name)
                if pid is not None:
                    if pid == os.getpid() or _pid_alive(pid):
                        continue
                    self._kill_servers_under(entry)
                    shutil.rmtree(entry, ignore_errors=True)
                    continue
                sockets = self._sock_files(entry)
                if proc_available:
                    if self._owner_alive(entry):
                        continue
                    if not sockets \
                            and time.time() - entry.stat().st_mtime < _STALE_DIR_GRACE:
                        continue        # 并发运行刚建好目录、还没起 server 的瞬间
                else:
                    # 没有 /proc 的平台只能保守：活 server 就不碰。
                    if any(self._server_alive(s) for s in sockets):
                        continue
                    if time.time() - entry.stat().st_mtime < _STALE_DIR_GRACE:
                        continue
                self._kill_servers_under(entry)
                shutil.rmtree(entry, ignore_errors=True)
            except OSError:
                continue

    def _is_ours(self, name: str) -> bool:
        return bool(re.fullmatch(
            rf"{re.escape(self.prefix)}-[A-Za-z0-9_.-]+", name))

    def _owner_pid(self, name: str) -> int | None:
        m = re.fullmatch(
            rf"{re.escape(self.prefix)}-(?:sock|state)-(\d+)-[A-Za-z0-9_.-]+",
            name)
        return int(m.group(1)) if m else None

    @staticmethod
    def _owner_alive(root: Path) -> bool:
        """Linux：有没有活着的 live 脚本进程把这个目录当作自己的 TMUX_TMPDIR。

        目录里活着的 tmux server 及其 bash 子进程也继承 TMUX_TMPDIR，但它们不是
        归属进程：脚本被强杀后 server 会活下来，正是要清理的残留。所以只认 cmdline
        里带 tmux_live.py / tmux_oob_live.py 的进程。"""
        needle = f"TMUX_TMPDIR={root}".encode()
        scripts = (b"tmux_live.py", b"tmux_oob_live.py")
        try:
            entries = list(Path("/proc").iterdir())
        except OSError:
            return False
        for p in entries:
            if not p.name.isdigit():
                continue
            try:
                cmdline = (p / "cmdline").read_bytes()
            except OSError:
                continue
            argv = [a for a in cmdline.split(b"\0") if a]
            if not any(any(a.endswith(name) for name in scripts) for a in argv):
                continue
            try:
                env = (p / "environ").read_bytes()
            except OSError:
                continue
            if needle in env.split(b"\0"):
                return True
        return False

    @staticmethod
    def _server_alive(sock: Path) -> bool:
        try:
            r = subprocess.run(
                ["tmux", "-S", str(sock), "display-message", "-p", "#{pid}"],
                capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            return False
        return r.returncode == 0 and r.stdout.strip().isdigit()


def run_live(prefix: str, main) -> None:
    """两个 live 脚本共用的入口：信号 → 自愈 → 建目录 → main → 清理。"""
    life = LiveCleanup(prefix)
    life.install_signals()
    status = 0
    try:
        life.heal()
        life.make_dirs()
        status = asyncio.run(main(life))
    finally:
        life.cleanup()
    raise SystemExit(status)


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
           "#{pane_top}|#{pane_width}|#{pane_height}|#{@agent_state}|"
           "#{@agent_dash}|#{@agent_ctrl_borrowed}")
    out = inner("list-panes", "-a", "-F", fmt)
    rows = []
    for ln in out.splitlines():
        parts = ln.split("|")
        if len(parts) < 11:
            continue
        rows.append({"window": parts[0], "name": parts[1], "pane": parts[2],
                     "index": int(parts[3]), "left": int(parts[4]),
                     "top": int(parts[5]), "width": int(parts[6]),
                     "height": int(parts[7]), "state": parts[8],
                     "dash": parts[9], "borrowed": parts[10]})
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
    """可执行任务的 pane：dashboard 与降级路径借出去的 control 都不算。"""
    return [p for p in pane_list()
            if p["state"] not in ("control", server.TMUX_DASHBOARD_STATE)]


async def orchestration_mode(page, s, state) -> str:
    """实际编排模式：oob / borrowed-dashboard / independent-window / none。

    判定不靠猜：先问服务器带外通道是否可用；不可用时用当前状态文件里的
    control_pane 与窗口/pane 标记算出降级形态。"""
    kind, _why = await server._tmux_oob_ready(page, s, state)
    if kind:
        return "oob"
    tm = server._read_tmux(TAB, TAG) or state
    panes = [{"id": p["pane"], "window": p["window"], "state": p["state"],
              "dash": p["dash"], "borrowed": p["borrowed"]}
             for p in pane_list()]
    return server._tmux_control_mode(tm, window_list(), panes)


def assert_control_layout(mode: str) -> None:
    """按实际模式断言控制 pane 的形态（不是删掉断言）。

    - oob：正常路径不建控制 pane，出现任何 state=control 的 pane 都是回归；
    - borrowed-dashboard：只有主工作窗的 dashboard 被借出，全库恰好一个控制 pane，
      且它在主工作窗左上角（最小 index / left / top）；
    - independent-window：借不到 dashboard 的独立控制窗，工作窗里不得有控制 pane，
      控制 pane 恰好一个且在 @agent_window=control 的窗口里。
    """
    windows = window_list()
    panes = pane_list()
    work = sorted((w for w in windows if w["kind"] == "work"),
                  key=lambda w: w["index"])
    controls = [p for p in panes if p["state"] == "control"]
    if mode == "oob":
        assert controls == [], controls
        return
    if mode == "borrowed-dashboard":
        assert len(controls) == 1, controls
        primary = work[0]
        rows = [p for p in panes if p["window"] == primary["id"]]
        local = [p for p in rows if p["state"] == "control"]
        assert len(local) == 1, rows
        assert controls[0]["pane"] == local[0]["pane"], controls
        assert controls[0]["window"] == primary["id"], controls
        assert local[0]["index"] == min(p["index"] for p in rows), rows
        assert local[0]["left"] == min(p["left"] for p in rows), rows
        assert local[0]["top"] == min(p["top"] for p in rows), rows
        return
    if mode == "independent-window":
        control_windows = {w["id"] for w in windows if w["kind"] == "control"}
        for w in work:
            assert not any(p["state"] == "control"
                           for p in panes if p["window"] == w["id"]), w
        assert len(controls) == 1, controls
        assert controls[0]["window"] in control_windows, controls
        return
    raise AssertionError(f"degraded orchestration but no control pane: mode={mode!r}")


async def main(life: LiveCleanup) -> int:
    assert life.state is not None
    state = life.state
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
    mode = await orchestration_mode(page, s, ctl)
    print("orchestration mode at attach:", mode)
    # 控制 pane 是降级路径的懒建资源：带外模式根本没有；降级模式也要等第一次编排
    # 命令（借用 dashboard）之后才出现。这里只断言“模式和已有记录不矛盾”，真正的
    # 形态断言放在每条命令之后（assert_control_layout）。
    if mode == "oob":
        assert_control_layout("oob")       # 真实 pane 里不得有任何控制 pane
    elif ctl.get("control_pane"):
        assert str(ctl["control_pane"]).startswith("%"), ctl
    assert work_windows()[0]["name"] == f"dsh-{TAG}", work_windows()

    # 2) 四个任务并发：首窗 2×2（dashboard/控制锚点 + 3 任务），第 4 个开第 2 个工作窗
    tasks = [asyncio.create_task(server.run_command(
        f"sleep 15; echo TASK{i}_DONE", session=TAB[:8], timeout=40, session_tag=TAG))
        for i in range(1, 5)]

    def sleeping_panes() -> int:
        # dashboard 的渲染循环前台也是 sleep，必须只数任务 pane。
        return sum(
            1 for p in task_panes()
            if inner("display-message", "-p", "-t", p["pane"],
                     "#{pane_current_command}").strip() == "sleep")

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
    assert len(first) == 4, first                       # dashboard/控制锚点 + 3 任务
    left = sorted(p["left"] for p in first)
    top = sorted(p["top"] for p in first)
    assert len(set(left)) == 2 and len(set(top)) == 2, first   # 2×2
    assert_control_layout(await orchestration_mode(page, s, ctl))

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
    assert_control_layout(await orchestration_mode(page, s, ctl))

    # 3) client 切到任务窗，再下发命令：不能落进该 pane
    busy_task = asyncio.create_task(server.run_command(
        "sleep 30", session=TAB[:8], timeout=60, session_tag=TAG))
    await wait_for(
        lambda: any(inner("display-message", "-p", "-t", p["pane"],
                          "#{pane_current_command}").strip() == "sleep"
                    for p in task_panes()),
        timeout=10, what="a busy sleep pane")
    busy_pane = None
    for p in task_panes():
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
    # 复用后不再增长：每个工作窗最多 3 个任务 pane，第 1 格是 dashboard/控制锚点。
    assert len(after) == before, (before, after)
    assert len(task_panes()) <= 9, after
    assert_control_layout(await orchestration_mode(page, s, ctl))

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
    mode = await orchestration_mode(page, s, ctl)
    tm_now = server._read_tmux(TAB, TAG) or {}
    print("pane count after reclaim:", len(after), "mode:", mode)
    # 第 2+ 工作窗连任务 pane 一起释放，只剩主工作窗的锚点：
    #   oob                 → dashboard
    #   borrowed-dashboard  → 借出去的 dashboard（state=control）
    #   independent-window  → 主工作窗 dashboard + 独立控制窗的控制 pane
    assert len(work_windows()) == 1, work_windows()
    if mode == "oob":
        assert len(after) == 1, after
        assert after[0]["state"] == server.TMUX_DASHBOARD_STATE, after
        assert after[0]["pane"] == tm_now.get("dashboard_pane"), after
    elif mode == "borrowed-dashboard":
        assert len(after) == 1, after
        assert after[0]["state"] == "control", after
        assert after[0]["pane"] == tm_now.get("control_pane"), after
    else:                                   # independent-window
        work_ids = {w["id"] for w in work_windows()}
        work_side = [p for p in after if p["window"] in work_ids]
        ctl_side = [p for p in after if p["state"] == "control"]
        assert len(work_side) == 1, after
        assert work_side[0]["state"] == server.TMUX_DASHBOARD_STATE, after
        assert work_side[0]["pane"] == tm_now.get("dashboard_pane"), after
        assert len(ctl_side) == 1, after
        assert ctl_side[0]["pane"] == tm_now.get("control_pane"), after
        assert len(after) == 2, after       # 工作窗锚点 + 独立控制窗

    # 5) run_script 走 pane
    script = "echo SCRIPT_HELLO\nprintf 'rc=%s\\n' \"$1\"\n"
    out = await server.run_script(script, session=TAB[:8], interpreter="sh",
                                  args="ARGS", timeout=20, session_tag=TAG)
    print("script:", out.splitlines()[0])
    assert "SCRIPT_HELLO" in out and "rc=ARGS" in out and "exit=0" in out, out
    assert_control_layout(await orchestration_mode(page, s, ctl))

    print("LIVE OK")
    return 0


if __name__ == "__main__":
    run_live("kctmux", main)