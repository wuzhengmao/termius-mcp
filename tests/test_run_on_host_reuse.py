"""run_on_host tab selection: never type into a busy tab, wait for a cold shell, and
reuse this session's own tab on repeat calls."""
import pytest

import server
from conftest import FakeTerm, run
from test_connect import ConnectBridge, _fast_sleep

USER_TAB = "81c89ada-0000-0000-0000-000000000001"
HOST_ID = 142
ADDRESS = "192.0.2.10"


def hosts():
    return [{"local_id": HOST_ID, "label": None, "address": ADDRESS}]


def user_term(busy=True):
    """The human's tab: same saved host, but no .opened marker of ours."""
    t = FakeTerm(USER_TAB, name=ADDRESS, protocol="ssh", prompt="root@debian1:~#")
    t.busy = busy
    t.host_local_id = HOST_ID
    return t


def make_bridge(monkeypatch, terms, outputs, cls=ConnectBridge):
    b = cls(terms, hosts(), term_outputs=outputs)
    monkeypatch.setattr(server, "Page", lambda: b)
    monkeypatch.setattr(server.asyncio, "sleep", _fast_sleep)
    monkeypatch.delenv("TERMIUS_CONNECT_ALLOW", raising=False)
    return b


def own_tabs(b, user):
    return [t for t in b.terms.values() if t is not user]


def test_run_on_host_never_uses_a_busy_user_tab(monkeypatch, lockdir):
    user = user_term(busy=True)
    b = make_bridge(monkeypatch, [user], {"echo ok1 $(hostname)": ["ok1 debian1"]})
    out = run(server.run_on_host([ADDRESS], "echo ok1 $(hostname)", timeout=5))
    assert "1 host(s), 1 ok, 0 failed" in out and "ok1 debian1" in out
    assert user.sent == []                              # not one byte to the human's tab
    own = own_tabs(b, user)
    assert len(own) == 1 and own[0].ran == ["echo ok1 $(hostname)"]


def test_repeated_run_on_host_calls_reuse_one_tab(monkeypatch, lockdir):
    user = user_term(busy=True)
    outputs = {f"echo ok{i} $(hostname)": [f"ok{i} debian1"] for i in (1, 2, 3)}
    b = make_bridge(monkeypatch, [user], outputs)
    for i in (1, 2, 3):
        out = run(server.run_on_host([ADDRESS], f"echo ok{i} $(hostname)", timeout=5))
        assert f"ok{i} debian1" in out and "1 ok, 0 failed" in out
    assert user.sent == []
    assert len(own_tabs(b, user)) == 1                  # one tab, reused twice
    assert b.connect_calls == [ADDRESS]                 # opened exactly once


class SlowPromptBridge(ConnectBridge):
    """A new tab reports connected before its shell has drawn a prompt."""

    def _connectHost(self, ref, dry_run):
        before = set(self.terms)
        out = super()._connectHost(ref, dry_run)
        if not dry_run:
            for tid, t in self.terms.items():
                if tid in before:
                    continue
                t.busy = True
                n = {"i": 0}

                def warm(term, n=n):
                    n["i"] += 1
                    if n["i"] >= 3:
                        term.busy = False
                        term.on_read = None
                t.on_read = warm
        return out


def test_a_cold_tab_waits_for_its_prompt_on_the_first_call(monkeypatch, lockdir):
    user = user_term(busy=True)
    b = make_bridge(monkeypatch, [user], {"echo cold $(hostname)": ["cold debian1"]},
                    cls=SlowPromptBridge)
    out = run(server.run_on_host([ADDRESS], "echo cold $(hostname)", timeout=5))
    assert "1 ok, 0 failed" in out and "cold debian1" in out
    assert len(own_tabs(b, user)) == 1
    assert b.connect_calls == [ADDRESS]


class NeverPromptBridge(ConnectBridge):
    """A new tab whose foreground never returns to a prompt."""

    def _connectHost(self, ref, dry_run):
        before = set(self.terms)
        out = super()._connectHost(ref, dry_run)
        if not dry_run:
            for tid, t in self.terms.items():
                if tid not in before:
                    t.busy = True
        return out


def test_a_busy_own_tab_is_refused_and_no_tab_piles_up(monkeypatch, lockdir):
    user = user_term(busy=True)
    b = make_bridge(monkeypatch, [user], {"echo first": ["first"], "echo second": ["second"]})
    run(server.run_on_host([ADDRESS], "echo first", timeout=5))
    own = own_tabs(b, user)
    assert len(own) == 1
    own[0].busy = True                                  # a program now owns the tab
    monkeypatch.setattr(server, "REUSED_PROMPT_WAIT", 0)
    out = run(server.run_on_host([ADDRESS], "echo second", timeout=5))
    assert "0 ok, 1 failed" in out and "not at a shell prompt" in out
    assert own[0].ran == ["echo first"]                 # nothing new was typed
    assert len(own_tabs(b, user)) == 1                  # and no new tab was opened


def test_a_tab_that_never_prompts_is_reused_not_duplicated(monkeypatch, lockdir):
    user = user_term(busy=True)
    b = make_bridge(monkeypatch, [user], {}, cls=NeverPromptBridge)
    monkeypatch.setattr(server, "NEW_PROMPT_WAIT_MAX", 0)
    monkeypatch.setattr(server, "REUSED_PROMPT_WAIT", 0)
    first = run(server.run_on_host([ADDRESS], "echo x", timeout=5))
    second = run(server.run_on_host([ADDRESS], "echo y", timeout=5))
    assert "0 ok, 1 failed" in first and "did not reach a prompt" in first
    assert "0 ok, 1 failed" in second and "not at a shell prompt" in second
    assert len(own_tabs(b, user)) == 1                  # the failed tab is reused
    assert b.connect_calls == [ADDRESS]


def test_run_command_still_refuses_a_busy_tab_without_suggesting_ctrl_c(monkeypatch, lockdir):
    user = user_term(busy=True)
    b = make_bridge(monkeypatch, [user], {})
    run(server.claim_terminal(ADDRESS))
    with pytest.raises(RuntimeError) as e:
        run(server.run_command("echo nope", ADDRESS, timeout=5))
    msg = str(e.value)
    assert "not at a shell prompt" in msg and "not usable right now" in msg
    assert "ctrl-c" not in msg and "ctrl-u" not in msg
    assert user.sent == []