"""本机带外通道的真 tmux 验收（不依赖 Termius）。

内层 tmux 会话是 agent 的 pane 池；外层 tmux 的一个 pane 只负责 attach，充当
“人类看得见的展示端”。server 走本机 subprocess 驱动内层 tmux，FakePage 的
read()/input() 一旦被调用就断言失败——证明编排没有碰终端画面。

    TMUX_TMPDIR=/tmp/... python3 -I tests/tmux_oob_live.py
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import server  # noqa: E402

TAB = "bbbb2222-3333-4444-5555-666666666666"
TAG = "oob-live"
OUTER = "kcoob"


def tmux(*args: str, check: bool = True) -> str:
    env = dict(os.environ)
    env.pop("TMUX", None)
    r = subprocess.run(["tmux", *args], capture_output=True, text=True, env=env)
    if check and r.returncode != 0:
        raise RuntimeError(f"tmux {' '.join(args)}: {r.stderr.strip()}")
    return r.stdout


class NoScreenPage:
    """Only sessions() is allowed. Anything that reads or types the terminal fails."""

    def __init__(self, session: dict):
        self.session = session
        self.windows = 1
        self.reads = 0
        self.inputs = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def call(self, fn: str, *args):
        if fn == "sessions":
            return [self.session]
        if fn == "read":
            self.reads += 1
            raise AssertionError("orchestration read the terminal screen")
        if fn == "input":
            self.inputs += 1
            raise AssertionError("orchestration typed into the terminal")
        raise AssertionError(f"unexpected bridge call {fn}")


async def main() -> int:
    sock = Path(tempfile.mkdtemp(prefix="kcoob-sock-"))
    os.environ["TMUX_TMPDIR"] = str(sock)
    state = Path(tempfile.mkdtemp(prefix="kcoob-state-"))
    server.LOCK_DIR = state / "locks"
    server.LOCK_DIR.mkdir(mode=0o700)
    server._DEFAULT_LOCK_DIR = server.LOCK_DIR
    server._DEFAULT_FILE_DIR = state / "files"
    server.XFER_DIR = state / "files"
    os.environ["TERMIUS_TMUX"] = "auto"
    server.TMUX_POLL = 0.2
    server.TMUX_IDLE_TTL = 600.0

    # Inner pool: one work window with a control pane.
    tmux("new-session", "-d", "-s", "agent", "-n", "dsh-oob",
         "-x", "160", "-y", "60", "--", "bash", "--norc", "--noprofile", "-i")
    tmux("set-option", "-t", "agent", "history-limit", "50000")
    win = tmux("list-windows", "-t", "agent", "-F", "#{window_id}").strip().splitlines()[0]
    win_index = int(tmux("display-message", "-p", "-t", win,
                         "#{window_index}").strip())
    tmux("set-option", "-w", "-t", win, "@agent_window", "work")
    control = tmux("list-panes", "-t", win, "-F", "#{pane_id}").strip().splitlines()[0]
    tmux("set-option", "-p", "-t", control, "@agent_state", "control")
    geom = tmux("display-message", "-p", "-t", control,
                "#{pane_left}|#{pane_top}|#{pane_width}|#{pane_height}").strip()
    rect = [int(x) for x in geom.split("|")]

    # A neighbour pane directly below the control pane, flooding continuously.
    neighbour = tmux("split-window", "-d", "-v", "-t", control,
                     "-P", "-F", "#{pane_id}").strip()
    tmux("set-option", "-p", "-t", neighbour, "@agent_state", "busy")
    tmux("send-keys", "-t", neighbour, "-l", "--",
         "while true; do echo NEIGHBOUR_FLOOD; sleep 0.02; done")
    tmux("send-keys", "-t", neighbour, "Enter")

    # The display client: an outer tmux pane attaching to the inner session. The
    # server never talks to it; it exists so list-clients says the tab is visible.
    tmux("-L", OUTER, "new-session", "-d", "-s", OUTER, "-x", "160", "-y", "60",
         "--", "bash", "--norc", "--noprofile", "-c",
         "exec env TMUX= tmux attach -t agent")
    await asyncio.sleep(0.5)
    clients = tmux("list-clients", "-t", "agent", "-F", "#{client_pid}").strip()
    assert clients, "the outer client did not attach"

    page = NoScreenPage({
        "id": TAB, "title": "oob", "name": "oob", "protocol": "local",
        "host": None, "host_local_id": None, "address": None,
        "connected": True, "active": True, "rendered": True,
        "via": "pool", "mounted": True,
    })
    server.Page = lambda: page
    server._mark_opened(TAB, tag=TAG)
    server._write_claim(TAB, tag=TAG)
    tm = {"session": "agent", "owner": f"agent/{TAG}", "prefix": "C-b",
          "control_name": "dsh-oob", "control_window": win,
          "control_index": win_index, "control_pane": control, "control_rect": rect,
          "work_name": "dsh-oob", "version": "tmux 3.3a", "tag": TAG,
          "temp": False, "wsl": False, "shell_kind": "posix"}
    server._write_tmux(TAB, tm)

    # Flood the control pane itself. Orchestration must not care at all.
    tmux("send-keys", "-t", control, "-l", "--", "yes CONTROL_FLOOD")
    tmux("send-keys", "-t", control, "Enter")
    await asyncio.sleep(0.6)

    tasks = [asyncio.create_task(server.run_command(
        f"sleep 0.8; echo OOB_TASK{i}_DONE", session=TAB[:8], timeout=40,
        session_tag=TAG)) for i in range(1, 5)]
    results = await asyncio.gather(*tasks)
    for i, out in enumerate(results, 1):
        print(f"task {i}:", out.splitlines()[0])
        assert f"OOB_TASK{i}_DONE" in out and "exit=0" in out, out
    assert page.reads == 0, page.reads
    assert page.inputs == 0, page.inputs
    print("CDP screen calls:", page.reads, page.inputs)

    # A second round proves pane reuse did not regress.
    for i in range(1, 5):
        out = await server.run_command(f"echo OOB_ROUND2_{i}", session=TAB[:8],
                                       timeout=30, session_tag=TAG)
        assert f"OOB_ROUND2_{i}" in out and "exit=0" in out, out
    assert page.reads == 0 and page.inputs == 0

    # Without session= the idle-tab selection must also avoid the screen: the
    # out-of-band list-clients check decides whether this tab is usable.
    out = await server.run_command("echo OOB_NO_SESSION", timeout=30,
                                   session_tag=TAG)
    assert "OOB_NO_SESSION" in out and "exit=0" in out, out
    assert page.reads == 0 and page.inputs == 0

    print("OOB LIVE OK")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(main()))
    finally:
        subprocess.run(["tmux", "-L", OUTER, "kill-server"], capture_output=True)
        subprocess.run(["tmux", "kill-server"], capture_output=True)