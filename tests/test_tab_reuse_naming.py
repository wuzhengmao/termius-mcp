"""Tab naming and renaming: the client is identified from the MCP process environment
(CLAUDECODE before DSH_*), new tabs get a unique title, reused tabs are not renamed, and
rename_tab only touches tabs this session opened."""
import pytest

import server
from conftest import FakeBridge, FakeTerm, foreign_claim, run
from test_connect import HOSTS, ConnectBridge, _fast_sleep

TAB = "aaaa1111-0000-0000-0000-000000000001"


def own_tab(monkeypatch, lockdir):
    term = FakeTerm(TAB, name="Local Terminal", protocol="local",
                    prompt="C:\\Users\\me>")
    bridge = FakeBridge([term])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    server._mark_opened(TAB)
    return bridge, term


# ---- client identity --------------------------------------------------------

def test_client_tag_prefers_claudecode_over_dsh(monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID",
                       "a53f305c-88c8-4a11-8a8b-9318fdd8511a")
    monkeypatch.setenv("DSH_SESSION_ID", "session-ebc8c816-f83a-46ae-a612-786bae700a5e")
    assert server._client_tag() == ("cc", "a53f305c")


def test_client_tag_uses_dsh_and_strips_its_session_prefix(monkeypatch):
    monkeypatch.delenv("CLAUDECODE", raising=False)
    monkeypatch.setenv("DSH_SESSION_ID", "session-ebc8c816-f83a-46ae-a612-786bae700a5e")
    assert server._client_tag() == ("dsh", "ebc8c816")


def test_client_tag_falls_back_to_agent(monkeypatch):
    monkeypatch.delenv("CLAUDECODE", raising=False)
    monkeypatch.delenv("DSH_SESSION_ID", raising=False)
    assert server._client_tag() == ("agent", server.OWNER["token"][:8])


def test_client_tag_honours_an_explicit_client_prefix(monkeypatch):
    monkeypatch.setenv("TERMIUS_CLIENT", "dsh")
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "a53f305c-88c8-4a11-8a8b-9318fdd8511a")
    assert server._client_tag() == ("dsh", "a53f305c")


def test_explicit_client_survives_a_scrubbed_session_environment(monkeypatch):
    """DSH drops every DSH_* variable from the MCP child, and a bare DSH session exports
    neither DSH_SESSION_ID nor CLAUDECODE - yet the prefix must still name the tab, so
    the short id falls back to this process's own token."""
    monkeypatch.setenv("TERMIUS_CLIENT", "dsh")
    for name in ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "DSH_SESSION_ID"):
        monkeypatch.delenv(name, raising=False)
    assert server._client_tag() == ("dsh", server.OWNER["token"][:8])
    assert server._base_tab_title() == f"dsh-{server.OWNER['token'][:8]}"


def test_explicit_client_is_sanitised_and_a_blank_one_is_ignored(monkeypatch):
    monkeypatch.delenv("CLAUDECODE", raising=False)
    monkeypatch.delenv("DSH_SESSION_ID", raising=False)
    monkeypatch.setenv("TERMIUS_CLIENT", " my client!/x ")
    assert server._client_tag()[0] == "my-client-x"
    monkeypatch.setenv("TERMIUS_CLIENT", "   ")
    assert server._client_tag()[0] == "agent"


def test_a_host_is_part_of_the_remote_title(monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "a53f305c-88c8-4a11-8a8b-9318fdd8511a")
    assert server._base_tab_title() == "cc-a53f305c"
    assert server._base_tab_title("web-1") == "cc-a53f305c-web-1"
    assert server._base_tab_title("192.0.2.10") == "cc-a53f305c-192.0.2.10"


# ---- rename_tab -------------------------------------------------------------

def test_rename_tab_changes_an_owned_tab_and_remembers_it(monkeypatch, lockdir):
    bridge, term = own_tab(monkeypatch, lockdir)
    out = run(server.rename_tab(TAB, "cc-demo"))
    assert "renamed to cc-demo" in out
    assert bridge.titles[term.id] == "cc-demo"
    assert server._read_opened(term.id)["title"] == "cc-demo"


def test_rename_tab_refuses_the_users_tab(monkeypatch, lockdir):
    user = FakeTerm(TAB, name="Local Terminal", protocol="local")
    bridge = FakeBridge([user])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    with pytest.raises(RuntimeError, match="was not opened by this session"):
        run(server.rename_tab(TAB, "mine"))
    assert bridge.rename_calls == []


def test_rename_tab_refuses_a_foreign_claim(monkeypatch, lockdir):
    bridge, term = own_tab(monkeypatch, lockdir)
    foreign_claim(term.id)
    with pytest.raises(RuntimeError, match="claimed by session runtime-other"):
        run(server.rename_tab(TAB, "mine"))
    assert bridge.rename_calls == []


def test_rename_tab_rejects_an_empty_or_multiline_name(monkeypatch, lockdir):
    bridge, _ = own_tab(monkeypatch, lockdir)
    with pytest.raises(ValueError, match="empty"):
        run(server.rename_tab(TAB, "  "))
    with pytest.raises(ValueError, match="single line"):
        run(server.rename_tab(TAB, "a\nb"))
    assert bridge.rename_calls == []


# ---- remote naming and reuse ------------------------------------------------

def _bridge(monkeypatch, lockdir):
    seed = FakeTerm("dddd4444-0000-0000-0000-000000000004", name="seed",
                    protocol="ssh")
    b = ConnectBridge([seed], HOSTS, term_outputs={"echo hi": ["hi"]})
    monkeypatch.setattr(server, "Page", lambda: b)
    monkeypatch.setattr(server.asyncio, "sleep", _fast_sleep)
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "a53f305c-88c8-4a11-8a8b-9318fdd8511a")
    return b


def test_remote_new_tab_gets_a_host_title_and_reuse_does_not_rename(monkeypatch,
                                                                   lockdir):
    b = _bridge(monkeypatch, lockdir)
    run(server.connect_host("web-1", probe=False, wait=10, session_tag="a53f305c"))
    new = [t for t in b.terms.values() if t.name == "web-1"][0]
    assert b.titles[new.id] == "cc-a53f305c-web-1"
    calls = list(b.rename_calls)
    run(server.connect_host("web-1", probe=False, wait=10, session_tag="a53f305c"))
    assert b.rename_calls == calls
    assert [t.id for t in b.terms.values()].count(new.id) == 1


def test_run_on_host_reuses_one_titled_tab(monkeypatch, lockdir):
    b = _bridge(monkeypatch, lockdir)
    own_before = [t for t in b.terms.values() if t.name == "web-1"]
    for _ in range(3):
        run(server.run_on_host("web-1", "echo hi", timeout=5, session_tag="a53f305c"))
    own = [t for t in b.terms.values() if t.name == "web-1"]
    assert own_before == [] and len(own) == 1
    assert b.titles[own[0].id] == "cc-a53f305c-web-1"
    assert len(b.rename_calls) == 1
    assert len(b.connect_calls) == 1


def test_close_all_clears_the_title_sequence(monkeypatch, lockdir):
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "a53f305c-88c8-4a11-8a8b-9318fdd8511a")
    user = FakeTerm("cccc3333-0000-0000-0000-000000000003", name="Local Terminal",
                    protocol="local")
    bridge = FakeBridge([user])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    run(server.open_local_tab(session_tag="a53f305c"))
    run(server.open_local_tab(new_tab=True, session_tag="a53f305c"))
    assert len([t for t in bridge.terms.values() if t.id != user.id]) == 2
    assert run(server.close_all(session_tag="a53f305c")).startswith("closed 2 tab(s)")
    run(server.open_local_tab(session_tag="a53f305c"))
    tab = [t for t in bridge.terms.values() if t.id != user.id][0]
    assert bridge.titles[tab.id] == "cc-a53f305c"     # sequence restarted
    assert user.id in bridge.terms
