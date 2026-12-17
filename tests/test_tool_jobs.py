"""长工具调用在前台阈值后转交后台作业，而不是拖过 MCP 客户端的超时。
这里覆盖共享预算、前台阈值、输出/退出码轮询以及传输进度。"""
import asyncio
import hashlib
import json
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest

import server
from conftest import FakeBridge, FakeTerm, run

TAB = "aaaa1111-0000-0000-0000-000000000001"
TAG = "jobs"
JOB_RE = re.compile(r"job=(job-[0-9a-f]+)")


@pytest.fixture
def tab(monkeypatch, lockdir, tmp_path):
    term = FakeTerm(TAB, name="web-1", protocol="ssh", prompt="u@h $")
    b = FakeBridge([term])
    monkeypatch.setattr(server, "Page", lambda: b)
    monkeypatch.setattr(server, "XFER_DIR", tmp_path / "down")
    monkeypatch.setattr(server, "SETTLE", 0.01)
    server._write_claim(TAB, tag=TAG)
    return b, term


def job_id(text):
    match = JOB_RE.search(text)
    assert match, text
    return match.group(1)


async def poll_until(job_id_value, needle, timeout=5.0):
    """轮询作业直到 needle 出现；返回全部轮询文本和命中的那一次。"""
    collected = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        out = await server.job_output(job_id_value, session_tag=TAG)
        collected.append(out)
        if needle in out:
            return "\n".join(collected), out
        await asyncio.sleep(0.1)
    raise AssertionError(f"{needle!r} never appeared in job {job_id_value}: "
                         + "\n---\n".join(collected))


# ---- A. 共用预算，加载时校验 ------------------------------------------------

def test_limits_file_is_the_single_source_of_truth():
    data = json.loads(server._limits_path().read_text(encoding="utf-8"))
    assert server._limits_path() == (
        Path(server.__file__).resolve().parent / "limits.json")
    assert server.MCP_TOOL_CALL_TIMEOUT_MS == data["mcpToolCallTimeoutMs"]
    assert server.JOB_WAIT_MAX_SECONDS == data["maxWaitSeconds"]
    assert server.JOB_WAIT_DEFAULT_SECONDS == data["defaultWaitSeconds"]
    assert server.JOB_WAIT_MARGIN_MS == data["minTimeoutMarginMs"]


def test_limits_falls_back_when_an_earlier_candidate_is_missing(tmp_path):
    good = tmp_path / "limits.json"
    good.write_text(json.dumps(server._RUNTIME_LIMITS), encoding="utf-8")
    data, path = server._read_limits((tmp_path / "missing.json", good))
    assert data == server._RUNTIME_LIMITS
    assert path == good


def test_limits_reports_every_candidate_when_none_exist(tmp_path):
    first = tmp_path / "a.json"
    second = tmp_path / "b.json"
    with pytest.raises(RuntimeError, match="已尝试") as exc:
        server._read_limits((first, second))
    assert str(first) in str(exc.value)
    assert str(second) in str(exc.value)


def test_limits_source_and_package_copies_are_in_the_repository():
    repo = Path(server.__file__).resolve().parent
    for path in (repo / "limits.json",
                 repo / "plugins/deepseek-harness/limits.json",
                 repo / "plugins/claude-code/limits.json"):
        assert path.is_file(), path
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["mcpToolCallTimeoutMs"] == server.MCP_TOOL_CALL_TIMEOUT_MS


def test_limits_json_is_not_gitignored():
    repo = Path(server.__file__).resolve().parent
    git = shutil.which("git")
    if git is None or not (repo / ".git").exists():
        pytest.skip("not a git checkout")
    result = subprocess.run([git, "check-ignore", "-q", str(repo / "limits.json")],
                            cwd=repo, capture_output=True)
    assert result.returncode == 1, "limits.json 不应被 .gitignore 忽略"


def test_limits_candidates_cover_both_package_roots():
    paths = [str(path).replace("\\", "/") for path in server._limits_candidates()]
    assert any(path.endswith("/plugins/deepseek-harness/limits.json")
               for path in paths)
    assert any(path.endswith("/plugins/claude-code/limits.json")
               for path in paths)


def test_mcp_timeout_exceeds_the_plugin_wait_ceiling_with_margin():
    assert server.MCP_TOOL_CALL_TIMEOUT_MS > (
        server.JOB_WAIT_MAX_SECONDS * 1000 + server.JOB_WAIT_MARGIN_MS)


def test_the_load_time_guard_rejects_a_contradiction():
    with pytest.raises(RuntimeError, match="自相矛盾"):
        server._check_tool_limits({
            "mcpToolCallTimeoutMs": 160_000,
            "maxWaitSeconds": 100,
            "minTimeoutMarginMs": 60_000,
        })


def test_the_default_wait_is_configurable_without_touching_code(monkeypatch):
    monkeypatch.setenv(server.JOB_WAIT_ENV, "7.5")
    assert server._default_wait_seconds() == 7.5
    monkeypatch.setenv(server.JOB_WAIT_ENV, "9999")
    assert server._default_wait_seconds() == server.JOB_WAIT_MAX_SECONDS


# ---- B. 执行类工具 ----------------------------------------------------------

def test_a_command_that_finishes_within_the_threshold_is_unchanged(tab, monkeypatch):
    _bridge, term = tab
    monkeypatch.setenv(server.JOB_WAIT_ENV, "30")
    term.outputs["echo hi"] = ["hi"]
    out = run(server.run_command("echo hi", session=TAB, session_tag=TAG,
                                 timeout=10))
    assert out == "[web-1] exit=0\nhi"


def test_a_command_over_the_threshold_returns_a_job_then_reports_output_and_rc(tab,
                                                                              monkeypatch):
    _bridge, term = tab
    monkeypatch.setenv(server.JOB_WAIT_ENV, "0.15")
    term.outputs["slow"] = ["working..."]
    term.rcs["slow"] = 7
    term.finish_after = 0.4

    async def scenario():
        started = time.monotonic()
        first = await server.run_command("slow", session=TAB, session_tag=TAG,
                                         timeout=10)
        elapsed = time.monotonic() - started
        assert "status=running" in first
        assert "job=" in first
        # 关键点：这次调用不能等到命令自己的 timeout；
        # 它只在 0.15 秒阈值加少量开销后就返回。
        assert elapsed < 0.6, elapsed
        jid = job_id(first)

        collected, mid = await poll_until(jid, "working...")
        assert "status=running" in mid

        done_text, done = await poll_until(jid, "status=done")
        assert "finished=yes" in done
        assert "exit=7" in done
        assert (collected + done_text).count("working...") == 1

        again = await server.job_output(jid, session_tag=TAG)
        assert "status=done" in again
        assert "作业已结束" in again

    run(scenario())


def test_job_output_refuses_another_session_tag(tab, monkeypatch):
    _bridge, term = tab
    monkeypatch.setenv(server.JOB_WAIT_ENV, "0.05")
    term.outputs["slow"] = ["working..."]
    term.finish_after = 0.3

    async def scenario():
        first = await server.run_command("slow", session=TAB, session_tag=TAG,
                                         timeout=10)
        jid = job_id(first)
        with pytest.raises(RuntimeError, match="无权查询"):
            await server.job_output(jid, session_tag="someone-else")
        await poll_until(jid, "status=done")

    run(scenario())


# ---- C. 传输类工具 ----------------------------------------------------------

def test_a_slow_upload_returns_a_job_with_progress(tab, monkeypatch, tmp_path):
    _bridge, term = tab
    monkeypatch.setenv(server.JOB_WAIT_ENV, "0.15")
    body = "x" * 1000
    dst = tmp_path / "upload.bin"

    async def slow_put(tid, local_path, remote_path, mode, expected_size, timeout,
                       key=None):
        data = Path(local_path).read_bytes()
        Path(remote_path).write_bytes(data[:500])
        await asyncio.sleep(1.0)
        Path(remote_path).write_bytes(data)
        if mode is not None:
            import os
            os.chmod(remote_path, mode)
        return {"size": len(data), "md5": hashlib.md5(data).hexdigest()}

    monkeypatch.setattr(_bridge, "_sftpPut", slow_put)

    async def scenario():
        started = time.monotonic()
        first = await server.put_file(str(dst), content=body, session=TAB,
                                      session_tag=TAG, timeout=10)
        assert time.monotonic() - started < 0.6
        assert "status=running" in first and "job=" in first
        jid = job_id(first)

        _, mid = await poll_until(jid, "已传 500")
        assert "status=running" in mid
        assert "总量 1000" in mid and "50.0%" in mid

        _, done = await poll_until(jid, "status=done")
        assert "已传 1000" in done and "100.0%" in done
        assert "结果：" in done and "wrote 1000 bytes" in done
        assert dst.read_text() == body

    run(scenario())


def test_a_slow_download_returns_a_job_with_progress(tab, monkeypatch, tmp_path):
    _bridge, term = tab
    monkeypatch.setenv(server.JOB_WAIT_ENV, "0.15")
    src = tmp_path / "remote.bin"
    data = "y" * 1000
    src.write_text(data)

    async def slow_get(tid, remote_path, local_path, expected_size, max_bytes, timeout):
        full = Path(remote_path).read_bytes()
        Path(local_path).write_bytes(full[:500])
        await asyncio.sleep(1.0)
        Path(local_path).write_bytes(full)
        return {"size": len(full), "md5": hashlib.md5(full).hexdigest(),
                "remote_size": len(full)}

    monkeypatch.setattr(_bridge, "_sftpGet", slow_get)

    async def scenario():
        first = await server.get_file(str(src), session=TAB, session_tag=TAG,
                                      timeout=10)
        assert "status=running" in first and "job=" in first
        jid = job_id(first)

        _, mid = await poll_until(jid, "已收 500")
        assert "status=running" in mid and "50.0%" in mid

        _, done = await poll_until(jid, "status=done")
        assert "已收 1000" in done and "100.0%" in done
        local = Path(done.split(" -> ")[1].split(" (")[0])
        assert local.read_text() == data

    run(scenario())