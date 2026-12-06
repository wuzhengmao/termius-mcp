"""Client identity is (client prefix, session_tag), not just session_tag.

These tests switch the process's client prefix between calls to model two MCP
processes sharing one Termius instance. A tab belongs only to the exact pair that
opened it; a legacy .opened record without a client field belongs to nobody.
"""
import asyncio
import json

import pytest

import server
from conftest import FakeTerm, run
from test_connect import HOSTS, ConnectBridge, _fast_sleep
from test_session_tag import LOCAL, make, new_tabs

NO_DEFAULT_SESSION_TAG = True

ENV_KEYS = ("TERMIUS_CLIENT", "CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "DSH_SESSION_ID")


def set_prefix(monkeypatch, prefix):
    for name in ENV_KEYS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TERMIUS_CLIENT", prefix)
    assert server._client_prefix() == prefix


def use_agent_fallback(monkeypatch):
    for name in ENV_KEYS:
        monkeypatch.delenv(name, raising=False)
    assert server._client_prefix() == "agent"


def tab_for(bridge, user, client, tag):
    return next(t for t in new_tabs(bridge, {user.id})
                if (server._read_opened(t.id) or {}).get("tag") == tag
                and (server._read_opened(t.id) or {}).get("client") == client)


def test_same_tag_different_prefix_is_fully_isolated(monkeypatch, lockdir):
    bridge, user = make(monkeypatch, lockdir)
    set_prefix(monkeypatch, "dsh")
    run(server.open_local_tab(session_tag="duptest"))
    a = tab_for(bridge, user, "dsh", "duptest")
    assert (server._read_opened(a.id) or {}).get("client") == "dsh"
    assert bridge.titles[a.id] == "dsh-duptest"

    set_prefix(monkeypatch, "cc")
    listed = run(server.list_terminal_sessions(session_tag="duptest"))
    assert a.id[:8] not in listed
    with pytest.raises(RuntimeError):
        run(server.close_tab(a.id[:8], session_tag="duptest"))
    with pytest.raises(RuntimeError):
        run(server.claim_terminal(a.id[:8], session_tag="duptest"))
    with pytest.raises(RuntimeError):
        run(server.read_terminal(a.id[:8], session_tag="duptest"))
    with pytest.raises(RuntimeError):
        run(server.rename_tab(a.id[:8], "stolen", session_tag="duptest"))
    assert a.id in bridge.terms and bridge.titles.get(a.id) != "stolen"

    # B does not reuse A's tab: same tag, different prefix makes a new one.
    run(server.open_local_tab(session_tag="duptest"))
    b = tab_for(bridge, user, "cc", "duptest")
    assert b.id != a.id
    assert bridge.titles[b.id] == "cc-duptest"
    assert len(new_tabs(bridge, {user.id})) == 2

    # A later command in B's session must land in B's tab, not A's.
    run(server.run_command("echo hi", session_tag="duptest"))
    assert a.id in bridge.terms and b.id in bridge.terms
    assert len(new_tabs(bridge, {user.id})) == 2

    set_prefix(monkeypatch, "dsh")
    listed = run(server.list_terminal_sessions(session_tag="duptest"))
    assert a.id[:8] in listed and b.id[:8] not in listed


def test_close_all_is_scoped_by_prefix_and_tag(monkeypatch, lockdir):
    bridge, user = make(monkeypatch, lockdir)
    set_prefix(monkeypatch, "dsh")
    run(server.open_local_tab(session_tag="duptest"))
    a = tab_for(bridge, user, "dsh", "duptest")

    set_prefix(monkeypatch, "cc")
    run(server.open_local_tab(session_tag="duptest"))
    b = tab_for(bridge, user, "cc", "duptest")
    run(server.open_local_tab(session_tag="other"))
    c = tab_for(bridge, user, "cc", "other")

    set_prefix(monkeypatch, "dsh")
    out = run(server.close_all(session_tag="duptest"))
    assert out.startswith("closed 1 tab(s)")
    assert a.id not in bridge.terms
    assert b.id in bridge.terms and c.id in bridge.terms and user.id in bridge.terms

    set_prefix(monkeypatch, "cc")
    out = run(server.close_all(session_tag="duptest"))
    assert out.startswith("closed 1 tab(s)")
    assert b.id not in bridge.terms
    assert c.id in bridge.terms and user.id in bridge.terms


def test_opened_without_client_is_ownerless_for_every_prefix(monkeypatch, lockdir):
    bridge, user = make(monkeypatch, lockdir)
    legacy = FakeTerm("eeee5555-0000-0000-0000-000000000005", name="legacy",
                      protocol="local", prompt="me@box $")
    bridge.terms[legacy.id] = legacy
    server._write_shell(legacy.id, {"kind": "posix", "family": "sh", "version": "old",
                                    "at": 0, "evidence": "(legacy)"})
    server._opened_path(legacy.id).write_text(json.dumps(
        {"tag": "same", "title": "dsh-same", "token": "old", "session": "old",
         "pid": 1}))

    for prefix in ("dsh", "cc", "agent"):
        if prefix == "agent":
            use_agent_fallback(monkeypatch)
        else:
            set_prefix(monkeypatch, prefix)
        listed = run(server.list_terminal_sessions(session_tag="same"))
        assert legacy.id[:8] not in listed
        with pytest.raises(RuntimeError):
            run(server.close_tab(legacy.id[:8], session_tag="same"))
        with pytest.raises(RuntimeError):
            run(server.claim_terminal(legacy.id[:8], session_tag="same"))
        with pytest.raises(RuntimeError):
            run(server.read_terminal(legacy.id[:8], session_tag="same"))
        assert run(server.close_all(session_tag="same")).startswith("closed 0 tab(s)")
        assert legacy.id in bridge.terms


def test_legacy_opened_without_client_is_not_reused(monkeypatch, lockdir):
    bridge, user = make(monkeypatch, lockdir)
    legacy = FakeTerm("eeee6666-0000-0000-0000-000000000006", name="legacy",
                      protocol="local", prompt="me@box $")
    bridge.terms[legacy.id] = legacy
    server._write_shell(legacy.id, {"kind": "posix", "family": "sh", "version": "old",
                                    "at": 0, "evidence": "(legacy)"})
    server._opened_path(legacy.id).write_text(json.dumps(
        {"tag": "same", "title": "dsh-same", "token": "old", "session": "old",
         "pid": 1}))

    set_prefix(monkeypatch, "dsh")
    run(server.open_local_tab(session_tag="same"))
    fresh = tab_for(bridge, user, "dsh", "same")
    assert fresh.id != legacy.id
    assert bridge.titles[fresh.id] == "dsh-same"
    assert legacy.id in bridge.terms


def test_same_prefix_same_tag_still_reuses(monkeypatch, lockdir):
    bridge, user = make(monkeypatch, lockdir)
    set_prefix(monkeypatch, "cc")
    run(server.open_local_tab(session_tag="duptest"))
    a = tab_for(bridge, user, "cc", "duptest")
    run(server.open_local_tab(session_tag="duptest"))
    b = tab_for(bridge, user, "cc", "duptest")
    assert a.id == b.id
    assert len(new_tabs(bridge, {user.id})) == 1
    assert bridge.titles[a.id] == "cc-duptest"
    assert run(server.close_all(session_tag="duptest")).startswith("closed 1 tab(s)")


def test_agent_fallback_is_a_first_class_identity(monkeypatch, lockdir):
    bridge, user = make(monkeypatch, lockdir)
    use_agent_fallback(monkeypatch)
    run(server.open_local_tab(session_tag="duptest"))
    a = tab_for(bridge, user, "agent", "duptest")
    assert bridge.titles[a.id] == "agent-duptest"
    run(server.open_local_tab(session_tag="duptest"))
    assert tab_for(bridge, user, "agent", "duptest").id == a.id

    set_prefix(monkeypatch, "cc")
    assert a.id[:8] not in run(server.list_terminal_sessions(session_tag="duptest"))
    run(server.open_local_tab(session_tag="duptest"))
    b = tab_for(bridge, user, "cc", "duptest")
    assert b.id != a.id

    use_agent_fallback(monkeypatch)
    assert run(server.close_all(session_tag="duptest")).startswith("closed 1 tab(s)")
    assert a.id not in bridge.terms and b.id in bridge.terms


def test_claims_are_scoped_by_client_prefix(monkeypatch, lockdir):
    bridge, user = make(monkeypatch, lockdir)
    set_prefix(monkeypatch, "dsh")
    run(server.claim_terminal(LOCAL, session_tag="shared"))
    claim = server._read_claim(user.id)
    assert claim and claim.get("client") == "dsh" and claim.get("tag") == "shared"

    set_prefix(monkeypatch, "cc")
    with pytest.raises(RuntimeError):
        run(server.claim_terminal(LOCAL, session_tag="shared"))
    with pytest.raises(RuntimeError):
        run(server.release_terminal(LOCAL, session_tag="shared"))
    with pytest.raises(RuntimeError):
        run(server.run_command("echo hi", LOCAL, session_tag="shared"))
    assert server._read_claim(user.id) is not None

    set_prefix(monkeypatch, "dsh")
    assert "released" in run(server.release_terminal(LOCAL, session_tag="shared"))
    assert server._read_claim(user.id) is None


def all_tab_for(bridge, client, tag):
    return next(t for t in bridge.terms.values()
                if (server._read_opened(t.id) or {}).get("tag") == tag
                and (server._read_opened(t.id) or {}).get("client") == client)


def test_remote_tabs_are_isolated_by_prefix_and_tag(monkeypatch, lockdir):
    seed = FakeTerm("dddd4444-0000-0000-0000-000000000004", name="seed", protocol="ssh")
    bridge = ConnectBridge([seed], HOSTS, term_outputs={"uptime": ["up 7 days"]})
    monkeypatch.setattr(server, "Page", lambda: bridge)
    monkeypatch.setattr(server.asyncio, "sleep", _fast_sleep)

    set_prefix(monkeypatch, "dsh")
    run(server.run_on_host("web-1", "uptime", timeout=5, session_tag="duptest"))
    a = all_tab_for(bridge, "dsh", "duptest")

    set_prefix(monkeypatch, "cc")
    run(server.run_on_host("web-1", "uptime", timeout=5, session_tag="duptest"))
    b = all_tab_for(bridge, "cc", "duptest")
    assert a.id != b.id
    assert len([t for t in bridge.terms.values() if t.name == "web-1"]) == 2

    set_prefix(monkeypatch, "dsh")
    assert run(server.close_all(session_tag="duptest")).startswith("closed 1 tab(s)")
    assert a.id not in bridge.terms and b.id in bridge.terms


def test_identity_locks_do_not_block_a_different_prefix(monkeypatch, lockdir):
    bridge, user = make(monkeypatch, lockdir)

    async def scenario():
        set_prefix(monkeypatch, "dsh")
        async with server._tag_lock("same"):
            await asyncio.sleep(0.4)
            set_prefix(monkeypatch, "cc")
            return await server.open_local_tab(session_tag="same")

    run(scenario())
    tab = tab_for(bridge, user, "cc", "same")
    assert tab.id in bridge.terms


def test_prefix_with_path_characters_is_sanitized(monkeypatch, lockdir):
    for name in ENV_KEYS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TERMIUS_CLIENT", "../../dsh")
    assert server._client_prefix() == "dsh"
    bridge, user = make(monkeypatch, lockdir)
    run(server.open_local_tab(session_tag="duptest"))
    tab = tab_for(bridge, user, "dsh", "duptest")
    opened = server._read_opened(tab.id) or {}
    assert opened.get("client") == "dsh"
    assert ".." not in (opened.get("title") or "")
    assert all(".." not in p.name for p in lockdir.iterdir())