"""SFTP is a channel of its own: these tests run on every platform and assert that
put_file/get_file never type into the terminal, work above the old 256 KB cap, and reuse
a label-less host's tab instead of opening a new one."""
import hashlib
import inspect
import os
from pathlib import Path

import pytest

import server
from conftest import FakeBridge, FakeTerm, run
from test_connect import ConnectBridge

TAB = "aaaa1111-0000-0000-0000-000000000001"


@pytest.fixture
def sftp(monkeypatch, lockdir, tmp_path):
    term = FakeTerm(TAB, name="web-1", protocol="ssh", prompt="u@h $")
    b = FakeBridge([term])
    monkeypatch.setattr(server, "Page", lambda: b)
    monkeypatch.setattr(server, "XFER_DIR", tmp_path / "down")
    server._write_claim(TAB)
    return b


def term(b):
    return b.terms[TAB]


def test_put_file_streams_a_large_payload_without_touching_the_terminal(sftp, tmp_path):
    dst = tmp_path / "big.bin"
    body = "x" * (server.XFER_MAX + 1)
    out = run(server.put_file(str(dst), content=body, session=TAB, timeout=20))
    assert dst.read_text() == body
    assert hashlib.md5(body.encode()).hexdigest() in out
    assert term(sftp).sent == [] and term(sftp).ran == []
    assert ("put", str(dst)) in sftp.sftp_calls


def test_get_file_downloads_without_touching_the_terminal(sftp, tmp_path):
    src = tmp_path / "remote.bin"
    data = os.urandom(180_000)
    src.write_bytes(data)
    out = run(server.get_file(str(src), session=TAB, max_bytes=1_000_000, timeout=20))
    local = Path(out.split(" -> ")[1].split(" (")[0])
    assert local.read_bytes() == data
    assert hashlib.md5(data).hexdigest() in out
    assert term(sftp).sent == [] and term(sftp).ran == []


def test_get_file_default_max_bytes_is_256_mb():
    """The default is a guard against an accidental huge download, not a 64 KB cap."""
    assert (inspect.signature(server.get_file).parameters["max_bytes"].default
            == 256 * 1024 * 1024)


def test_get_file_default_allows_a_200kb_file_without_an_override(sftp, tmp_path):
    """Larger than the old 64 KB default, far below the new 256 MB one: omitting
    max_bytes must download it. If the default were ever put back to 65536 this fails on
    the pre-download size check, not by actually transferring 256 MB."""
    src = tmp_path / "medium.bin"
    data = os.urandom(200 * 1024)
    src.write_bytes(data)
    out = run(server.get_file(str(src), session=TAB, timeout=20))
    local = Path(out.split(" -> ")[1].split(" (")[0])
    assert local.read_bytes() == data
    assert hashlib.md5(data).hexdigest() in out


def test_get_file_refuses_max_bytes_before_downloading(sftp, tmp_path):
    src = tmp_path / "big"
    src.write_bytes(b"y" * 5000)
    with pytest.raises(ValueError, match="over max_bytes"):
        run(server.get_file(str(src), session=TAB, max_bytes=1000, timeout=10))
    assert not [c for c in sftp.sftp_calls if c[0] == "get"]


def test_put_file_md5_mismatch_is_an_error_not_a_verified_transfer(sftp, tmp_path):
    sftp.sftp_put_md5 = "deadbeef"
    with pytest.raises(RuntimeError, match="arrived corrupted"):
        run(server.put_file(str(tmp_path / "f"), content="p", session=TAB, timeout=10))


def test_a_local_tab_has_no_sftp_channel(monkeypatch, lockdir, tmp_path):
    local = FakeTerm(TAB, name="Local Terminal", protocol="local")
    b = FakeBridge([local])
    monkeypatch.setattr(server, "Page", lambda: b)
    monkeypatch.setattr(server, "XFER_DIR", tmp_path / "down")
    server._write_claim(TAB)
    with pytest.raises(RuntimeError, match="SFTP needs an SSH tab"):
        run(server.put_file(str(tmp_path / "f"), content="x", session=TAB, timeout=10))
    assert local.sent == []


def test_three_transfers_to_a_label_less_host_reuse_one_tab(monkeypatch, lockdir,
                                                            tmp_path):
    """The reported bug: 74 saved hosts have an empty label, and matching on the label
    opened a new tab on every put_file. host_local_id is the identity that works."""
    hosts = [{"local_id": 7, "label": "", "address": "10.0.0.7"}]
    seed = FakeTerm(TAB, name="seed", protocol="ssh")
    b = ConnectBridge([seed], hosts)
    monkeypatch.setattr(server, "Page", lambda: b)
    monkeypatch.setattr(server, "XFER_DIR", tmp_path / "down")
    for i in range(3):
        run(server.put_file(str(tmp_path / f"f{i}.txt"), content=f"payload {i}",
                            host="#7", timeout=10))
    opened = [t for t in b.terms.values() if t.name == ""]
    assert len(opened) == 1
    assert len(b.connect_calls) == 1          # the second and third calls reused it
    assert [Path(tmp_path / f"f{i}.txt").read_text() for i in range(3)] == [
        "payload 0", "payload 1", "payload 2"]