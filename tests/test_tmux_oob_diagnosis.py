"""带外失败的诊断：提示必须同时说清哪条命令、哪类原因、原始文本、目标身份。

每一类原因至少一条用例；另有一条守长度上限与“文本提示 == 结构化原因”。全部打桩，
不连 Termius、不跑真 tmux。
"""
import pytest

import server
from conftest import run

TAB = "cccc3333-0000-0000-0000-000000000003"


class FakePage:
    """只实现 oob_exec 的假 Page：返回给定的结果，或抛出给定的异常。"""

    def __init__(self, res=None, exc=None):
        self.res = res
        self.exc = exc
        self.scripts = []

    async def oob_exec(self, tab_id, script, timeout):
        self.scripts.append(script)
        if self.exc is not None:
            raise self.exc
        return self.res


def _ssh(**extra):
    tm = {"session": "agent", "wsl": False}
    tm.update(extra)
    return {"id": TAB, "name": "web-1", "protocol": "ssh"}, tm


def _local(**extra):
    tm = {"session": "agent", "wsl": True}
    tm.update(extra)
    return {"id": TAB, "name": "Local Terminal", "protocol": "local"}, tm


# ---- ① 目标根本没有带外能力 ------------------------------------------------

def test_no_channel_names_the_command_and_the_qualifying_reason():
    s = {"id": TAB, "name": "rdp-tab", "protocol": "rdp"}
    tm = {"session": "agent"}
    with pytest.raises(server.TmuxOobUnavailable) as ei:
        run(server._tmux_oob_run_raw(None, s, tm, "tmux list-clients -t agent", 5))
    text = str(ei.value)
    assert ei.value.category == server.OOB_CAT_NO_CHANNEL
    assert "目标没有带外能力" in text
    assert "tmux list-clients" in text
    assert "协议 rdp" in text


def test_a_page_without_exec_is_the_same_category():
    s, tm = _ssh()
    with pytest.raises(server.TmuxOobUnavailable) as ei:
        run(server._tmux_oob_run_raw(object(), s, tm, "tmux list-windows", 5))
    text = str(ei.value)
    assert ei.value.category == server.OOB_CAT_NO_CHANNEL
    assert "当前 Page 没有 SSH exec 带外能力" in text
    assert "tmux list-windows" in text
    assert "SSH tab web-1 socket 默认 会话 agent" in text


def test_an_exec_channel_that_says_it_is_disabled_keeps_its_own_words():
    page = FakePage({"ok": False, "sent": False, "unavailable": True,
                     "error": "Disabled exec call in this Termius build"})
    s, tm = _ssh()
    with pytest.raises(server.TmuxOobUnavailable) as ei:
        run(server._tmux_oob_run_raw(page, s, tm, "tmux list-windows", 5))
    text = str(ei.value)
    assert ei.value.category == server.OOB_CAT_NO_CHANNEL
    assert "目标没有带外能力" in text
    assert "Disabled exec call in this Termius build" in text
    assert "tmux list-windows" in text


# ---- ② 本机找不到 tmux/sh --------------------------------------------------

def test_missing_local_tmux_has_its_own_wording(monkeypatch):
    monkeypatch.setattr(server, "_tmux_oob_argv", lambda tm, script: None)
    s, tm = _local()
    with pytest.raises(server.TmuxOobUnavailable) as ei:
        run(server._tmux_oob_run_raw(
            None, s, tm, "tmux display-message -p -t agent '#{session_id}'", 5))
    text = str(ei.value)
    assert ei.value.category == server.OOB_CAT_NO_TOOL
    assert "本机没有可用的 tmux/sh" in text
    assert "tmux display-message" in text
    assert "which(tmux)" in text
    assert "本机 WSL socket 默认 会话 agent" in text


# ---- ③ 命令发出去了但超时 --------------------------------------------------

def test_a_remote_timeout_says_how_long_and_where_it_was_stopped():
    page = FakePage({"ok": False, "sent": True, "timeout": True,
                     "error": "KCOOBRC timeout"})
    s, tm = _ssh()
    with pytest.raises(server.TmuxOobUnknown) as ei:
        run(server._tmux_oob_run_raw(
            page, s, tm, "tmux has-session -t agent", 8))
    text = str(ei.value)
    assert ei.value.category == server.OOB_CAT_TIMEOUT
    assert "命令超时" in text
    assert "等 8s 未完成" in text and "主机端看门狗已到点" in text
    assert "KCOOBRC timeout" in text
    assert "tmux has-session" in text
    assert "SSH tab web-1 socket 默认 会话 agent" in text


def test_the_watchdog_marker_also_reports_partial_output():
    page = FakePage({"ok": True, "rc": 0,
                     "out": "partial before kill\nKCOOBTIMEOUT\nKCOOBRC=124\n"})
    s, tm = _ssh()
    with pytest.raises(server.TmuxOobUnknown) as ei:
        run(server._tmux_oob_run_raw(page, s, tm, "tmux list-panes", 2))
    text = str(ei.value)
    assert ei.value.category == server.OOB_CAT_TIMEOUT
    assert "等 2s 未完成" in text and "主机端看门狗已终止命令树" in text
    assert "partial before kill" in text
    assert "tmux list-panes" in text


# ---- ④ 通道回了话但对端报错 -------------------------------------------------

def test_a_host_error_carries_the_hosts_own_words():
    raw = "no server running on /tmp/tmux-1000/default"
    page = FakePage({"ok": False, "sent": True, "error": raw})
    s, tm = _ssh()
    with pytest.raises(server.TmuxOobUnknown) as ei:
        run(server._tmux_oob_run_raw(page, s, tm,
                                     "tmux list-clients -t agent", 5))
    text = str(ei.value)
    assert ei.value.category == server.OOB_CAT_REMOTE
    assert "对端报错" in text
    assert raw in text
    assert "tmux list-clients" in text
    assert "目标 SSH tab web-1 socket 默认 会话 agent" in text


def test_a_probe_that_tmux_answers_with_an_error_is_recorded_with_the_raw_text(
        monkeypatch, lockdir):
    raw = "no server running on /tmp/tmux-1000/default"
    page = FakePage({"ok": True, "rc": 1, "out": raw})
    s, tm = _ssh()
    kind, why = run(server._tmux_oob_ready(page, s, tm))
    assert kind is None
    assert "对端报错" in why and raw in why
    assert "tmux has-session/display-message" in why
    assert "SSH tab web-1 socket 默认 会话 agent" in why
    # 同一次失败在状态里是同一份文本，结构化结果直接读它。
    assert tm["oob"]["error"] == why
    assert tm["oob"]["diag"]["category"] == server.OOB_CAT_REMOTE
    assert tm["oob"]["diag"]["raw"] == raw


# ---- ⑤ 回了话但结果解析不出来 ----------------------------------------------

def test_an_unparsable_result_carries_a_snippet():
    page = FakePage(["not", "a", "dict"])
    s, tm = _ssh()
    with pytest.raises(server.TmuxOobUnknown) as ei:
        run(server._tmux_oob_run_raw(page, s, tm, "tmux list-windows", 5))
    text = str(ei.value)
    assert ei.value.category == server.OOB_CAT_UNPARSABLE
    assert "结果无法解析" in text
    assert "not" in text and "dict" in text
    assert "tmux list-windows" in text
    assert "SSH tab web-1 socket 默认 会话 agent" in text


# ---- 长度上限 / 一致性 -----------------------------------------------------

def test_a_huge_raw_output_cannot_blow_up_the_note():
    page = FakePage({"ok": False, "sent": True,
                     "error": "E" * 5000 + "\nsecond line"})
    s, tm = _ssh()
    with pytest.raises(server.TmuxOobUnknown) as ei:
        run(server._tmux_oob_run_raw(page, s, tm,
                                     "tmux capture-pane -p -t agent", 5))
    text = str(ei.value)
    assert len(text) <= server.OOB_DIAG_LIMIT
    assert text.startswith("对端报错：tmux capture-pane")
    assert "…" in text


def test_the_note_and_the_structured_reason_are_one_text(lockdir):
    page = FakePage({"ok": False, "sent": True,
                     "error": "can't find session: agent"})
    s, tm = _ssh()
    kind, why = run(server._tmux_oob_ready(page, s, tm))
    assert kind is None and why

    bad, stored = server._tmux_oob_degraded(tm)
    assert bad is True and stored == why
    assert server._tmux_degraded_note(tm) == (
        f"(tmux 带外通道已降级为屏幕通道：{why})")
    assert server._tmux_stamp({}, tm)["degraded_reason"] == why
    assert len(stored) <= server.OOB_DIAG_LIMIT


def test_plain_exception_text_is_never_replaced_by_a_fixed_phrase():
    e = server.TmuxOobUnavailable("no channel")
    assert "no channel" in str(e)
    assert e.category == server.OOB_CAT_UNKNOWN