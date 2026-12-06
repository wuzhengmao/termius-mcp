"""close_tab / close_all / run_on_host(close_after): ownership is the gate and closing
forgets the tab's per-session state so a later connect starts clean."""
import json

import pytest

import server
from conftest import FakeBridge, FakeTerm, foreign_claim, run
from test_connect import HOSTS, ConnectBridge, _fast_sleep

TAB = "aaaa1111-0000-0000-0000-000000000001"


def owned(monkeypatch, lockdir, host_local_id=None):
    term = FakeTerm(TAB, name="web-1", protocol="ssh", prompt="u@h $")
    if host_local_id is not None:
        term.host_local_id = host_local_id
    bridge = FakeBridge([term])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    server._mark_opened(TAB)
    return bridge, term


def test_close_tab_closes_an_owned_tab_and_forgets_its_state(monkeypatch, lockdir):
    bridge, term = owned(monkeypatch, lockdir)
    server._write_claim(term.id)
    server._mark_dirty(term.id, "test")
    out = run(server.close_tab(TAB))
    assert "closed tab" in out
    assert term.id not in bridge.terms and bridge.closed == [term.id]
    assert server._read_opened(term.id) is None
    assert server._read_claim(term.id) is None
    assert server._dirty_reason(term.id) is None
    assert not server._opened_path(term.id).exists()


def test_closing_the_same_tab_twice_is_an_explicit_error(monkeypatch, lockdir):
    bridge, term = owned(monkeypatch, lockdir)
    other = FakeTerm("bbbb2222-0000-0000-0000-000000000002", name="web-2",
                     protocol="ssh")
    bridge.terms[other.id] = other
    run(server.close_tab(TAB))
    with pytest.raises(RuntimeError, match="matches no session"):
        run(server.close_tab(TAB))


def test_a_session_that_does_not_exist_is_refused(monkeypatch, lockdir):
    bridge, _ = owned(monkeypatch, lockdir)
    with pytest.raises(RuntimeError, match="matches no session"):
        run(server.close_tab("no-such-tab"))


def test_a_tab_this_session_did_not_open_is_never_closed(monkeypatch, lockdir):
    term = FakeTerm(TAB, name="web-1", protocol="ssh")
    bridge = FakeBridge([term])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    with pytest.raises(RuntimeError, match="was not opened by this session"):
        run(server.close_tab(TAB))
    assert term.id in bridge.terms


def test_a_tab_opened_by_another_session_is_never_closed(monkeypatch, lockdir):
    term = FakeTerm(TAB, name="web-1", protocol="ssh")
    bridge = FakeBridge([term])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    server._opened_path(TAB).write_text(json.dumps({"token": "someone-else",
                                                    "session": "other", "pid": 1}))
    with pytest.raises(RuntimeError, match="was not opened by this session"):
        run(server.close_tab(TAB))
    assert term.id in bridge.terms


def test_an_owned_tab_claimed_by_another_session_is_not_pulled_away(monkeypatch, lockdir):
    bridge, term = owned(monkeypatch, lockdir)
    foreign_claim(term.id)
    with pytest.raises(RuntimeError, match="claimed by session runtime-other"):
        run(server.close_tab(TAB))
    assert term.id in bridge.terms


def test_close_tab_accepts_the_hash_local_id_form(monkeypatch, lockdir):
    bridge, term = owned(monkeypatch, lockdir, host_local_id=142)
    out = run(server.close_tab("#142"))
    assert "closed tab" in out
    assert term.id not in bridge.terms


def test_close_all_closes_only_this_sessions_tabs(monkeypatch, lockdir):
    a = FakeTerm(TAB, name="web-1", protocol="ssh")
    b = FakeTerm("bbbb2222-0000-0000-0000-000000000002", name="web-2", protocol="ssh")
    user = FakeTerm("cccc3333-0000-0000-0000-000000000003", name="Local Terminal",
                    protocol="local")
    bridge = FakeBridge([a, b, user])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    server._mark_opened(a.id)
    server._mark_opened(b.id)
    out = run(server.close_all())
    assert out.startswith("closed 2 tab(s)")
    assert sorted(bridge.closed) == sorted([a.id, b.id])
    assert user.id in bridge.terms                 # the user's tab is untouched
    assert server._read_opened(a.id) is None and server._read_opened(b.id) is None


def test_close_all_with_no_owned_tabs_returns_zero(monkeypatch, lockdir):
    user = FakeTerm(TAB, name="Local Terminal", protocol="local")
    bridge = FakeBridge([user])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    out = run(server.close_all())
    assert out.startswith("closed 0 tab(s)")
    assert user.id in bridge.terms


def test_close_all_refuses_multiple_windows(monkeypatch, lockdir):
    term = FakeTerm(TAB, name="web-1", protocol="ssh")
    bridge = FakeBridge([term], windows=2)
    monkeypatch.setattr(server, "Page", lambda: bridge)
    server._mark_opened(TAB)
    with pytest.raises(RuntimeError, match="2 Termius main windows"):
        run(server.close_all())
    assert term.id in bridge.terms


def _connect_bridge(monkeypatch, lockdir):
    term = FakeTerm(TAB, name="seed", protocol="ssh", prompt="u@h $")
    b = ConnectBridge([term], HOSTS, term_outputs={"echo hi": ["hi"]})
    monkeypatch.setattr(server, "Page", lambda: b)
    monkeypatch.setattr(server.asyncio, "sleep", _fast_sleep)
    return b, term


def test_close_after_closes_a_tab_this_call_opened(monkeypatch, lockdir):
    b, seed = _connect_bridge(monkeypatch, lockdir)
    opened_before = set(b.terms)
    out = run(server.run_on_host("web-1", "echo hi", close_after=True, timeout=5))
    assert "closed 1 tab(s) newly opened by this call" in out
    new = set(b.terms) - opened_before
    assert new == set()                            # the tab the call opened is gone
    assert len(b.terms) == 1                       # only the seed tab remains
    assert b.closed and server._read_opened(b.closed[0]) is None


def test_close_after_does_not_close_a_reused_tab(monkeypatch, lockdir):
    b, seed = _connect_bridge(monkeypatch, lockdir)
    run(server.connect_host("web-1", probe=False, wait=10))
    assert len(b.terms) == 2
    reused = next(t for t in b.terms.values() if t.name == "web-1")
    out = run(server.run_on_host("web-1", "echo hi", close_after=True, timeout=5))
    assert "reused tab left open" in out
    assert reused.id in b.terms and len(b.terms) == 2
    assert b.closed == []