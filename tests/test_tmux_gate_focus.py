"""tmux 版本门控询问前，把 Termius 界面强行切到询问所在的 tab。

询问打进用户看不见的 tab 等于没问：用户可能停在另一台主机或本机另一个 pane 上。
这里只验证编排：失败静默降级、只抢一次、非询问路径不碰焦点。
真机上的实际切 tab 由 bridge.js 的 activateTab 完成，不在这套单测里。"""
import json

import pytest

import server
import test_connect
from conftest import FakeBridge, run
from test_connect import HOSTS, ConnectBridge, _fast_sleep
from test_tmux_gate_ask import (ADDRESS, TAG, AskTerm, direct, host_term, probe,
                                stub_attach)


class FocusAskTerm(AskTerm):
    """AskTerm + 记录“询问命令已键入”的时刻，用来断言切 tab 发生在询问之前。"""

    events: list | None = None

    def asked(self):
        if type(self).events is not None:
            type(self).events.append("ask")
        super().asked()


class FocusBridge(ConnectBridge):
    """ConnectBridge + 可注入的 activateTab：记录调用、可设失败、可模拟用户切走。"""

    def __init__(self, terms, hosts, events, **kwargs):
        super().__init__(terms, hosts, **kwargs)
        self.events = events
        self.focus_calls = []
        self.focus_error = None
        self.focus_result = None

    def _activateTab(self, tid):
        self.focus_calls.append(tid)
        self.events.append("focus")
        if self.focus_error:
            raise RuntimeError(self.focus_error)
        if self.focus_result is not None:
            return self.focus_result
        return {"id": tid, "path": f"/tabs/terminals/{tid}", "title": "web-1",
                "changed": True}


def make_bridge(monkeypatch):
    FocusAskTerm.answer = "n"
    FocusAskTerm.events = []
    monkeypatch.setattr(test_connect, "FakeTerm", FocusAskTerm)
    b = FocusBridge([FocusAskTerm("aaaa1111-0000-0000-0000-000000000001")],
                    HOSTS, FocusAskTerm.events,
                    term_outputs={"uptime": ["up 7 days"]})
    monkeypatch.setattr(server, "Page", lambda: b)
    monkeypatch.setattr(server.asyncio, "sleep", _fast_sleep)
    monkeypatch.delenv("TERMIUS_CONNECT_ALLOW", raising=False)
    monkeypatch.setenv("TERMIUS_TMUX", "auto")
    monkeypatch.setenv("TERMIUS_TMUX_ASK", "auto")
    monkeypatch.setattr(server, "TMUX_GATE_ASK_SECONDS", 1)
    return b


@pytest.fixture
def bridge(monkeypatch, lockdir):
    b = make_bridge(monkeypatch)
    yield b
    FocusAskTerm.events = None


def term_of(b):
    return b.terms["aaaa1111-0000-0000-0000-000000000001"]


def test_the_ask_brings_its_tab_to_the_front_first(bridge, monkeypatch):
    probe(monkeypatch, "tmux_1.8")
    term = term_of(bridge)
    result = direct(bridge, term)
    assert result is not None and result["decision"] == "no"
    # 切一次、在询问命令键入之前，且切的就是询问所在的 tab。
    assert bridge.focus_calls == [term.id]
    assert FocusAskTerm.events[:2] == ["focus", "ask"]
    assert term.ask_command != ""
    assert "未能把界面切到该 tab" not in result["text"]


def test_a_switch_failure_still_asks_and_says_so(bridge, monkeypatch):
    probe(monkeypatch, "tmux_1.8")
    bridge.focus_error = "Termius Redux store is not reachable"
    out = run(server.run_on_host("web-1", "uptime", timeout=5, session_tag=TAG))
    assert "已询问，用户选择暂不升级" in out
    assert "未能把界面切到该 tab：Termius Redux store is not reachable" in out
    assert "up 7 days" in out and "exit=0" in out
    assert host_term(bridge).ask_command != ""
    rec = json.loads(server._tmux_ask_path(ADDRESS).read_text())
    assert rec["decision"] == "no"


def test_a_switch_failure_survives_a_successful_install(bridge, monkeypatch):
    state = probe(monkeypatch, "tmux_1.8")
    stub_attach(monkeypatch, [])

    async def install(p, s, shell, tag, temp, package_path, package_url, timeout):
        state["version"] = "tmux_3.5"
        return "tmux 3.5"

    monkeypatch.setattr(server, "_install_tmux_apply", install)
    FocusAskTerm.answer = "y"
    bridge.focus_error = "tab belongs to another Termius main window"
    out = run(server.run_on_host("web-1", "uptime", timeout=5, session_tag=TAG))
    assert "已升级到 tmux 3.5，已进入 tmux 模式" in out
    assert "未能把界面切到该 tab：tab belongs to another Termius main window" in out


def test_the_user_switching_away_during_the_ask_is_not_grabbed_back(
        bridge, monkeypatch):
    probe(monkeypatch, "tmux_1.8")
    term = term_of(bridge)

    def away(self, tid, start=None):
        if self.focus_calls:            # 询问开始后，用户切到了别处
            self.active = "some-other-tab"
        return FakeBridge._read(self, tid, start)

    monkeypatch.setattr(FocusBridge, "_read", away)
    result = direct(bridge, term)
    assert result is not None and result["decision"] == "no"
    assert bridge.focus_calls == [term.id]
    assert FocusAskTerm.events.count("focus") == 1


def test_an_unknown_tab_does_not_stop_the_ask(bridge, monkeypatch):
    probe(monkeypatch, "tmux_1.8")
    term = term_of(bridge)
    bridge.focus_error = f"tab {term.id[:8]} is not open in Termius"
    result = direct(bridge, term)
    assert result is not None and result["decision"] == "no"
    assert term.ask_command != ""
    assert "未能把界面切到该 tab：tab " in result["text"]


def test_a_tab_already_in_front_is_accepted_silently(bridge, monkeypatch):
    probe(monkeypatch, "tmux_1.8")
    term = term_of(bridge)
    bridge.focus_result = {"id": term.id, "path": f"/tabs/terminals/{term.id}",
                           "title": "web-1", "changed": False}
    result = direct(bridge, term)
    assert result is not None and result["decision"] == "no"
    assert "未能把界面切到该 tab" not in result["text"]


def test_no_ask_means_no_focus_grab(bridge, monkeypatch):
    probe(monkeypatch, "tmux_1.8")
    term = term_of(bridge)
    term.busy = True
    assert direct(bridge, term) is None
    assert bridge.focus_calls == []

    monkeypatch.setenv("TERMIUS_TMUX_ASK", "off")
    out = run(server.run_on_host("web-1", "uptime", timeout=5, session_tag=TAG))
    assert host_term(bridge).ask_command == ""
    assert "up 7 days" in out
    assert bridge.focus_calls == []