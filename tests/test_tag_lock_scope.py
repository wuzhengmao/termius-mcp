"""session_tag 锁只保护 tab 的选择/创建/认领，tmux 执行段在锁外跑。

0.5.23 把长任务转成后台作业后，被转交的协程仍整段持有 tag 锁：命令在 task pane 里
跑着的时候，同一 session_tag 的任何其它执行类工具调用都会报 busy。这里用可控的
fake 完成信号（不用真实 sleep）钉住三件事：

1. tmux 模式下一条命令还在跑时，同 tag 的另一次调用必须成功返回；
2. plain 模式（tm 为 None）下同样的并发仍然被串行化（tag 锁必须还在）；
3. 两个调用同时需要新开 tab 时只开出一个（tag 锁仍然保护创建）。
"""
import asyncio
import re
import time

import pytest

import server
from conftest import FakeBridge, FakeTerm, run

TAB = "aaaa1111-0000-0000-0000-0000000000ab"
TAG = "lock-scope"
JOB_RE = re.compile(r"job=(job-[0-9a-f]+)")


def tm_state():
    return {"session": "agent", "owner": server._tmux_owner(TAG, False),
            "work_name": f"cc-{TAG}", "version": "tmux 3.3a", "tag": TAG}


class SlowExec:
    """第一次执行挂起，直到测试放行；后续调用立即返回。

    完成信号完全由测试驱动，等待期间不消耗墙钟时间。"""

    def __init__(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.commands = []

    async def __call__(self, p, s, command, timeout, sudo=False, tag=None):
        self.commands.append(command)
        if len(self.commands) == 1:
            self.started.set()
            await self.release.wait()
        return {"status": "done", "rc": 0, "body": [f"ran {command}"]}


@pytest.fixture
def tab(monkeypatch, lockdir, tmp_path):
    term = FakeTerm(TAB, name="tmux", protocol="local", prompt="me@box %")
    bridge = FakeBridge([term])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    monkeypatch.setattr(server, "XFER_DIR", tmp_path / "xfer")
    monkeypatch.setattr(server, "SETTLE", 0.01)
    server._mark_opened(TAB, tag=TAG)
    server._write_claim(TAB, tag=TAG)

    async def no_dash(p, s, tag, **kwargs):
        return ""

    monkeypatch.setattr(server, "_dash_action_for_tab", no_dash)
    return bridge, term


def job_id(text):
    match = JOB_RE.search(text)
    assert match, text
    return match.group(1)


async def poll_until(jid, needle, timeout=5.0):
    collected = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        out = await server.job_output(jid, session_tag=TAG)
        collected.append(out)
        if needle in out:
            return "\n".join(collected), out
        await asyncio.sleep(0.05)
    raise AssertionError(f"{needle!r} never appeared in job {jid}: "
                         + "\n---\n".join(collected))


# ---- A. tmux 模式：执行段不再持有 tag 锁 ------------------------------------

def test_run_script_returns_while_run_on_host_still_runs_in_a_tmux_pane(
        tab, monkeypatch):
    """run_on_host 已经转后台作业、命令仍卡在 task pane 里时，同一 tag 的
    run_script 必须能拿到 tag 锁并成功返回（0.5.23 实测到的 busy 回归）。"""
    bridge, _term = tab
    server._write_tmux(TAB, tm_state())
    slow = SlowExec()
    monkeypatch.setattr(server, "_tmux_exec", slow)
    monkeypatch.setenv(server.JOB_WAIT_ENV, "0.3")

    async def fake_connect(name, **kwargs):
        return {"kind": "reused", "s": bridge._sessions()[0], "new_claim": False,
                "tmux": None}

    monkeypatch.setattr(server, "_connect_tab", fake_connect)

    async def scenario():
        first = await server.run_on_host(["web-1"], "slow-command", timeout=30,
                                         session_tag=TAG)
        assert "status=running" in first and "job=" in first
        await asyncio.wait_for(slow.started.wait(), 2)

        started = time.monotonic()
        out = await asyncio.wait_for(
            server.run_script("echo hi\n", session=TAB, interpreter="sh",
                              timeout=10, session_tag=TAG), 5)
        assert time.monotonic() - started < 1.0
        assert "exit=0" in out and "ran" in out

        slow.release.set()
        _collected, done = await poll_until(job_id(first), "status=done")
        assert "finished=yes" in done

    run(scenario())


def test_run_command_returns_while_run_script_still_runs_in_a_tmux_pane(
        tab, monkeypatch):
    """run_script 的 tmux 执行段在锁外：脚本还在 pane 里跑，run_command 照常执行。"""
    _bridge, _term = tab
    server._write_tmux(TAB, tm_state())
    slow = SlowExec()
    monkeypatch.setattr(server, "_tmux_exec", slow)
    monkeypatch.setenv(server.JOB_WAIT_ENV, "0.3")

    async def scenario():
        first = await server.run_script("echo slow\n", session=TAB, interpreter="sh",
                                        timeout=30, session_tag=TAG)
        assert "status=running" in first and "job=" in first
        await asyncio.wait_for(slow.started.wait(), 2)

        out = await asyncio.wait_for(
            server.run_command("echo fast", session=TAB, timeout=10,
                               session_tag=TAG), 5)
        assert "exit=0" in out and "ran echo fast" in out

        slow.release.set()
        _collected, done = await poll_until(job_id(first), "status=done")
        assert "finished=yes" in done

    run(scenario())


# ---- B. plain 模式：仍然串行，不得变成并发 ----------------------------------

def test_plain_mode_calls_for_the_same_tag_are_still_serialised(tab, monkeypatch):
    """tm 为 None 时同一块屏无法并发：第二次调用必须在 LOCK_WAIT 之后拿 busy 错误，
    而不是趁第一次还在跑就插进去。"""
    _bridge, _term = tab
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_exec(p, s, command, timeout, sudo=False, tag=None, **kwargs):
        started.set()
        await release.wait()
        return {"status": "done", "rc": 0, "body": ["ok"]}

    monkeypatch.setattr(server, "_exec", slow_exec)
    monkeypatch.setenv(server.JOB_WAIT_ENV, "1.0")

    async def scenario():
        first = await server.run_command("slow", session=TAB, timeout=30,
                                         session_tag=TAG)
        assert "status=running" in first and "job=" in first
        await asyncio.wait_for(started.wait(), 2)

        with pytest.raises(RuntimeError, match="busy with another call"):
            await server.run_command("fast", session=TAB, timeout=10,
                                     session_tag=TAG)

        release.set()
        _collected, done = await poll_until(job_id(first), "status=done")
        assert "finished=yes" in done

    run(scenario())


# ---- C. 并发开 tab：tag 锁仍然只开一个 --------------------------------------

def test_two_calls_that_need_a_new_tab_open_only_one(tab, monkeypatch):
    """两个调用同时发现「自己没有 tab」时，tag 锁必须让第二个在第一个完成后再判断，
    于是它复用刚开出来的 tab，而不是再开一个。"""
    bridge, _term = tab
    monkeypatch.setattr(server, "LOCK_WAIT", 5.0)

    async def no_tmux(p, s, tag, temp=False, scope=None, allow_join=True):
        return {"enabled": False, "version": None, "state": None, "note": ""}

    monkeypatch.setattr(server, "_tmux_after_connect", no_tmux)

    real_open = bridge._openLocalTab
    opened = []
    opened_once = asyncio.Event()
    gate = asyncio.Event()

    async def slow_open():
        opened.append(1)
        opened_once.set()
        await gate.wait()
        return real_open()

    monkeypatch.setattr(bridge, "_openLocalTab", slow_open)

    async def scenario():
        first = asyncio.create_task(server.open_local_tab(session_tag="fresh"))
        second = asyncio.create_task(server.open_local_tab(session_tag="fresh"))
        await asyncio.wait_for(opened_once.wait(), 2)
        gate.set()
        results = await asyncio.gather(first, second)

        assert len(opened) == 1, opened
        assert len(bridge.terms) == 2          # 原来的 tab + 新开的唯一一个
        assert all("reused" in r or "opened" in r for r in results)

    run(scenario())


# ---- D. 锁外执行时 tab 已不可用：明确报错，绝不换 tab 键入 ------------------

def test_tmux_exec_refuses_a_tab_that_was_closed_while_the_lock_was_released(tab):
    """tab 在标签段之后、执行段之前被并发关闭（或重连换了 id）：命令必须明确报
    「tab 已不可用」，而不是打给别的 tab / 别的 pane。"""
    bridge, _term = tab

    async def scenario():
        s = bridge._sessions()[0]
        del bridge.terms[TAB]                  # 并发关闭
        with pytest.raises(RuntimeError, match="已不可用"):
            await server._tmux_exec(bridge, s, "echo hi", 10, tag=TAG)

    run(scenario())