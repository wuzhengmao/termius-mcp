"""Tab lifecycle: a persisted primary tab, title adoption after Termius changes a tab's
id, automatic convergence of extra idle tabs, and close_extra_tabs.

These tests pass their own session_tag (the module is not in LEGACY_TAG_MODULES) and
switch the client prefix explicitly so titles are deterministic.
"""
import pytest

import server
from conftest import FakeBridge, FakeTerm, run

NO_DEFAULT_SESSION_TAG = True

TAG = "life"
PREFIX = "cc"
USER = "31540e8f-b549-4ab2-b9ae-340fc629beef"
ENV_KEYS = ("TERMIUS_CLIENT", "CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "DSH_SESSION_ID")


def set_prefix(monkeypatch, prefix=PREFIX):
    for name in ENV_KEYS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TERMIUS_CLIENT", prefix)
    assert server._client_prefix() == prefix


def make(monkeypatch, lockdir, extra=()):
    user = FakeTerm(USER, name="Local Terminal", protocol="local",
                    prompt="C:\\Users\\user>")
    user.lines = ["C:\\Users\\user> echo user-owned"]
    bridge = FakeBridge([user, *extra])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    return bridge, user


def own(bridge, tag=TAG):
    return [t for t in bridge.terms.values()
            if (rec := server._read_opened(t.id)) is not None
            and rec.get("tag") == tag and rec.get("client") == PREFIX]


def record(tab_id):
    return server._read_opened(tab_id)


def mark(tab_id, at, *, tag=TAG, client=PREFIX, title=None, primary=False):
    """An ownership record with a chosen creation time (and, optionally, primary)."""
    server._mark_opened(tab_id, title=title, tag=tag, client=client)
    rec = server._read_opened(tab_id)
    rec["at"] = at
    if primary:
        rec["primary"] = True
    server._write_json(server._opened_path(tab_id), rec, ".otmp")
    return rec


def local(tid, name, prompt="me@box $"):
    return FakeTerm(tid, name=name, protocol="local", prompt=prompt)


def one_tab(bridge, before):
    new = [t for t in bridge.terms.values() if t.id not in before]
    assert len(new) == 1
    return new[0]


# ---------- R1: primary tab -------------------------------------------------

def test_the_first_tab_is_persisted_as_primary(monkeypatch, lockdir):
    set_prefix(monkeypatch)
    bridge, _ = make(monkeypatch, lockdir)
    run(server.open_local_tab(session_tag=TAG))
    tabs = own(bridge)
    assert len(tabs) == 1
    assert record(tabs[0].id)["primary"] is True


def test_the_primary_is_used_before_an_idle_non_primary(monkeypatch, lockdir):
    set_prefix(monkeypatch)
    bridge, _ = make(monkeypatch, lockdir)
    run(server.open_local_tab(session_tag=TAG))
    primary = own(bridge)[0]
    primary.busy = True
    run(server.open_local_tab(session_tag=TAG))          # primary busy -> a second tab
    second = next(t for t in own(bridge) if t.id != primary.id)
    assert record(second.id).get("primary") is not True

    primary.busy = False                                  # both are idle now
    out = run(server.open_local_tab(session_tag=TAG))
    assert f"session='{primary.id[:8]}'" in out
    assert "primary tab" in out
    assert second.id not in bridge.terms                  # converged away, see R3


def test_closing_the_primary_promotes_the_earliest_remaining_tab(monkeypatch, lockdir):
    set_prefix(monkeypatch)
    bridge, _ = make(monkeypatch, lockdir)
    run(server.open_local_tab(session_tag=TAG))
    primary = own(bridge)[0]
    primary.busy = True
    run(server.open_local_tab(session_tag=TAG))           # second tab, non-primary
    second = next(t for t in own(bridge) if t.id != primary.id)

    run(server.close_tab(primary.id[:8], session_tag=TAG))
    assert record(second.id)["primary"] is True
    assert run(server.close_all(session_tag=TAG)).startswith("closed 1 tab(s)")


def test_legacy_records_without_primary_use_the_earliest_tab(monkeypatch, lockdir):
    """State written before this feature has no `primary` field: the earliest live tab
    must be the primary, not an error or an arbitrary one."""
    set_prefix(monkeypatch)
    a = local("aaaa1111-0000-0000-0000-000000000001", "old-a")
    b = local("bbbb2222-0000-0000-0000-000000000002", "old-b")
    bridge, _ = make(monkeypatch, lockdir, extra=(a, b))
    mark(a.id, 100.0, title=f"{PREFIX}-{TAG}")
    mark(b.id, 200.0, title=f"{PREFIX}-{TAG}-2")

    out = run(server.open_local_tab(session_tag=TAG))
    assert f"session='{a.id[:8]}'" in out and "primary tab" in out
    assert record(a.id)["primary"] is True
    assert b.id not in bridge.terms                       # idle non-primary, converged
    assert record(b.id) is None                           # closed and forgotten


def test_a_primary_held_by_another_live_tag_is_skipped(monkeypatch, lockdir):
    set_prefix(monkeypatch)
    a = local("aaaa1111-0000-0000-0000-000000000001", "primary")
    b = local("bbbb2222-0000-0000-0000-000000000002", "other")
    bridge, _ = make(monkeypatch, lockdir, extra=(a, b))
    mark(a.id, 100.0, title=f"{PREFIX}-{TAG}", primary=True)
    mark(b.id, 200.0, title=f"{PREFIX}-{TAG}-2")
    server._write_claim(a.id, tag="other")                # another live identity holds it

    out = run(server.open_local_tab(session_tag=TAG))
    assert f"session='{b.id[:8]}'" in out and "non-primary tab" in out
    assert a.id in bridge.terms                           # the primary is still there
    assert server._read_claim(a.id) is not None            # and its foreign claim intact


# ---------- R2: title adoption ----------------------------------------------

def test_a_titled_tab_without_a_record_is_adopted(monkeypatch, lockdir):
    set_prefix(monkeypatch)
    stray = local("aaaa1111-0000-0000-0000-000000000001", f"{PREFIX}-{TAG}")
    bridge, _ = make(monkeypatch, lockdir, extra=(stray,))
    before = set(bridge.terms)

    out = run(server.open_local_tab(session_tag=TAG))
    assert set(bridge.terms) == before                    # no duplicate was opened
    assert f"session='{stray.id[:8]}'" in out and "reused existing tab" in out
    assert record(stray.id)["tag"] == TAG
    assert record(stray.id)["client"] == PREFIX
    assert record(stray.id)["primary"] is True
    assert "re-adopted 1 tab" in out


@pytest.mark.parametrize("title", [f"{PREFIX}-{TAG}", f"{PREFIX}-{TAG}-2",
                                   f"{PREFIX}-{TAG}-17"])
def test_the_exact_title_pattern_is_adopted(monkeypatch, lockdir, title):
    set_prefix(monkeypatch)
    stray = local("aaaa1111-0000-0000-0000-000000000001", title)
    bridge, _ = make(monkeypatch, lockdir, extra=(stray,))
    before = set(bridge.terms)
    run(server.open_local_tab(session_tag=TAG))
    assert set(bridge.terms) == before
    assert record(stray.id)["tag"] == TAG


@pytest.mark.parametrize("title", [
    "Local Terminal",                     # the user's tab
    f"{PREFIX}-{TAG}-1",                  # N starts at 2
    f"{PREFIX}-{TAG}-0",
    f"{PREFIX}-{TAG}-02",                 # leading zero is not the generated form
    f"{PREFIX}-{TAG}X",                   # fuzzy / prefix only
    f"x{PREFIX}-{TAG}",
    f"{PREFIX}-{TAG}-old",
    f"{PREFIX}-{TAG}-2x",
])
def test_fuzzy_user_and_foreign_titles_are_not_adopted(monkeypatch, lockdir, title):
    set_prefix(monkeypatch)
    stray = local("aaaa1111-0000-0000-0000-000000000001", title)
    bridge, _ = make(monkeypatch, lockdir, extra=(stray,))
    before = set(bridge.terms)
    run(server.open_local_tab(session_tag=TAG))
    assert record(stray.id) is None                        # not adopted
    assert stray.id in bridge.terms                        # and not closed
    assert one_tab(bridge, before).id != stray.id          # a real tab was opened


def test_another_tags_recorded_tab_is_never_adopted(monkeypatch, lockdir):
    set_prefix(monkeypatch)
    other = local("aaaa1111-0000-0000-0000-000000000001", f"{PREFIX}-{TAG}")
    bridge, _ = make(monkeypatch, lockdir, extra=(other,))
    mark(other.id, 100.0, tag="other", title=f"{PREFIX}-{TAG}")

    before = set(bridge.terms)
    run(server.open_local_tab(session_tag=TAG))
    assert record(other.id)["tag"] == "other"              # record untouched
    assert other.id in bridge.terms                        # not closed either
    assert one_tab(bridge, before).id != other.id          # a separate tab was opened


def test_a_titled_tab_claimed_by_another_live_tag_is_never_adopted(monkeypatch, lockdir):
    set_prefix(monkeypatch)
    stray = local("aaaa1111-0000-0000-0000-000000000001", f"{PREFIX}-{TAG}")
    bridge, _ = make(monkeypatch, lockdir, extra=(stray,))
    server._write_claim(stray.id, tag="other")

    before = set(bridge.terms)
    run(server.open_local_tab(session_tag=TAG))
    assert record(stray.id) is None
    assert stray.id in bridge.terms
    assert one_tab(bridge, before).id != stray.id


def test_a_reconnect_re_adopts_the_tab_and_keeps_it_primary(monkeypatch, lockdir):
    """The root cause this handles: Termius gives a reconnected tab a new id, the old
    record is orphaned, and without adoption the plugin opens a duplicate next to the
    tab already on screen."""
    set_prefix(monkeypatch)
    bridge, _ = make(monkeypatch, lockdir)
    run(server.open_local_tab(session_tag=TAG))
    old = own(bridge)[0]
    old_at = record(old.id)["at"]
    old.name = f"{PREFIX}-{TAG}"              # what the tab bar now shows
    reconnected = local("dddd4444-0000-0000-0000-000000000044", f"{PREFIX}-{TAG}")
    bridge.terms[reconnected.id] = reconnected
    del bridge.terms[old.id]                  # same visible tab, new id

    out = run(server.open_local_tab(session_tag=TAG))
    assert f"session='{reconnected.id[:8]}'" in out
    rec = record(reconnected.id)
    assert rec["tag"] == TAG and rec["client"] == PREFIX
    assert rec["primary"] is True
    assert rec["at"] == old_at                # creation order survives the reconnect
    assert len(own(bridge)) == 1              # no duplicate
    assert "re-adopted 1 tab" in out


# ---------- R3: convergence --------------------------------------------------

def test_idle_non_primary_tabs_are_closed_after_an_open(monkeypatch, lockdir):
    set_prefix(monkeypatch)
    primary = local("aaaa1111-0000-0000-0000-000000000001", "primary")
    extra = local("bbbb2222-0000-0000-0000-000000000002", "extra")
    bridge, user = make(monkeypatch, lockdir, extra=(primary, extra))
    mark(primary.id, 100.0, title=f"{PREFIX}-{TAG}", primary=True)
    mark(extra.id, 200.0, title=f"{PREFIX}-{TAG}-2")

    out = run(server.open_local_tab(session_tag=TAG))
    assert extra.id not in bridge.terms
    assert primary.id in bridge.terms and user.id in bridge.terms
    assert "closed 1 extra idle tab" in out and extra.id[:8] in out


@pytest.mark.parametrize("why", ["busy", "dirty", "claimed"])
def test_an_unavailable_extra_tab_is_left_alone(monkeypatch, lockdir, why):
    set_prefix(monkeypatch)
    primary = local("aaaa1111-0000-0000-0000-000000000001", "primary")
    extra = local("bbbb2222-0000-0000-0000-000000000002", "extra")
    bridge, _ = make(monkeypatch, lockdir, extra=(primary, extra))
    mark(primary.id, 100.0, title=f"{PREFIX}-{TAG}", primary=True)
    mark(extra.id, 200.0, title=f"{PREFIX}-{TAG}-2")
    if why == "busy":
        extra.busy = True
        expect = "a command is running"
    elif why == "dirty":
        server._mark_dirty(extra.id, "test")
        expect = "blocked: test"
    else:
        server._write_claim(extra.id, tag="other")
        expect = "claimed by"
    sent = list(extra.sent)

    out = run(server.open_local_tab(session_tag=TAG))
    assert extra.id in bridge.terms
    assert extra.sent == sent                 # never typed into / interrupted
    assert expect in out and extra.id[:8] in out


def test_convergence_never_touches_the_users_tab(monkeypatch, lockdir):
    set_prefix(monkeypatch)
    bridge, user = make(monkeypatch, lockdir)
    run(server.open_local_tab(session_tag=TAG))
    primary = own(bridge)[0]
    primary.busy = True
    run(server.open_local_tab(session_tag=TAG))
    primary.busy = False
    run(server.open_local_tab(session_tag=TAG))
    assert user.id in bridge.terms
    assert server._read_opened(user.id) is None
    assert user.sent == [] and user.lines == ["C:\\Users\\user> echo user-owned"]


# ---------- R4: new_tab=true ------------------------------------------------

def test_new_tab_reports_its_number_and_recycles_earlier_extras(monkeypatch, lockdir):
    set_prefix(monkeypatch)
    bridge, _ = make(monkeypatch, lockdir)
    run(server.open_local_tab(session_tag=TAG))           # #1, primary
    primary = own(bridge)[0]
    primary.busy = True
    run(server.open_local_tab(session_tag=TAG))           # #2, non-primary
    second = next(t for t in own(bridge) if t.id != primary.id)

    out = run(server.open_local_tab(new_tab=True, session_tag=TAG))
    third = next(t for t in own(bridge) if t.id not in (primary.id, second.id))
    assert f"tab #3" in out
    assert "closed 1 extra idle tab" in out
    assert second.id not in bridge.terms                  # the earlier extra was recycled
    assert primary.id in bridge.terms and third.id in bridge.terms
    assert len(own(bridge)) == 2                          # not growing without bound


def test_new_tab_does_not_close_the_tab_it_just_opened(monkeypatch, lockdir):
    set_prefix(monkeypatch)
    bridge, _ = make(monkeypatch, lockdir)
    run(server.open_local_tab(session_tag=TAG))           # primary
    before = set(bridge.terms)
    out = run(server.open_local_tab(new_tab=True, session_tag=TAG))
    new = one_tab(bridge, before)
    assert len(own(bridge)) == 2
    assert f"session='{new.id[:8]}'" in out
    assert new.id in bridge.terms


# ---------- R5: close_extra_tabs -------------------------------------------

def test_close_extra_tabs_keeps_the_primary_and_reports_the_rest(monkeypatch, lockdir):
    set_prefix(monkeypatch)
    primary = local("aaaa1111-0000-0000-0000-000000000001", "primary")
    idle = local("bbbb2222-0000-0000-0000-000000000002", "idle-extra")
    busy = local("cccc3333-0000-0000-0000-000000000003", "busy-extra")
    dirty = local("dddd4444-0000-0000-0000-000000000004", "dirty-extra")
    held = local("eeee5555-0000-0000-0000-000000000005", "held-extra")
    bridge, user = make(monkeypatch, lockdir,
                        extra=(primary, idle, busy, dirty, held))
    for i, t in enumerate((primary, idle, busy, dirty, held), start=1):
        mark(t.id, float(i * 100), title=f"{PREFIX}-{TAG}" + ("" if i == 1 else f"-{i}"),
             primary=(i == 1))
    busy.busy = True
    server._mark_dirty(dirty.id, "test")
    server._write_claim(held.id, tag="other")

    out = run(server.close_extra_tabs(session_tag=TAG))
    assert out.startswith("closed 1 extra tab(s)")
    assert f"primary tab {primary.name} ({primary.id[:8]}) kept" in out
    assert idle.id not in bridge.terms
    assert primary.id in bridge.terms and user.id in bridge.terms
    assert busy.id in bridge.terms and "a command is running" in out
    assert dirty.id in bridge.terms and "blocked: test" in out
    assert held.id in bridge.terms and "claimed by" in out


def test_close_extra_tabs_is_refused_without_a_tag(monkeypatch, lockdir):
    make(monkeypatch, lockdir)
    with pytest.raises(RuntimeError, match="session_tag"):
        run(server.close_extra_tabs())


def test_close_extra_tabs_never_closes_user_or_other_tag_tabs(monkeypatch, lockdir):
    set_prefix(monkeypatch)
    primary = local("aaaa1111-0000-0000-0000-000000000001", "primary")
    foreign = local("bbbb2222-0000-0000-0000-000000000002", "foreign")
    bridge, user = make(monkeypatch, lockdir, extra=(primary, foreign))
    mark(primary.id, 100.0, title=f"{PREFIX}-{TAG}", primary=True)
    mark(foreign.id, 200.0, tag="other", title=f"{PREFIX}-other")

    out = run(server.close_extra_tabs(session_tag=TAG))
    assert out.startswith("closed 0 extra tab(s)")
    assert primary.id in bridge.terms
    assert foreign.id in bridge.terms and user.id in bridge.terms
    assert record(foreign.id)["tag"] == "other"


def test_close_extra_tabs_with_only_a_primary_closes_nothing(monkeypatch, lockdir):
    set_prefix(monkeypatch)
    bridge, _ = make(monkeypatch, lockdir)
    run(server.open_local_tab(session_tag=TAG))
    primary = own(bridge)[0]
    out = run(server.close_extra_tabs(session_tag=TAG))
    assert out.startswith("closed 0 extra tab(s)")
    assert primary.id in bridge.terms


def test_close_extra_tabs_adopts_then_recycles_a_reconnected_tab(monkeypatch, lockdir):
    set_prefix(monkeypatch)
    bridge, _ = make(monkeypatch, lockdir)
    run(server.open_local_tab(session_tag=TAG))
    primary = own(bridge)[0]
    stray = local("dddd4444-0000-0000-0000-000000000044", f"{PREFIX}-{TAG}-2")
    bridge.terms[stray.id] = stray

    out = run(server.close_extra_tabs(session_tag=TAG))
    assert "re-adopted 1 tab" in out
    assert out.startswith("closed 1 extra tab(s)")
    assert stray.id not in bridge.terms
    assert primary.id in bridge.terms