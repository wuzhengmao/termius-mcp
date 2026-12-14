"""Host references: a label, an exact address, or the #<local_id> from list_hosts.

The real vault has label-less hosts and same-label hosts, so a label alone cannot name
every saved host. These tests pin the resolution order and the list_hosts columns."""
import pytest

import server
from conftest import FakeTerm, run
from test_connect import ConnectBridge, _fast_sleep


def host(local_id, label, address, **kw):
    base = {"local_id": local_id, "label": label, "address": address, "port": 22,
            "group": None, "username": "root", "identity": "id", "auth": "password",
            "jump_hosts": 0, "os": None}
    base.update(kw)
    return base


HOSTS = [
    host(80, "web-1", "10.0.0.1", group="prod", auth="key", os="debian"),
    host(84, None, "192.0.2.118", group="OPS", os="centos"),
    host(145, "docker-harbor", "192.0.2.84"),
    host(146, "docker-harbor", "192.0.2.84", auth="none", os="centos"),
    host(200, "devbox", "192.0.2.1", auth="key"),
]
TAB = "aaaa1111-0000-0000-0000-000000000001"


@pytest.fixture
def hb(monkeypatch, lockdir):
    b = ConnectBridge([FakeTerm(TAB)], HOSTS, term_outputs={"uptime": ["up 7 days"]})
    monkeypatch.setattr(server, "Page", lambda: b)
    monkeypatch.setattr(server.asyncio, "sleep", _fast_sleep)
    monkeypatch.delenv("TERMIUS_CONNECT_ALLOW", raising=False)
    return b


# ---- list_hosts -------------------------------------------------------------

def test_list_hosts_shows_label_or_address_and_ends_with_the_local_id(hb):
    rows = run(server.list_hosts()).splitlines()
    # The tool intentionally starts with the version stamp; the host rows follow.
    assert rows[0] == f"[server {server.__version__}]"
    rows = rows[1:]
    assert len(rows) == len(HOSTS)
    first = [r.split("\t")[0] for r in rows]
    assert first == ["web-1", "192.0.2.118", "docker-harbor", "docker-harbor", "devbox"]
    assert "None" not in first
    assert [r.split("\t")[-1] for r in rows] == ["#80", "#84", "#145", "#146", "#200"]


def test_list_hosts_keeps_the_original_field_order_before_the_id(hb):
    rows = run(server.list_hosts()).splitlines()
    assert rows[0] == f"[server {server.__version__}]"
    rows = rows[1:]
    assert rows[0] == "web-1\troot@10.0.0.1:22\tgroup=prod\tauth=key\tos=debian\t#80"
    assert rows[1] == ("192.0.2.118\troot@192.0.2.118:22\tgroup=OPS\tauth=password"
                       "\tos=centos\t#84")


def test_list_hosts_filter_still_works(hb):
    out = run(server.list_hosts("OPS"))
    assert "#84" in out and "web-1" not in out


# ---- #<local_id> ------------------------------------------------------------

def test_id_reference_resolves_a_label_less_host(hb):
    out = run(server.connect_host("#84", dry_run=True))
    assert "192.0.2.118" in out
    assert "None" not in out
    assert hb.resolved == [84]


def test_id_references_pick_one_of_two_same_label_same_address_hosts(hb):
    run(server.connect_host("#145", dry_run=True))
    run(server.connect_host("#146", dry_run=True))
    assert hb.resolved == [145, 146]


def test_unknown_id_names_the_missing_local_id(hb):
    with pytest.raises(RuntimeError,
                       match=r"no saved host has local_id 99999 \(see list_hosts\)"):
        run(server.connect_host("#99999", dry_run=True))
    assert hb.resolved == []


# ---- address ----------------------------------------------------------------

def test_address_reference_resolves_a_label_less_host(hb):
    out = run(server.connect_host("192.0.2.118", dry_run=True))
    assert "192.0.2.118" in out
    assert "None" not in out
    assert hb.resolved == [84]


def test_address_with_several_hosts_lists_the_candidates(hb):
    with pytest.raises(RuntimeError) as e:
        run(server.connect_host("192.0.2.84", dry_run=True))
    msg = str(e.value)
    assert "2 saved hosts have address 192.0.2.84" in msg
    assert "#145" in msg and "#146" in msg
    assert hb.resolved == []


def test_unknown_address_names_the_address(hb):
    with pytest.raises(RuntimeError,
                       match=r"no saved host has address 192.0.2.99 \(see list_hosts\)"):
        run(server.connect_host("192.0.2.99", dry_run=True))
    assert hb.resolved == []


# ---- label ------------------------------------------------------------------

def test_label_reference_is_unchanged(hb):
    out = run(server.connect_host("devbox", dry_run=True))
    assert "dry run ok: would open devbox (192.0.2.1)" in out
    assert hb.resolved == [200]


def test_label_match_is_still_case_insensitive(hb):
    run(server.connect_host("DEVBOX", dry_run=True))
    assert hb.resolved == [200]


def test_duplicate_label_still_refuses_and_points_at_the_id(hb):
    with pytest.raises(RuntimeError, match="2 saved hosts are labelled"):
        run(server.connect_host("docker-harbor", dry_run=True))
    assert hb.resolved == []


def test_a_unique_label_wins_over_an_address(hb):
    hb.hosts.append(host(300, "192.0.2.118", "10.9.9.9"))
    run(server.connect_host("192.0.2.118", dry_run=True))
    assert hb.resolved == [300]


# ---- allow-list -------------------------------------------------------------

def test_allowlist_judges_a_label_less_host_by_its_address(hb, monkeypatch):
    monkeypatch.setenv("TERMIUS_CONNECT_ALLOW", "192.0.2.118")
    run(server.connect_host("#84", dry_run=True))
    monkeypatch.setenv("TERMIUS_CONNECT_ALLOW", "someone-else")
    with pytest.raises(RuntimeError, match="TERMIUS_CONNECT_ALLOW"):
        run(server.connect_host("#84", dry_run=True))


def test_allowlist_judges_an_address_reference_by_the_hosts_label(hb, monkeypatch):
    monkeypatch.setenv("TERMIUS_CONNECT_ALLOW", "devbox")
    run(server.connect_host("192.0.2.1", dry_run=True))
    assert hb.resolved == [200]


# ---- run_on_host ------------------------------------------------------------

def test_run_on_host_accepts_an_id_reference(hb):
    out = run(server.run_on_host(["#80"], "uptime", timeout=5))
    assert "=== #80 [" in out and "up 7 days" in out and "1 ok" in out


def test_run_on_host_accepts_an_address(hb):
    out = run(server.run_on_host(["192.0.2.1"], "uptime", timeout=5))
    assert "=== 192.0.2.1 [" in out and "up 7 days" in out and "1 ok" in out


# ---- connecting a label-less host for real ---------------------------------

def test_connecting_a_label_less_host_by_id_finds_and_claims_its_new_tab(hb):
    out = run(server.connect_host("#84", probe=False))
    assert "opened as tab" in out
    new_ids = set(hb.terms) - {TAB}
    assert len(new_ids) == 1
    assert server._mine(server._read_claim(new_ids.pop()))