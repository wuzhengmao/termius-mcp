"""open_local_tab: reuses this session's idle Local Terminal tab, opens a new one when
that tab is busy/dirty or `new_tab=true`, and never touches the user's tab."""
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


def test_two_opens_reuse_the_same_idle_tab(monkeypatch, lockdir):
    bridge, user = make(monkeypatch, lockdir)
    before = set(bridge.terms)
    first = run(server.open_local_tab())
    second = run(server.open_local_tab())
    new = new_tabs(bridge, before)
    assert len(new) == 1
    assert first.split("session='")[1].split("'")[0] == new[0].id[:8]
    assert second.split("session='")[1].split("'")[0] == new[0].id[:8]
    assert "reused existing tab" in second
    assert user.id in bridge.terms


def test_open_reuses_an_existing_idle_owned_local_tab(monkeypatch, lockdir):
    bridge, _ = make(monkeypatch, lockdir)
    before = set(bridge.terms)
    run(server.open_local_tab())
    first = new_tabs(bridge, before)[0]
    out = run(server.open_local_tab())
    new = new_tabs(bridge, before)
    assert len(new) == 1 and new[0].id == first.id
    assert "reused existing tab" in out


def test_new_tab_true_forces_a_second_tab(monkeypatch, lockdir):
    bridge, user = make(monkeypatch, lockdir)
    before = set(bridge.terms)
    run(server.open_local_tab())
    run(server.open_local_tab(new_tab=True))
    new = new_tabs(bridge, before)
    assert len(new) == 2 and len({t.id for t in new}) == 2
    assert all(server._read_opened(t.id)["token"] == server.OWNER["token"] for t in new)
    assert user.id in bridge.terms


def test_a_busy_own_tab_is_not_reused_and_not_interrupted(monkeypatch, lockdir):
    bridge, _ = make(monkeypatch, lockdir)
    before = set(bridge.terms)
    run(server.open_local_tab())
    busy = new_tabs(bridge, before)[0]
    busy.busy = True
    sent = list(busy.sent)
    monkeypatch.setattr(server, "REUSED_PROMPT_WAIT", 0.2)
    run(server.open_local_tab())
    new = new_tabs(bridge, before)
    assert len(new) == 2 and busy.id in {t.id for t in new}
    assert busy.sent == sent                       # no ctrl-c / no typing into it


def test_a_dirty_own_tab_is_not_reused(monkeypatch, lockdir):
    bridge, _ = make(monkeypatch, lockdir)
    before = set(bridge.terms)
    run(server.open_local_tab())
    dirty = new_tabs(bridge, before)[0]
    server._mark_dirty(dirty.id, "test")
    sent = list(dirty.sent)
    run(server.open_local_tab())
    assert len(new_tabs(bridge, before)) == 2
    assert dirty.sent == sent


def test_the_users_local_tab_is_never_reused(monkeypatch, lockdir):
    bridge, user = make(monkeypatch, lockdir)
    before_lines = list(user.lines)
    run(server.open_local_tab())
    out = run(server.open_local_tab())
    mine = [t for t in bridge.terms.values()
            if (server._read_opened(t.id) or {}).get("token") == server.OWNER["token"]]
    assert len(mine) == 1 and mine[0].id != user.id
    assert "reused existing tab" in out
    assert user.id in bridge.terms and user.lines == before_lines
    assert server._read_opened(user.id) is None


def test_new_tabs_get_client_titles_and_reuse_does_not_rewrite_them(monkeypatch, lockdir):
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "a53f305c-88c8-4a11-8a8b-9318fdd8511a")
    bridge, _ = make(monkeypatch, lockdir)
    before = set(bridge.terms)
    run(server.open_local_tab(session_tag="a53f305c"))
    first = new_tabs(bridge, before)[0]
    assert bridge.titles[first.id] == "cc-a53f305c"
    assert (server._read_opened(first.id) or {}).get("title") == "cc-a53f305c"
    calls = list(bridge.rename_calls)
    run(server.open_local_tab(session_tag="a53f305c"))                   # reuse: no title dispatch
    assert bridge.rename_calls == calls
    assert new_tabs(bridge, before)[0].id == first.id
    run(server.open_local_tab(new_tab=True, session_tag="a53f305c"))
    second = [t for t in new_tabs(bridge, before) if t.id != first.id][0]
    assert bridge.titles[second.id] == "cc-a53f305c-2"


def test_open_again_after_the_user_closed_the_agent_tab(monkeypatch, lockdir):
    """A tab removed from Termius by the user must not make the next open fail or be
    treated as reusable; a fresh tab is opened instead."""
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
    run(server.open_local_tab(new_tab=True))
    tabs = new_tabs(bridge, before)
    out = run(server.close_all())
    assert out.startswith("closed 2 tab(s)")
    assert all(t.id not in bridge.terms for t in tabs)
    assert user.id in bridge.terms
    assert server._read_opened(user.id) is None