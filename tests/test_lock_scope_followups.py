"""0.5.25：session_tag 锁收尾（A1/A2/A3）与 tmux 视图/门控遗留（B/C）。

所有并发都用可控的 Event 作为完成信号，不靠真实等待；断言的是「谁必须等谁」。
"""
import asyncio
import json
import re
import time

import pytest

import server
from conftest import FakeBridge, FakeTerm, run

TAG = "lock-scope-2"
TAB_A = "aaaa1111-0000-0000-0000-0000000000aa"
TAB_B = "bbbb2222-0000-0000-0000-0000000000bb"
PRE = "cccc3333-0000-0000-0000-0000000000cc"
JOB_RE = re.compile(r"job=(job-[0-9a-f]+)")


def _job_id(text):
    match = JOB_RE.search(text)
    assert match, text
    return match.group(1)


async def _poll_done(jid, timeout=5.0):
    deadline = time.monotonic() + timeout
    out = ""
    while time.monotonic() < deadline:
        out = await server.job_output(jid, session_tag=TAG)
        if "finished=yes" in out:
            return out
        await asyncio.sleep(0.05)
    raise AssertionError("job never finished:\n" + out)


# ---- A1：安装期间，另一个 tab 上的调用必须能完成 ------------------------------

def test_install_tmux_does_not_block_a_call_on_another_tab(monkeypatch, lockdir):
    a = FakeTerm(TAB_A, name="box-a", protocol="ssh", prompt="u@a $")
    b = FakeTerm(TAB_B, name="box-b", protocol="ssh", prompt="u@b $")
    bridge = FakeBridge([a, b])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    for t in (a, b):
        server._mark_opened(t.id, tag=TAG)
        server._write_claim(t.id, tag=TAG)

    async def ensure(p, s):
        return {"kind": "posix"}

    async def probe(p, s, shell, script, timeout):
        return {"status": "done", "rc": 0, "body": ["KCTMUX v=none|in=|w=0"]}

    started, release = asyncio.Event(), asyncio.Event()

    async def install_now(*args, **kwargs):
        started.set()
        await release.wait()
        return "INSTALLED"

    monkeypatch.setattr(server, "_ensure_shell", ensure)
    monkeypatch.setattr(server, "_tmux_plain_run", probe)
    monkeypatch.setattr(server, "_install_tmux_now", install_now)
    monkeypatch.setattr(server, "SETTLE", 0.01)
    monkeypatch.setenv(server.JOB_WAIT_ENV, "1.0")
    b.outputs["echo hi"] = ["hi"]

    async def scenario():
        first = await server.install_tmux(session=TAB_A, session_tag=TAG)
        assert "status=running" in first and "job=" in first
        await asyncio.wait_for(started.wait(), 2)

        # 安装还卡在 TAB_A 里；同 tag 在另一个 tab 上的调用必须完成。
        out = await asyncio.wait_for(
            server.run_command("echo hi", session=TAB_B, session_tag=TAG), 5)
        assert "exit=0" in out and "hi" in out

        release.set()
        done = await _poll_done(_job_id(first))
        assert "INSTALLED" in done

    run(scenario())


# ---- A2：连接期间不挡其它调用，同 host 只开一个 tab，不同 host 并行 -----------

class HostBridge(FakeBridge):
    """FakeBridge + saved hosts. `_connectHost(..., False)` is where a real connect
    spends its time, so the tests park there with an Event."""

    def __init__(self, terms, hosts):
        super().__init__(terms)
        self.hosts = hosts
        self.actual_connects = []
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.both = asyncio.Event()

    def _hosts(self):
        return self.hosts

    def _host(self, ref):
        return next(h for h in self.hosts
                    if h["label"] == ref or h["address"] == ref)

    def _add_host_tab(self, h):
        t = FakeTerm(f"dddd{len(self.terms):04d}-0000-0000-0000-000000000001",
                     name=h["label"], protocol="ssh", prompt="u@h $")
        t.host_local_id = h["local_id"]
        self.terms[t.id] = t
        self._seed_shell(t)
        return t

    def _sessions(self):
        out = super()._sessions()
        for s in out:
            tab = self.terms[s["id"]]
            if getattr(tab, "host_local_id", None) is not None:
                h = next(h for h in self.hosts
                         if h["local_id"] == tab.host_local_id)
                s["host"], s["name"] = h["label"], h["label"]
                s["host_local_id"] = h["local_id"]
                s["protocol"], s["address"] = "ssh", h["address"]
        return out

    async def _connectHost(self, ref, dry_run):
        h = self._host(ref)
        if dry_run:
            return {"label": h["label"], "address": h["address"], "dry_run": True}
        self.actual_connects.append(h["label"])
        if getattr(self, "barrier", False):
            if len(self.actual_connects) == 2:
                self.both.set()
            await asyncio.wait_for(self.both.wait(), 3)
        else:
            self.entered.set()
            await self.release.wait()
        self._add_host_tab(h)
        return {"label": h["label"], "address": h["address"], "dry_run": False}


HOSTS = [{"local_id": 1, "label": "web-1", "address": "10.0.0.1"},
         {"local_id": 2, "label": "db-1", "address": "10.0.0.2"}]


def test_connect_host_does_not_block_other_calls_and_same_host_reuses_the_tab(
        monkeypatch, lockdir):
    pre = FakeTerm(PRE, name="Local Terminal", protocol="local")
    bridge = HostBridge([pre], HOSTS)
    monkeypatch.setattr(server, "Page", lambda: bridge)
    server._mark_opened(PRE, tag=TAG)
    server._write_claim(PRE, tag=TAG)
    pre.outputs["echo hi"] = ["hi"]

    async def scenario():
        first = asyncio.create_task(
            server.connect_host("web-1", probe=False, session_tag=TAG))
        await asyncio.wait_for(bridge.entered.wait(), 2)

        # 连接还在进行：同 tag 在另一个 tab 上的调用必须完成，不能报 busy。
        out = await asyncio.wait_for(
            server.run_command("echo hi", session=PRE, session_tag=TAG), 5)
        assert "exit=0" in out and "hi" in out

        # 同一台主机的第二个连接同时开始：必须排队，然后复用第一个开出的 tab。
        second = asyncio.create_task(
            server.connect_host("web-1", probe=False, session_tag=TAG))
        await asyncio.sleep(0.1)
        bridge.release.set()
        r1 = await asyncio.wait_for(first, 10)
        r2 = await asyncio.wait_for(second, 10)

        assert bridge.actual_connects == ["web-1"], bridge.actual_connects
        assert "opened as tab" in r1
        assert "reused existing tab" in r2
        host_tabs = [t for t in bridge.terms.values() if t.name == "web-1"]
        assert len(host_tabs) == 1

    run(scenario())


def test_two_different_hosts_connect_in_parallel(monkeypatch, lockdir):
    pre = FakeTerm(PRE, name="Local Terminal", protocol="local")
    bridge = HostBridge([pre], HOSTS)
    bridge.barrier = True
    monkeypatch.setattr(server, "Page", lambda: bridge)

    async def scenario():
        # 串行的实现（一把全局 connect 锁）会让第一个永远停在 _connectHost 里，
        # 等不到第二个进入 -> both 永不置位 -> 这里 3 秒超时失败。
        results = await asyncio.wait_for(asyncio.gather(
            server.connect_host("web-1", probe=False, session_tag=TAG),
            server.connect_host("db-1", probe=False, session_tag=TAG)), 6)
        assert all("opened as tab" in r for r in results), results
        assert sorted(bridge.actual_connects) == ["db-1", "web-1"]
        assert len([t for t in bridge.terms.values() if t.name == "web-1"]) == 1
        assert len([t for t in bridge.terms.values() if t.name == "db-1"]) == 1

    run(scenario())


# ---- A3：close_after 不得关掉被并发调用重新认领的 tab ------------------------

def test_close_after_skips_a_tab_reclaimed_by_a_concurrent_call(monkeypatch, lockdir):
    term = FakeTerm(TAB_A, name="web-1", protocol="ssh", prompt="u@h $")
    bridge = FakeBridge([term])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    server._mark_opened(TAB_A, tag=TAG)

    async def fake_run_one(name, command, timeout, sudo, claimed, opened, tag,
                           **kwargs):
        server._write_claim(term.id, tag=tag)
        claimed[term.id] = term.name
        if opened is not None:
            opened.append(dict(bridge._sessions()[0]))
        return {"status": "done", "rc": 0, "body": ["ok"]}, bridge._sessions()[0], ""

    real_close_tabs = server._close_tabs

    async def close_after_a_takeover(sessions, p=None, tag=None,
                                     require_unclaimed=False):
        # 模拟并发调用恰好在本调用释放 claim 之后、关闭之前复用并认领了该 tab。
        for s in sessions:
            server._write_claim(s["id"], tag=tag)
        return await real_close_tabs(sessions, p, tag,
                                     require_unclaimed=require_unclaimed)

    monkeypatch.setattr(server, "_run_one_host", fake_run_one)
    monkeypatch.setattr(server, "_close_tabs", close_after_a_takeover)

    out = run(server._run_on_host_tagged(
        ["web-1"], "echo hi", 5, False, 1, 0, False, True, 100, TAG))

    assert "closed 0 tab(s) newly opened by this call" in out
    assert "skipped closing" in out
    assert "claimed by" in out and "left open" in out
    assert term.id in bridge.terms
    assert bridge.closed == []
    # 并发调用留下的 claim 仍然属于它，没有被 close_after 抢走。
    assert server._read_claim(term.id)["tag"] == TAG


# ---- B：tmux_status 必须说明兄弟客户端的 window 不在本视图 -------------------

STATUS = (f"{server.TMUX_STATUS_SENTINEL}>>KC:cc-{TAG}<<>>KCP:%1<<")


def _status_env(monkeypatch, lockdir, windows, panes):
    term = FakeTerm(TAB_A, name="itest", protocol="local")
    term.lines = ["u@box $ ", STATUS]
    bridge = FakeBridge([term])
    owner = server._tmux_owner(TAG, False)
    tm = {"session": "agent", "owner": owner, "tag": TAG, "temp": False,
          "version": "tmux 3.3a", "work_name": f"cc-{TAG}",
          "work_base": f"cc-{TAG}"}

    async def resolve(p, session, strict=False, tag=None):
        return {"id": TAB_A, "name": "itest", "protocol": "local"}

    async def attached(p, s, tm):
        return tm

    async def live(p, s, tm):
        return windows, panes

    async def oob(p, s, tm):
        return None, "down"

    monkeypatch.setattr(server, "Page", lambda: bridge)
    monkeypatch.setattr(server, "_resolve", resolve)
    monkeypatch.setattr(server, "_read_tmux", lambda tab_id, tag=None: tm)
    monkeypatch.setattr(server, "_tmux_ensure_attached", attached)
    monkeypatch.setattr(server, "_tmux_live", live)
    monkeypatch.setattr(server, "_tmux_oob_ready", oob)
    return run(server.tmux_status(session=TAB_A, session_tag=TAG))


def _win(wid, index, name, owner):
    return {"id": wid, "index": str(index), "name": name, "kind": "work",
            "owner": owner}


def _pane(wid, pid, owner):
    return {"window": wid, "id": pid, "index": "0", "cmd": "sh", "mode": "0",
            "state": "idle", "since": time.time() - 5, "task": "",
            "left": 0, "top": 0, "width": 80, "height": 24, "owner": owner,
            "dash": "", "borrowed": ""}


def test_tmux_status_announces_sibling_client_windows(monkeypatch, lockdir):
    owner = server._tmux_owner(TAG, False)
    out = _status_env(
        monkeypatch, lockdir,
        [_win("@1", 0, f"cc-{TAG}", owner),
         _win("@2", 1, "dsh-someone-else", "dsh/someone-else")],
        [_pane("@1", "%1", owner)])

    assert f"window @1 #0 cc-{TAG}" in out
    assert "window @2" not in out
    assert "另有 1 个其它客户端的 window 不在本视图" in out
    assert "tmux list-windows -t agent" in out


def test_tmux_status_does_not_announce_when_only_our_windows_are_there(
        monkeypatch, lockdir):
    owner = server._tmux_owner(TAG, False)
    out = _status_env(monkeypatch, lockdir,
                      [_win("@1", 0, f"cc-{TAG}", owner)],
                      [_pane("@1", "%1", owner)])
    assert "另有" not in out


# ---- C：复用 plain tab 时按有效期补一次 tmux 门控探测 ------------------------

def test_reusing_a_plain_tab_probes_only_without_a_valid_conclusion(
        monkeypatch, lockdir):
    term = FakeTerm(TAB_A, name=f"cc-{TAG}", protocol="local", prompt="me@box %")
    bridge = FakeBridge([term])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    monkeypatch.setenv("TERMIUS_TMUX", "auto")
    server._mark_opened(TAB_A, tag=TAG)
    server._write_claim(TAB_A, tag=TAG)

    async def ensure(p, s):
        return {"kind": "posix"}

    probes = []

    async def probe(p, s, shell, script, timeout):
        probes.append(1)
        return {"status": "done", "rc": 0, "body": ["KCTMUX v=none|in=|w=0"]}

    monkeypatch.setattr(server, "_ensure_shell", ensure)
    monkeypatch.setattr(server, "_tmux_plain_run", probe)

    note = server._tmux_host_gate(None)["note"]

    first = run(server.open_local_tab(session_tag=TAG))
    assert probes == [1]
    assert note in first                       # 调用方拿到当前真实结论
    assert server._tmux_plain_read(TAB_A) is not None

    # 有效期内复用：不再探测，但结论仍然随结果返回。
    second = run(server.open_local_tab(session_tag=TAG))
    assert probes == [1]
    assert note in second

    # 结论过期：补一次探测。
    rec = json.loads(server._tmux_plain_path(TAB_A).read_text())
    rec["at"] = time.time() - server.TMUX_PLAIN_PROBE_TTL - 1
    server._tmux_plain_path(TAB_A).write_text(json.dumps(rec))
    third = run(server.open_local_tab(session_tag=TAG))
    assert probes == [1, 1]
    assert note in third


def test_reusing_a_tab_already_in_tmux_mode_never_probes(monkeypatch, lockdir):
    term = FakeTerm(TAB_A, name=f"cc-{TAG}", protocol="local", prompt="me@box %")
    bridge = FakeBridge([term])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    monkeypatch.setenv("TERMIUS_TMUX", "auto")
    server._mark_opened(TAB_A, tag=TAG)
    server._write_claim(TAB_A, tag=TAG)
    server._write_tmux(TAB_A, {"session": "agent",
                               "owner": server._tmux_owner(TAG, False),
                               "tag": TAG, "version": "tmux 3.3a",
                               "work_name": f"cc-{TAG}", "work_base": f"cc-{TAG}"})

    probes = []

    async def probe(*args, **kwargs):
        probes.append(1)
        raise AssertionError("a tab already in tmux mode must not be probed")

    async def oob(p, s, state):
        return "local", ""

    monkeypatch.setattr(server, "_tmux_plain_run", probe)
    monkeypatch.setattr(server, "_tmux_oob_ready", oob)

    out = run(server.open_local_tab(session_tag=TAG))
    assert probes == []
    assert "已承载" in out and "tmux 3.3a" in out