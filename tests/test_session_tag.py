"""session_tag isolation: two tags never see or close each other's tabs, untagged
callers get one-shot temporary tabs or an explicit refusal, and unsafe tags are
sanitised before they reach a path or a title."""
import asyncio

import pytest

import server
from conftest import FakeBridge, FakeTerm, run
from test_connect import HOSTS, ConnectBridge, _fast_sleep

NO_DEFAULT_SESSION_TAG = True

USER = "31540e8f-b549-4ab2-b9ae-340fc629beef"
LOCAL = "Local Terminal"


def make(monkeypatch, lockdir):
    user = FakeTerm(USER, name=LOCAL, protocol="local", prompt="C:\\Users\\user>")
    user.lines = ["C:\\Users\\user> echo user-owned"]
    bridge = FakeBridge([user])
    # FakeTerm models POSIX shells; the fake's new local tabs are PowerShell by
    # default. Make them POSIX so these tag tests exercise execution, not the fake's
    # PowerShell parser (the real server handles PowerShell separately).
    orig_open = bridge._openLocalTab

    def posix_open():
        res = orig_open()
        t = bridge.terms[res["id"]]
        t.prompt = "me@box $"
        t.lines = ["me@box $ "]
        server._write_shell(t.id, {"kind": "posix", "family": "sh", "version": "test",
                                   "at": 0, "evidence": "(test)"})
        return res

    bridge._openLocalTab = posix_open
    monkeypatch.setattr(server, "Page", lambda: bridge)
    return bridge, user


def new_tabs(bridge, before):
    return [t for tid, t in bridge.terms.items() if tid not in before]


def _tagged(bridge, user, tag):
    return next(t for t in new_tabs(bridge, {user.id})
                if (server._read_opened(t.id) or {}).get("tag") == tag)


def test_two_tags_get_different_tabs_and_cannot_see_each_other(monkeypatch, lockdir):
    bridge, user = make(monkeypatch, lockdir)
    run(server.open_local_tab(session_tag="alpha"))
    run(server.open_local_tab(session_tag="beta"))
    tabs = new_tabs(bridge, {user.id})
    assert len(tabs) == 2
    a, b = _tagged(bridge, user, "alpha"), _tagged(bridge, user, "beta")
    assert a.id != b.id

    out_a = run(server.list_terminal_sessions(session_tag="alpha"))
    out_b = run(server.list_terminal_sessions(session_tag="beta"))
    assert a.id[:8] in out_a and b.id[:8] not in out_a
    assert b.id[:8] in out_b and a.id[:8] not in out_b
    assert "user tab" in out_a and "user tab" in out_b
    assert user.id[:8] in out_a and user.id[:8] in out_b


def test_a_tag_cannot_close_read_or_claim_another_tags_tab(monkeypatch, lockdir):
    bridge, user = make(monkeypatch, lockdir)
    run(server.open_local_tab(session_tag="alpha"))
    run(server.open_local_tab(session_tag="beta"))
    b = _tagged(bridge, user, "beta")
    with pytest.raises(RuntimeError):
        run(server.close_tab(b.id[:8], session_tag="alpha"))
    with pytest.raises(RuntimeError):
        run(server.read_terminal(b.id[:8], session_tag="alpha"))
    with pytest.raises(RuntimeError):
        run(server.claim_terminal(b.id[:8], session_tag="alpha"))
    with pytest.raises(RuntimeError):
        run(server.rename_tab(b.id[:8], "stolen", session_tag="alpha"))
    assert b.id in bridge.terms and bridge.titles.get(b.id) != "stolen"
    assert (server._read_opened(b.id) or {}).get("tag") == "beta"


def test_close_all_only_closes_the_callers_tag(monkeypatch, lockdir):
    bridge, user = make(monkeypatch, lockdir)
    run(server.open_local_tab(session_tag="alpha"))
    run(server.open_local_tab(session_tag="beta"))
    a, b = _tagged(bridge, user, "alpha"), _tagged(bridge, user, "beta")
    out = run(server.close_all(session_tag="alpha"))
    assert out.startswith("closed 1 tab(s)")
    assert a.id not in bridge.terms
    assert b.id in bridge.terms and user.id in bridge.terms
    assert (server._read_opened(b.id) or {}).get("tag") == "beta"


def test_untagged_run_command_uses_and_closes_a_temporary_tab(monkeypatch, lockdir):
    bridge, user = make(monkeypatch, lockdir)
    before = set(bridge.terms)
    out = run(server.run_command("echo hi"))
    assert "exit=0" in out
    assert set(bridge.terms) == before
    assert user.id in bridge.terms


def test_tagged_run_command_new_then_reuses_the_tags_tab(monkeypatch, lockdir):
    bridge, user = make(monkeypatch, lockdir)
    assert "exit=0" in run(server.run_command("echo hi", session_tag="alpha"))
    first = _tagged(bridge, user, "alpha")
    assert "exit=0" in run(server.run_command("echo hi", session_tag="alpha"))
    tabs = new_tabs(bridge, {user.id})
    assert len(tabs) == 1 and tabs[0].id == first.id
    assert user.id in bridge.terms and server._read_opened(user.id) is None


def test_untagged_open_claim_and_close_all_are_refused_with_session_tag(monkeypatch,
                                                                       lockdir):
    make(monkeypatch, lockdir)
    with pytest.raises(RuntimeError, match="session_tag"):
        run(server.open_local_tab())
    with pytest.raises(RuntimeError, match="session_tag"):
        run(server.claim_terminal(LOCAL))
    with pytest.raises(RuntimeError, match="session_tag"):
        run(server.close_all())
    with pytest.raises(RuntimeError, match="session_tag"):
        run(server.read_terminal(LOCAL))
    with pytest.raises(RuntimeError, match="session_tag"):
        run(server.release_terminal(LOCAL))


def test_untagged_list_shows_only_user_tabs_and_says_why(monkeypatch, lockdir):
    bridge, user = make(monkeypatch, lockdir)
    run(server.open_local_tab(session_tag="alpha"))
    out = run(server.list_terminal_sessions())
    assert user.id[:8] in out and "user tab" in out
    assert "opened by agent" not in out
    assert "未传 session_tag" in out


def test_a_temporary_tab_that_cannot_be_closed_is_reported_not_forced(monkeypatch,
                                                                      lockdir):
    bridge, user = make(monkeypatch, lockdir)
    orig_close = bridge._closeTab

    def refuse(tid):
        raise RuntimeError("terminal will not close")

    bridge._closeTab = refuse
    out = run(server.run_command("echo hi"))
    assert "未能关闭" in out and "terminal will not close" in out
    temp = next(t for t in bridge.terms.values() if t.id != user.id)
    opened = server._read_opened(temp.id)
    assert opened and opened.get("tag") is None and opened.get("temp")
    assert "-tmp-" in (opened.get("title") or "")
    bridge._closeTab = orig_close


def test_illegal_tags_are_sanitised_before_paths_titles_or_claims(monkeypatch, lockdir):
    for name in ("TERMIUS_CLIENT", "CLAUDECODE", "CLAUDE_CODE_SESSION_ID",
                 "DSH_SESSION_ID"):
        monkeypatch.delenv(name, raising=False)
    assert server._sanitize_session_tag("../../etc") == "etc"
    assert server._sanitize_session_tag("a b") == "a-b"
    assert server._sanitize_session_tag("只有中文") is None
    assert server._sanitize_session_tag("x" * 40) == "x" * 32

    bridge, user = make(monkeypatch, lockdir)
    run(server.open_local_tab(session_tag="../../etc"))
    tab = _tagged(bridge, user, "etc")
    opened = server._read_opened(tab.id) or {}
    assert ".." not in (opened.get("title") or "")
    assert "etc" in (opened.get("title") or "")
    assert all(".." not in p.name for p in lockdir.iterdir())
    with pytest.raises(RuntimeError, match="session_tag"):
        run(server.open_local_tab(session_tag="只有中文"))


def test_legacy_state_files_without_a_tag_do_not_crash(monkeypatch, lockdir):
    bridge, user = make(monkeypatch, lockdir)
    import json
    server._opened_path(user.id).write_text(json.dumps(
        {"token": "old-token", "session": "old", "pid": 1}))
    server._claim_path(user.id).write_text(json.dumps(
        {"token": "old-token", "session": "old", "pid": 1}))
    out = run(server.list_terminal_sessions(session_tag="alpha"))
    assert "Traceback" not in out
    assert run(server.close_all(session_tag="alpha")).startswith("closed 0 tab(s)")
    assert user.id in bridge.terms


def test_same_tag_calls_are_serialised(monkeypatch, lockdir):
    make(monkeypatch, lockdir)

    async def hold():
        async with server._tag_lock("same"):
            await asyncio.sleep(0.6)

    async def use():
        await asyncio.sleep(0.05)
        return await server.open_local_tab(session_tag="same")

    async def both():
        return await asyncio.gather(hold(), use(), return_exceptions=True)

    results = asyncio.run(both())
    assert isinstance(results[1], RuntimeError)
    assert "busy" in str(results[1])


def test_two_concurrent_opens_of_one_tag_do_not_make_two_tabs(monkeypatch, lockdir):
    bridge, user = make(monkeypatch, lockdir)

    async def both():
        return await asyncio.gather(
            server.open_local_tab(session_tag="same"),
            server.open_local_tab(session_tag="same"),
        )

    asyncio.run(both())
    tabs = new_tabs(bridge, {user.id})
    assert len(tabs) == 1
    assert (server._read_opened(tabs[0].id) or {}).get("tag") == "same"

def test_untagged_run_on_host_closes_every_temporary_connection(monkeypatch, lockdir):
    seed = FakeTerm("dddd4444-0000-0000-0000-000000000004", name="seed", protocol="ssh")
    bridge = ConnectBridge([seed], HOSTS, term_outputs={"uptime": ["up 7 days"]})
    monkeypatch.setattr(server, "Page", lambda: bridge)
    monkeypatch.setattr(server.asyncio, "sleep", _fast_sleep)
    out = run(server.run_on_host("web-1", "uptime", timeout=5))
    assert "1 host(s), 1 ok, 0 failed" in out and "up 7 days" in out
    assert "临时 tab" in out
    assert [t for t in bridge.terms.values() if t.name == "web-1"] == []


def test_untagged_put_file_closes_the_temporary_connection(monkeypatch, lockdir, tmp_path):
    seed = FakeTerm("dddd4444-0000-0000-0000-000000000004", name="seed", protocol="ssh")
    bridge = ConnectBridge([seed], HOSTS)
    monkeypatch.setattr(server, "Page", lambda: bridge)
    monkeypatch.setattr(server.asyncio, "sleep", _fast_sleep)
    remote = tmp_path / "payload.txt"
    out = run(server.put_file(str(remote), content="hello", host="web-1", timeout=5))
    assert remote.read_text() == "hello"
    assert "wrote 5 bytes" in out
    assert [t for t in bridge.terms.values() if t.name == "web-1"] == []


def test_untagged_run_script_closes_the_temporary_connection(monkeypatch, lockdir):
    seed = FakeTerm("dddd4444-0000-0000-0000-000000000004", name="seed", protocol="ssh")
    bridge = ConnectBridge([seed], HOSTS)
    monkeypatch.setattr(server, "Page", lambda: bridge)
    monkeypatch.setattr(server.asyncio, "sleep", _fast_sleep)

    async def fake_exec(p, s, command, timeout, sudo=False, **kwargs):
        return {"status": "done", "rc": 0, "body": ["ok"]}

    async def fake_put(p, s, data, remote, timeout):
        return "unused"

    monkeypatch.setattr(server, "_exec", fake_exec)
    monkeypatch.setattr(server, "_put_bytes", fake_put)
    out = run(server.run_script("echo hi\n", host="web-1", timeout=5))
    assert "exit=0" in out and "ok" in out
    assert [t for t in bridge.terms.values() if t.name == "web-1"] == []
