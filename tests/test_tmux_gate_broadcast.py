"""tmux 版本门控的升级提示必须到达 run_on_host / run_script(host=...) 的调用方，
并且同一 tab 同一判定只播报一次（判定按 tab 记录，换一个 tab 要重新播报）。"""
import pytest

import server
from conftest import FakeTerm, run
from test_connect import HOSTS, ConnectBridge, _fast_sleep

TAG = "gate-unit"
PHRASE = "低于承载最低版本"


def _probe_says(monkeypatch, version_line):
    """让 tmux 探测只回答给定的 KCTMUX 行，不真的进 tmux 模式。"""
    async def ensure(p, s):
        return {"kind": "posix"}

    async def plain(p, s, shell, script, timeout):
        return {"status": "done", "rc": 0, "body": [version_line]}

    monkeypatch.setattr(server, "_ensure_shell", ensure)
    monkeypatch.setattr(server, "_tmux_plain_run", plain)


def _probe_versions(monkeypatch, versions, default="tmux_3.5"):
    """按 tab 名（主机名）给不同的 tmux 版本，用来构造部分主机判定 old 的场景。"""
    async def ensure(p, s):
        return {"kind": "posix"}

    async def plain(p, s, shell, script, timeout):
        v = versions.get(s["name"], default)
        return {"status": "done", "rc": 0, "body": [f"KCTMUX v={v}|in=|w=0"]}

    monkeypatch.setattr(server, "_ensure_shell", ensure)
    monkeypatch.setattr(server, "_tmux_plain_run", plain)


def _fake_script_io(monkeypatch):
    async def put(p, s, data, remote, timeout):
        return "unused"

    async def ex(p, s, command, timeout, sudo=False, **kwargs):
        return {"status": "done", "rc": 0, "body": ["script-ok"]}

    monkeypatch.setattr(server, "_put_bytes", put)
    monkeypatch.setattr(server, "_exec", ex)


@pytest.fixture
def bridge(monkeypatch, lockdir):
    b = ConnectBridge([FakeTerm("aaaa1111-0000-0000-0000-000000000001")], HOSTS,
                      term_outputs={"uptime": ["up 7 days"], "echo hi": ["hi"]})
    monkeypatch.setattr(server, "Page", lambda: b)
    monkeypatch.setattr(server.asyncio, "sleep", _fast_sleep)
    monkeypatch.delenv("TERMIUS_CONNECT_ALLOW", raising=False)
    monkeypatch.setenv("TERMIUS_TMUX", "auto")
    return b


def test_run_on_host_puts_the_old_tmux_note_above_the_first_host_block(
        bridge, monkeypatch):
    _probe_says(monkeypatch, "KCTMUX v=tmux_1.8|in=|w=0")
    out = run(server.run_on_host("web-1", "uptime", timeout=5, session_tag=TAG))
    lines = out.splitlines()
    assert lines[0].startswith("1 host(s), 1 ok, 0 failed")
    warn = [i for i, ln in enumerate(lines) if ln.startswith("⚠ ")]
    assert len(warn) == 1
    assert lines[warn[0]].startswith("⚠ web-1 [cccc0001]: ")
    assert PHRASE in lines[warn[0]] and "tmux 1.8" in lines[warn[0]]
    first_block = next(i for i, ln in enumerate(lines) if ln.startswith("=== "))
    assert warn[0] < first_block
    assert "up 7 days" in out


def test_multi_host_partial_old_lists_the_note_once_and_in_the_header(
        bridge, monkeypatch):
    _probe_versions(monkeypatch, {"web-1": "tmux_2.9a", "db-1": "tmux_3.5"})
    out = run(server.run_on_host(["web-1", "db-1"], "uptime", timeout=5, session_tag=TAG))
    lines = out.splitlines()
    warnings = [ln for ln in lines if ln.startswith("⚠ ")]
    assert len(warnings) == 1
    assert warnings[0].startswith("⚠ web-1 [cccc0001]: ")
    assert PHRASE in warnings[0] and "tmux 2.9a" in warnings[0]
    assert "⚠ db-1" not in out
    assert out.index("⚠") < out.index("=== web-1 ") < out.index("=== db-1 ")
    # 顶部汇总已说明，主机块内不得重复同一句
    assert out.count(PHRASE) == 1


def test_run_on_host_without_a_tag_also_puts_the_note_in_the_header(
        bridge, monkeypatch):
    _probe_says(monkeypatch, "KCTMUX v=tmux_1.8|in=|w=0")
    out = run(server.run_on_host("web-1", "uptime", timeout=5))
    lines = out.splitlines()
    assert lines[0].startswith("1 host(s), 1 ok, 0 failed")
    assert lines[1].startswith("⚠ web-1 [cccc0001]: ")
    assert out.index("⚠") < out.index("=== ")
    assert "up 7 days" in out


def test_the_same_tab_is_not_told_twice(bridge, monkeypatch):
    _probe_says(monkeypatch, "KCTMUX v=tmux_1.8|in=|w=0")
    first = run(server.run_on_host("web-1", "uptime", timeout=5, session_tag=TAG))
    assert PHRASE in first
    second = run(server.run_on_host("web-1", "uptime", timeout=5, session_tag=TAG))
    assert PHRASE not in second


def test_run_script_puts_the_old_tmux_note_on_the_first_line(bridge, monkeypatch):
    _probe_says(monkeypatch, "KCTMUX v=tmux_1.8|in=|w=0")
    _fake_script_io(monkeypatch)
    out = run(server.run_script("echo hi\n", host="web-1", timeout=5, session_tag=TAG))
    lines = out.splitlines()
    assert lines[0].startswith("⚠ ")
    assert PHRASE in lines[0] and "tmux 1.8" in lines[0]
    assert lines[1].startswith("[web-1]")
    assert "script-ok" in out and "exit=0" in out


def _ok_gate_after_connect(monkeypatch, version="tmux 3.5"):
    async def after(p, s, tag, temp=False, scope=None, allow_join=True):
        gate = server._tmux_host_gate(version)
        return {"enabled": True, "version": gate["version"], "state": None,
                "note": gate["note"], "gate": gate}

    monkeypatch.setattr(server, "_tmux_after_connect", after)


def test_a_supported_version_adds_no_tmux_line_to_run_on_host(bridge, monkeypatch):
    _ok_gate_after_connect(monkeypatch)
    out = run(server.run_on_host("web-1", "uptime", timeout=5, session_tag=TAG))
    assert "up 7 days" in out and "exit=0" in out
    assert PHRASE not in out and "tmux" not in out.lower()
    assert "⚠" not in out
    lines = out.splitlines()
    assert lines[1].startswith("=== web-1 ")
    assert "\n\n" not in out


def test_a_supported_version_adds_no_tmux_line_to_run_script(bridge, monkeypatch):
    _ok_gate_after_connect(monkeypatch)
    _fake_script_io(monkeypatch)
    out = run(server.run_script("echo hi\n", host="web-1", timeout=5, session_tag=TAG))
    assert "script-ok" in out and "exit=0" in out
    assert PHRASE not in out and "tmux" not in out.lower()
    assert "⚠" not in out
    assert out.startswith("[web-1]")
    assert "\n\n" not in out


def test_an_unreadable_version_is_announced_with_the_gate_note(bridge, monkeypatch):
    _probe_says(monkeypatch, "KCTMUX v=tmux_banana|in=|w=0")
    note = server._tmux_host_gate("tmux banana")["note"]
    assert note
    out = run(server.run_on_host("web-1", "uptime", timeout=5, session_tag=TAG))
    warnings = [ln for ln in out.splitlines() if ln.startswith("⚠ ")]
    assert len(warnings) == 1
    assert warnings[0].startswith("⚠ web-1 [cccc0001]: ") and note in warnings[0]
    assert out.index("⚠") < out.index("=== ")


def test_dedupe_is_per_tab_so_a_second_tab_is_announced_again(bridge, monkeypatch):
    _probe_says(monkeypatch, "KCTMUX v=tmux_1.8|in=|w=0")
    out = run(server.run_on_host(["web-1", "db-1"], "uptime", timeout=5,
                                 session_tag=TAG))
    warnings = [ln for ln in out.splitlines() if ln.startswith("⚠ ")]
    assert len(warnings) == 2
    assert warnings[0].startswith("⚠ web-1 [cccc0001]: ")
    assert warnings[1].startswith("⚠ db-1 [cccc0002]: ")
    assert out.index(warnings[0]) < out.index("=== ")
    assert out.index(warnings[1]) < out.index("=== ")


def test_the_same_verdict_on_the_same_tab_is_only_announced_once(lockdir):
    gate = server._tmux_host_gate("tmux 1.8")
    info = {"enabled": True, "version": gate["version"], "state": None,
            "note": gate["note"], "gate": gate}
    first = server._tmux_gate_broadcast("cccc1111-0000-0000-0000-000000000001", info)
    assert PHRASE in first
    assert server._tmux_gate_broadcast(
        "cccc1111-0000-0000-0000-000000000001", info) == ""


def test_a_verdict_without_the_internal_marker_is_still_recognised(lockdir):
    """_tmux_enter_mode 的既有形状（版本 + note，state/error 皆空）也要认。"""
    info = {"enabled": True, "version": "tmux 2.8", "state": None,
            "note": server._tmux_host_gate("tmux 2.8")["note"]}
    assert PHRASE in server._tmux_gate_broadcast(
        "dddd1111-0000-0000-0000-000000000001", info)


def test_a_reuse_note_without_a_version_is_not_a_gate_verdict(lockdir):
    info = {"enabled": True, "version": None, "state": None,
            "note": "复用的 tab 不重复探测 tmux"}
    assert server._tmux_gate_broadcast(
        "dddd1111-0000-0000-0000-000000000002", info) == ""