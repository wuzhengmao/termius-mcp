"""open_local_tab: always a NEW Local Terminal tab, owned by this session; the user's
tab is never reused, claimed, or touched."""
import pytest

import server
from conftest import FakeBridge, FakeTerm, run

USER = "31540e8f-b549-4ab2-b9ae-340fc629beef"
SSH = "bbbb2222-0000-0000-0000-000000000002"


def make(monkeypatch, lockdir):
    user = FakeTerm(USER, name="Local Terminal", protocol="local",
                    prompt="C:\\Users\\user>")
    ssh = FakeTerm(SSH, name="web-1", protocol="ssh", prompt="u@h $")
    user.lines = ["C:\\Users\\user> echo user-owned"]
    bridge = FakeBridge([user, ssh])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    return bridge, user


def new_tabs(bridge, before):
    return [t for tid, t in bridge.terms.items() if tid not in before]


def test_open_local_tab_creates_claims_and_marks_owned(monkeypatch, lockdir):
    bridge, user = make(monkeypatch, lockdir)
    before_ids = set(bridge.terms)
    before_lines, before_sent = list(user.lines), list(user.sent)
    out = run(server.open_local_tab())
    new = new_tabs(bridge, before_ids)
    assert len(new) == 1
    tab = new[0]
    assert tab.protocol == "local" and tab.id != user.id
    assert f"session='{tab.id[:8]}'" in out and "opened as tab" in out
    assert server._read_opened(tab.id)["token"] == server.OWNER["token"]
    assert server._mine(server._read_claim(tab.id))
    # the user's tab is untouched and was never marked/claimed/closed
    assert user.id in bridge.terms
    assert user.lines == before_lines and user.sent == before_sent
    assert server._read_opened(user.id) is None
    assert server._read_claim(user.id) is None


def test_open_populates_shell_info(monkeypatch, lockdir):
    bridge, _ = make(monkeypatch, lockdir)
    before = set(bridge.terms)
    run(server.open_local_tab())
    tab = new_tabs(bridge, before)[0]
    info = run(server.shell_info(tab.id[:8]))
    assert "shell=powershell" in info


def test_two_opens_get_two_different_tabs(monkeypatch, lockdir):
    bridge, user = make(monkeypatch, lockdir)
    before = set(bridge.terms)
    run(server.open_local_tab())
    run(server.open_local_tab())
    new = new_tabs(bridge, before)
    assert len(new) == 2
    assert len({t.id for t in new}) == 2
    assert all(server._read_opened(t.id)["token"] == server.OWNER["token"] for t in new)
    assert user.id in bridge.terms


def test_open_never_reuses_an_existing_owned_local_tab(monkeypatch, lockdir):
    bridge, _ = make(monkeypatch, lockdir)
    before = set(bridge.terms)
    run(server.open_local_tab())
    first = new_tabs(bridge, before)[0]
    run(server.open_local_tab())
    new = new_tabs(bridge, before)
    assert len(new) == 2
    assert first.id in {t.id for t in new}
    assert len({t.id for t in new}) == 2


def test_open_again_after_the_user_closed_the_agent_tab(monkeypatch, lockdir):
    """A tab removed from Termius by the user must not make the next open fail or be
    treated as reusable; every call is a new tab."""
    bridge, user = make(monkeypatch, lockdir)
    before = set(bridge.terms)
    run(server.open_local_tab())
    first = new_tabs(bridge, before)[0]
    del bridge.terms[first.id]                     # user closed it in Termius
    run(server.open_local_tab())                    # must not error/reuse
    live = new_tabs(bridge, before)
    assert len(live) == 1 and live[0].id != first.id
    assert user.id in bridge.terms


def test_open_refuses_multiple_windows(monkeypatch, lockdir):
    user = FakeTerm(USER, name="Local Terminal", protocol="local")
    bridge = FakeBridge([user], windows=2)
    monkeypatch.setattr(server, "Page", lambda: bridge)
    with pytest.raises(RuntimeError, match="2 Termius main windows"):
        run(server.open_local_tab())
    assert list(bridge.terms) == [user.id]


def test_the_ui_failure_is_explicit(monkeypatch, lockdir):
    bridge, _ = make(monkeypatch, lockdir)
    monkeypatch.setattr(bridge, "_openLocalTab",
                        lambda: (_ for _ in ()).throw(RuntimeError("no new tab")))
    with pytest.raises(RuntimeError, match="no new tab"):
        run(server.open_local_tab())
    assert len(bridge.terms) == 2                 # user + ssh, nothing new


def test_open_then_close_tab(monkeypatch, lockdir):
    bridge, user = make(monkeypatch, lockdir)
    before = set(bridge.terms)
    run(server.open_local_tab())
    tab = new_tabs(bridge, before)[0]
    out = run(server.close_tab(tab.id[:8]))
    assert "closed tab" in out
    assert tab.id not in bridge.terms and user.id in bridge.terms
    assert server._read_opened(tab.id) is None


def test_close_all_closes_the_opens_and_leaves_the_user_tab(monkeypatch, lockdir):
    bridge, user = make(monkeypatch, lockdir)
    before = set(bridge.terms)
    run(server.open_local_tab())
    run(server.open_local_tab())
    tabs = new_tabs(bridge, before)
    out = run(server.close_all())
    assert out.startswith("closed 2 tab(s)")
    assert all(t.id not in bridge.terms for t in tabs)
    assert user.id in bridge.terms
    assert server._read_opened(user.id) is None