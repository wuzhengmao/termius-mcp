"""tmux 版本门控：抑制窗口按决策结局分档，且抑制必须对调用方可见（0.5.27）。

明确拒绝（以及安装成功）记 24 小时；无人应答、安装失败只记 30 分钟。旧记录
（`cancelled` 或表外未知 result）仍按 24 小时处理——旧格式分不清拒绝与超时，
宁可少问，不可变成刷屏。假 bridge / probe 桩沿用 test_tmux_gate_ask.py 的写法。
"""
import json
import time

import pytest

import server
import test_connect
from conftest import run
from test_connect import _fast_sleep
from test_tmux_gate_ask import (ADDRESS, TAG, AskTerm, new_bridge, probe,
                                write_decision)

PHRASE = "低于承载最低版本"
SCOPE = {"scope": "host", "host_local_id": 1, "address": ADDRESS, "label": "web-1"}


@pytest.fixture(autouse=True)
def _gate_env(monkeypatch):
    """环境变量在调用时读取；清掉外部干扰，只为本次用例显式设置。"""
    monkeypatch.delenv("TERMIUS_TMUX_ASK_TTL", raising=False)
    monkeypatch.delenv("TERMIUS_TMUX_RETRY_TTL", raising=False)
    monkeypatch.setenv("TERMIUS_TMUX_ASK", "auto")


@pytest.fixture
def bridge(monkeypatch, lockdir):
    AskTerm.answer = "n"
    monkeypatch.setattr(test_connect, "FakeTerm", AskTerm)
    b = new_bridge(monkeypatch)
    monkeypatch.setattr(server.asyncio, "sleep", _fast_sleep)
    monkeypatch.delenv("TERMIUS_CONNECT_ALLOW", raising=False)
    monkeypatch.setenv("TERMIUS_TMUX", "auto")
    monkeypatch.setattr(server, "TMUX_GATE_ASK_SECONDS", 1)
    return b


def _session(tab="tab-1"):
    return {"id": tab, "name": "web-1", "address": ADDRESS, "protocol": "ssh",
            "connected": True}


# 1
def test_a_refusal_is_still_suppressed_after_23_hours(lockdir):
    write_decision(ADDRESS, time.time() - 23 * 3600, result="declined", choice="no")
    rec = server._tmux_ask_recent(ADDRESS)
    assert isinstance(rec, dict) and rec["result"] == "declined"


# 2
def test_a_timeout_is_suppressed_for_ten_minutes_not_thirty_one(lockdir):
    write_decision(ADDRESS, time.time() - 10 * 60, result="timeout", choice="none")
    assert server._tmux_ask_recent(ADDRESS) is not None
    write_decision(ADDRESS, time.time() - 31 * 60, result="timeout", choice="none")
    assert server._tmux_ask_recent(ADDRESS) is None


# 3
def test_a_failed_install_uses_the_same_short_window_as_a_timeout(lockdir):
    write_decision(ADDRESS, time.time() - 10 * 60, result="failed", choice="yes")
    assert server._tmux_ask_recent(ADDRESS) is not None
    write_decision(ADDRESS, time.time() - 31 * 60, result="failed", choice="yes")
    assert server._tmux_ask_recent(ADDRESS) is None


# 4
def test_a_successful_install_stays_quiet_for_23_hours(lockdir):
    write_decision(ADDRESS, time.time() - 23 * 3600, result="installed", choice="yes")
    assert server._tmux_ask_recent(ADDRESS) is not None


# 5
def test_an_old_cancelled_record_keeps_the_24_hour_window(lockdir):
    write_decision(ADDRESS, time.time() - 23 * 3600, result="cancelled", choice="no")
    rec = server._tmux_ask_recent(ADDRESS)
    assert isinstance(rec, dict) and rec["result"] == "cancelled"


# 6
def test_an_unknown_result_does_not_reopen_the_question(lockdir):
    write_decision(ADDRESS, time.time() - 23 * 3600, result="weird", choice="no")
    assert server._tmux_ask_recent(ADDRESS) is not None


# 7
def test_a_countdown_without_an_answer_is_recorded_as_none_timeout(bridge, monkeypatch):
    probe(monkeypatch, "tmux_1.8")
    AskTerm.answer = "timeout"
    out = run(server.run_on_host("web-1", "uptime", timeout=5, session_tag=TAG))
    rec = json.loads(server._tmux_ask_path(ADDRESS).read_text())
    assert rec["decision"] == "none" and rec["result"] == "timeout"
    assert "up 7 days" in out and "exit=0" in out


# 8
def test_a_countdown_without_an_answer_says_nobody_answered(bridge, monkeypatch):
    probe(monkeypatch, "tmux_1.8")
    AskTerm.answer = "timeout"
    out = run(server.run_on_host("web-1", "uptime", timeout=5, session_tag=TAG))
    assert "无人应答" in out
    assert "用户选择暂不升级" not in out


# 9
def test_a_suppressed_ask_says_why_and_how_to_lift_it(lockdir, monkeypatch):
    probe(monkeypatch, "tmux_1.8")
    write_decision(ADDRESS, time.time() - 60, result="declined", choice="no")
    info = run(server._tmux_enter_mode(None, _session(), TAG, False, scope=SCOPE))
    note = info["note"]
    assert "未询问" in note and "删除" in note
    assert str(server._tmux_ask_path(ADDRESS).resolve()) in note
    assert "decision=no" in note and "result=declined" in note
    assert "剩余抑制时间" in note


# 10
def test_a_host_without_tmux_gets_its_note_delivered(lockdir):
    gate = server._tmux_host_gate(None)
    info = {"version": None, "state": None, "note": gate["note"], "gate": gate}
    note = server._tmux_gate_broadcast("eeee1111-0000-0000-0000-000000000001", info)
    assert "没有 tmux" in note


# 11
def test_a_suppression_note_is_not_eaten_by_an_earlier_version_note(lockdir, monkeypatch):
    probe(monkeypatch, "tmux_1.8")
    tab = "eeee1111-0000-0000-0000-000000000002"
    gate = server._tmux_host_gate("tmux 1.8")
    first = {"version": "tmux 1.8", "state": None, "note": gate["note"], "gate": gate}
    assert PHRASE in server._tmux_gate_broadcast(tab, first)
    write_decision(ADDRESS, time.time() - 60, result="declined", choice="no")
    info = run(server._tmux_enter_mode(None, _session(tab), TAG, False, scope=SCOPE))
    note = server._tmux_gate_broadcast(tab, info)
    assert note and "未询问" in note and "删除" in note


# 12
def test_the_ttl_environment_variables_win_and_bad_values_fall_back(lockdir, monkeypatch):
    monkeypatch.setenv("TERMIUS_TMUX_RETRY_TTL", "120")
    write_decision(ADDRESS, time.time() - 30, result="timeout", choice="none")
    assert server._tmux_ask_recent(ADDRESS) is not None
    write_decision(ADDRESS, time.time() - 121, result="timeout", choice="none")
    assert server._tmux_ask_recent(ADDRESS) is None
    monkeypatch.setenv("TERMIUS_TMUX_ASK_TTL", "7200")
    write_decision(ADDRESS, time.time() - 7100, result="declined", choice="no")
    assert server._tmux_ask_recent(ADDRESS) is not None
    write_decision(ADDRESS, time.time() - 7201, result="declined", choice="no")
    assert server._tmux_ask_recent(ADDRESS) is None
    for bad in ("0", "-5", "abc", ""):
        monkeypatch.setenv("TERMIUS_TMUX_RETRY_TTL", bad)
        monkeypatch.setenv("TERMIUS_TMUX_ASK_TTL", bad)
        assert server._tmux_gate_retry_ttl() == server.TMUX_GATE_RETRY_TTL
        assert server._tmux_gate_ask_ttl() == server.TMUX_GATE_ASK_TTL


def test_tmux_status_shows_the_window_that_is_actually_in_force(lockdir):
    write_decision(ADDRESS, time.time() - 60, result="timeout", choice="none")
    line = server._tmux_ask_status_line(_session())
    assert "result=timeout" in line and "30 分钟内不再询问" in line
    write_decision(ADDRESS, time.time() - 60, result="declined", choice="no")
    line = server._tmux_ask_status_line(_session())
    assert "result=declined" in line and "24h 内不再询问" in line


def test_off_mode_is_configuration_not_memory_so_it_explains_no_suppression(
        lockdir, monkeypatch):
    probe(monkeypatch, "tmux_1.8")
    write_decision(ADDRESS, time.time() - 60, result="declined", choice="no")
    monkeypatch.setenv("TERMIUS_TMUX_ASK", "off")
    info = run(server._tmux_enter_mode(None, _session(), TAG, False, scope=SCOPE))
    assert "未询问" not in info["note"]


# ===== 第二轮追加：抑制说明的归因必须准确 =====

def _only_tab(b):
    return b.terms["aaaa1111-0000-0000-0000-000000000001"]


# A1
def test_a_non_bash_shell_is_never_blamed_on_the_decision_record(lockdir, monkeypatch):
    probe(monkeypatch, "tmux_1.8")
    write_decision(ADDRESS, time.time() - 60, result="declined", choice="no")

    async def powershell(p, s):
        return {"kind": "powershell", "family": "powershell"}

    monkeypatch.setattr(server, "_ensure_shell", powershell)
    info = run(server._tmux_enter_mode(None, _session(), TAG, False, scope=SCOPE))
    assert "本次未询问" not in info["note"]
    assert PHRASE in info["note"]


# A2
def test_a_tab_that_is_not_at_a_prompt_is_never_blamed_on_the_record(
        lockdir, monkeypatch):
    probe(monkeypatch, "tmux_1.8")
    write_decision(ADDRESS, time.time() - 60, result="declined", choice="no")
    b = new_bridge(monkeypatch)
    monkeypatch.setattr(server, "_at_prompt", lambda data: False)
    info = run(server._tmux_enter_mode(b, _session(_only_tab(b).id), TAG, False,
                                       scope=SCOPE))
    assert "本次未询问" not in info["note"]
    assert PHRASE in info["note"]


# A3
def test_a_tab_inside_another_tmux_client_is_never_blamed_on_the_record(
        lockdir, monkeypatch):
    async def ensure(p, s):
        return {"kind": "posix", "family": "bash", "version": "5.2"}

    async def plain(p, s, shell, script, timeout):
        return {"status": "done", "rc": 0, "body": ["KCTMUX v=tmux_1.8|in=1|w=0"]}

    monkeypatch.setattr(server, "_ensure_shell", ensure)
    monkeypatch.setattr(server, "_tmux_plain_run", plain)
    write_decision(ADDRESS, time.time() - 60, result="declined", choice="no")
    info = run(server._tmux_enter_mode(None, _session(), TAG, False, scope=SCOPE))
    assert "本次未询问" not in info["note"]
    assert PHRASE in info["note"]


# A4
def test_the_record_is_named_as_the_reason_only_when_the_tab_could_have_been_asked(
        lockdir, monkeypatch):
    probe(monkeypatch, "tmux_1.8")
    write_decision(ADDRESS, time.time() - 60, result="declined", choice="no")
    b = new_bridge(monkeypatch)
    info = run(server._tmux_enter_mode(b, _session(_only_tab(b).id), TAG, False,
                                       scope=SCOPE))
    assert "本次未询问" in info["note"]


# B5
def test_the_ask_prompt_states_both_windows_instead_of_a_blanket_24_hours():
    gate = server._tmux_host_gate("tmux 1.8")
    line = server._tmux_gate_ask_lines("web-1", gate, 60)[2]
    assert "本次选择会记住 24 小时" not in line
    assert "明确拒绝" in line and "无人应答" in line
    assert "明确拒绝记 24 小时" in line
    assert "无人应答或失败只记 30 分钟" in line


# B6
def test_the_ask_prompt_windows_follow_the_ttl_environment(monkeypatch):
    monkeypatch.setenv("TERMIUS_TMUX_RETRY_TTL", "120")
    gate = server._tmux_host_gate("tmux 1.8")
    line = server._tmux_gate_ask_lines("web-1", gate, 60)[2]
    assert "2 分钟" in line
    assert "30 分钟" not in line