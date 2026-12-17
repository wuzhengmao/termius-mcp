"""put_file / get_file 转后台后，job_output 要能给出速度、剩余时间与终态统计。

这里直接构造 _Job 并喂入 (时刻, 字节数) 采样点，验证的是「后台采样 + 缓存读取」
这条路线本身：job_output 不该为了算速度再去问 Termius。
"""
import asyncio
import hashlib
import re
import time
from pathlib import Path

import pytest

import server
from conftest import FakeBridge, FakeTerm, run

TAB = "aaaa1111-0000-0000-0000-000000000001"
TAG = "xfer-progress"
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


def make_job(direction="put", total=20_000_000, elapsed=6.0):
    job = server._Job("put_file", TAG)
    job.direction = direction
    job.total_bytes = total
    job.created = time.time() - elapsed
    return job


def feed(job, points):
    """points: [(距今多少秒, 已传字节)]，最近的放最后。"""
    now = time.monotonic()
    job.transfer_samples = [(now - age, value) for age, value in points]


# ---- B1：一次 job_output 就有当前速度、平均速度、剩余时间 -------------------

def test_samples_yield_believable_current_and_average_speeds():
    job = make_job(total=20_000_000)
    feed(job, [(6, 0), (4, 4_000_000), (2, 8_000_000), (0, 10_000_000)])
    now = job.transfer_samples[-1][0]
    current, average, span = server._transfer_rates(job, 10_000_000, now)
    # 最近 4 秒涨了 6 MB；全程 6 秒涨了 10 MB。
    assert current == pytest.approx(1_500_000)
    assert average == pytest.approx(10_000_000 / 6)
    assert span == pytest.approx(4.0)

    line = server._transfer_status_line(job, 10_000_000, 20_000_000)
    assert line.startswith("速度：当前 ")
    assert "平均 " in line and "剩余约 " in line
    assert "1.50 MB/s" in line and "1.67 MB/s" in line and "剩余约 7 秒" in line


def test_job_output_reports_speed_on_the_very_first_poll():
    job = make_job(total=20_000_000)
    job.transfer_sampler_ok = True
    feed(job, [(6, 0), (4, 4_000_000), (2, 8_000_000), (0, 10_000_000)])
    server._JOBS[job.id] = job
    try:
        out = run(server.job_output(job.id, session_tag=TAG))
    finally:
        server._JOBS.pop(job.id, None)
    assert "进度：已传 10000000 / 总量 20000000 字节（50.0%）" in out
    assert "速度：当前 " in out and "剩余约 " in out


def test_remaining_time_is_absent_when_the_transfer_is_complete():
    job = make_job(total=10_000_000)
    feed(job, [(2, 0), (0, 10_000_000)])
    line = server._transfer_status_line(job, 10_000_000, 10_000_000)
    assert line == "速度：已传完，等待校验"


# ---- B2：结束后仍保留平均速度与总耗时 ---------------------------------------

def test_a_finished_job_keeps_its_average_speed_and_total_time():
    job = make_job(total=10_000_000, elapsed=47.6)
    job.finish("wrote 10000000 bytes")
    feed(job, [(5, 0), (0, 10_000_000)])
    line = server._transfer_status_line(job, 10_000_000, 10_000_000)
    assert "传输段平均 2.00 MB/s（10000000 字节 ÷ 5.00 秒）" in line
    assert "作业总耗时 47.6 秒" in line


def test_a_failed_job_reports_where_it_stopped():
    job = make_job(total=10_000_000, elapsed=12.3)
    job.fail(RuntimeError("connection reset"))
    feed(job, [(3, 0), (0, 4_000_000)])
    line = server._transfer_status_line(job, 4_000_000, 10_000_000)
    assert "传输已停止" in line
    assert "传输段平均 1.33 MB/s（4000000 字节 ÷ 3.00 秒）" in line
    assert "作业总耗时 12.3 秒" in line


def test_a_failed_job_that_moved_nothing_says_so():
    job = make_job(total=10_000_000, elapsed=1.0)
    job.fail(RuntimeError("connection reset"))
    line = server._transfer_status_line(job, 0, 10_000_000)
    assert "传输已停止，传输段未产生数据" in line
    assert "作业总耗时 1.0 秒" in line


# ---- 完成行口径：显示的字节数 ÷ 显示的秒数必须等于显示的速度 ----------------

def test_the_finished_line_divides_out_with_the_numbers_it_prints():
    total = 4294967296
    job = make_job(total=total, elapsed=156.2)
    job.finish("wrote 4294967296 bytes")
    now = time.monotonic()
    job.transfer_samples = [(now - 144.66, 0),
                            (now - 72.33, 2147483648),
                            (now, total)]
    line = server._transfer_status_line(job, total, total)
    assert line == (
        "速度：传输段平均 29.69 MB/s（4294967296 字节 ÷ 144.66 秒）；"
        "作业总耗时 156.2 秒（从创建作业算起，含建连与校验）")
    match = re.search(r"传输段平均 ([\d.]+) MB/s（(\d+) 字节 ÷ ([\d.]+) 秒）", line)
    assert match is not None
    shown_rate, shown_bytes, shown_span = (
        match.group(1), int(match.group(2)), float(match.group(3)))
    assert shown_bytes == total
    # 读者拿输出里的字节数除以秒数，得到的正是输出里的速度。
    assert shown_rate == f"{shown_bytes / shown_span / 1e6:.2f}"
    # 作业总耗时是另一个口径，必须明确标出，且比传输段长。
    assert 156.2 > shown_span


def test_trailing_flat_samples_do_not_extend_the_transfer_segment():
    job = make_job(total=100_000_000, elapsed=30.0)
    job.finish("done")
    now = time.monotonic()
    # 前 8 秒传完；之后 10 秒是校验，计数不再增长，不能算进传输段。
    job.transfer_samples = [(now - 18, 0), (now - 10, 100_000_000),
                            (now - 4, 100_000_000), (now, 100_000_000)]
    line = server._transfer_status_line(job, 100_000_000, 100_000_000)
    assert "（100000000 字节 ÷ 8.00 秒）" in line
    assert "12.50 MB/s" in line


def test_a_finished_job_without_samples_admits_sampling_was_insufficient():
    job = make_job(total=1000, elapsed=5.0)
    job.finish("done")
    line = server._transfer_status_line(job, 1000, 1000)
    assert "采样不足，无法计算传输段平均速度" in line
    assert "作业总耗时 5.0 秒" in line


# ---- B3：卡住时速度接近 0，而不是 100% --------------------------------------

def test_flat_samples_read_as_a_stall_not_as_completion():
    job = make_job(total=10_000_000)
    # 前 2 秒走了一半，之后 6 秒一动不动。
    feed(job, [(8, 0), (6, 5_000_000), (4, 5_000_000), (2, 5_000_000), (0, 5_000_000)])
    now = job.transfer_samples[-1][0]
    current, _average, _span = server._transfer_rates(job, 5_000_000, now)
    assert current == 0
    line = server._transfer_status_line(job, 5_000_000, 10_000_000)
    assert "当前 0 B/s" in line and "停滞" in line
    assert "剩余时间无法估算" in line
    assert "100.0%" not in line


# ---- C5：采样已经就绪时，轮询不再新建 CDP 连接 ------------------------------

def test_polling_a_sampled_upload_never_opens_a_cdp_connection(monkeypatch):
    class Boom:
        def __init__(self):
            raise AssertionError("job_output opened a CDP connection")

    monkeypatch.setattr(server, "Page", Boom)
    job = make_job(total=20_000_000)
    job.transfer_sampler_ok = True
    feed(job, [(2, 8_000_000), (0, 10_000_000)])
    done, total = run(server._job_transfer_progress(job))
    assert (done, total) == (10_000_000, 20_000_000)


# ---- B1 / B2：get 方向同样给出速度与终态平均 ---------------------------------

def test_a_slow_download_reports_progress_then_a_final_average(tab, monkeypatch, tmp_path):
    bridge, _term = tab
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

    monkeypatch.setattr(bridge, "_sftpGet", slow_get)

    async def scenario():
        first = await server.get_file(str(src), session=TAB, session_tag=TAG, timeout=10)
        jid = JOB_RE.search(first).group(1)
        mid = ""
        for _ in range(30):
            mid = await server.job_output(jid, session_tag=TAG)
            if "已收 500" in mid and "速度：" in mid:
                break
            await asyncio.sleep(0.1)
        assert "已收 500" in mid and "速度：" in mid
        done = ""
        for _ in range(50):
            done = await server.job_output(jid, session_tag=TAG)
            if "status=done" in done:
                break
            await asyncio.sleep(0.1)
        assert "status=done" in done
        assert "传输段平均" in done and "作业总耗时 " in done

    run(scenario())

# ---- C4：采样 task 随作业结束被取消，不泄漏 ---------------------------------

def test_the_sampler_task_is_cancelled_when_the_job_finishes(tab, monkeypatch, tmp_path):
    bridge, _term = tab
    monkeypatch.setenv(server.JOB_WAIT_ENV, "0.05")
    dst = tmp_path / "upload.bin"
    body = "x" * 4000

    async def slow_put(tid, local_path, remote_path, mode, expected_size, timeout,
                       key=None):
        await asyncio.sleep(1.2)
        Path(remote_path).write_bytes(Path(local_path).read_bytes())
        return {"size": expected_size,
                "md5": hashlib.md5(Path(local_path).read_bytes()).hexdigest()}

    monkeypatch.setattr(bridge, "_sftpPut", slow_put)

    async def scenario():
        first = await server.put_file(str(dst), content=body, session=TAB,
                                      session_tag=TAG, timeout=10)
        assert "job=" in first
        jid = JOB_RE.search(first).group(1)
        job = server._JOBS[jid]
        assert job.transfer_task is not None
        for _ in range(100):
            if job.transfer_task.done():
                break
            await asyncio.sleep(0.05)
        assert job.transfer_task.done(), "作业结束后采样 task 仍在运行"
        assert job.transfer_task.cancelled()

    run(scenario())


def test_a_failed_job_also_stops_its_sampler(tab, monkeypatch, tmp_path):
    bridge, _term = tab
    monkeypatch.setenv(server.JOB_WAIT_ENV, "0.05")

    async def broken_put(tid, local_path, remote_path, mode, expected_size, timeout,
                         key=None):
        await asyncio.sleep(0.8)
        raise RuntimeError("SFTP write failed")

    monkeypatch.setattr(bridge, "_sftpPut", broken_put)

    async def scenario():
        first = await server.put_file(str(tmp_path / "f"), content="x", session=TAB,
                                      session_tag=TAG, timeout=10)
        jid = JOB_RE.search(first).group(1)
        job = server._JOBS[jid]
        assert job.transfer_task is not None
        for _ in range(100):
            if job.transfer_task.done():
                break
            await asyncio.sleep(0.05)
        assert job.transfer_task.done()
        assert job.transfer_task.cancelled()

    run(scenario())


def test_pruned_jobs_do_not_leave_a_sampler_behind():
    async def scenario():
        job = server._Job("put_file", TAG)
        job.direction = "put"
        job.transfer_samples = []
        job.finished = True
        job.finished_at = time.time() - server.JOB_TTL_SECONDS - 5
        job.transfer_task = asyncio.create_task(asyncio.sleep(3600))
        server._JOBS[job.id] = job
        server._prune_jobs()
        await asyncio.wait({job.transfer_task}, timeout=1)
        assert job.id not in server._JOBS
        assert job.transfer_task.done() and job.transfer_task.cancelled()

    run(scenario())


# ---- 并发：同一 tab 上的两个 put 各算各的 -----------------------------------

def test_two_uploads_on_one_tab_sample_their_own_counters(tab, monkeypatch):
    """tmux 托管的 tab 不持 tab 锁，两个 put 可以并行；采样必须按传输键隔离。"""
    bridge, _term = tab
    monkeypatch.setattr(server, "TRANSFER_SAMPLER_DELAY", 0.0)
    monkeypatch.setattr(server, "TRANSFER_SAMPLE_INTERVAL", 0.02)
    bridge.counters = {}
    seen_keys = []

    def keyed_stat(tid, key=None):
        seen_keys.append(key)
        return {"bytes": bridge.counters.get(key, 0), "done": False}

    monkeypatch.setattr(bridge, "_transferStat", keyed_stat, raising=False)

    async def scenario():
        jobs = []
        for total in (1000, 2000):
            job = server._Job("put_file", TAG)
            job.total_bytes = total
            token = server._JOB_CURRENT.set(job)
            try:
                server._job_transfer("put", TAB, total, f"/tmp/{total}")
            finally:
                server._JOB_CURRENT.reset(token)
            jobs.append(job)
        job_a, job_b = jobs
        assert job_a.id != job_b.id
        assert job_a.source["transfer_key"] == job_a.id
        assert job_b.source["transfer_key"] == job_b.id
        bridge.counters[job_a.id] = 111
        bridge.counters[job_b.id] = 222
        try:
            for _ in range(100):
                await asyncio.sleep(0.02)
                a = job_a.transfer_samples[-1][1] if job_a.transfer_samples else -1
                b = job_b.transfer_samples[-1][1] if job_b.transfer_samples else -1
                if a == 111 and b == 222:
                    break
            assert job_a.transfer_sampler_ok and job_b.transfer_sampler_ok
            assert job_a.transfer_samples[-1][1] == 111
            assert job_b.transfer_samples[-1][1] == 222
            assert job_a.id in seen_keys and job_b.id in seen_keys
        finally:
            await server._cancel_transfer_sampler(job_a)
            await server._cancel_transfer_sampler(job_b)

    run(scenario())


def test_put_file_passes_its_job_id_as_the_transfer_key(tab, monkeypatch, tmp_path):
    bridge, _term = tab
    seen = []

    async def keyed_put(tid, local_path, remote_path, mode, expected_size, timeout,
                        key=None):
        seen.append(key)
        data = Path(local_path).read_bytes()
        Path(remote_path).write_bytes(data)
        return {"size": len(data), "md5": hashlib.md5(data).hexdigest()}

    monkeypatch.setattr(bridge, "_sftpPut", keyed_put)
    before = set(server._JOBS)
    run(server.put_file(str(tmp_path / "f"), content="payload", session=TAB,
                        session_tag=TAG, timeout=10))
    new_ids = set(server._JOBS) - before
    assert len(new_ids) == 1
    job = server._JOBS[new_ids.pop()]
    assert seen == [job.id]
    assert job.source["transfer_key"] == job.id


# ---- C6：边界情况不抛异常，也不给出误导性的数字 -----------------------------

def test_zero_total_bytes_does_not_divide_by_zero():
    job = make_job(total=0)
    line = server._transfer_status_line(job, 0, 0)
    assert "总量为 0 字节" in line
    done, total = run(server._job_transfer_progress(job))
    assert (done, total) == (0, 0)


def test_a_single_sample_says_sampling_instead_of_inventing_a_speed():
    job = make_job(total=10_000_000)
    feed(job, [(0, 3_000_000)])
    line = server._transfer_status_line(job, 3_000_000, 10_000_000)
    assert line.startswith("速度：")
    assert "采样中" in line
    assert "MB/s" not in line


def test_an_unavailable_sampler_degrades_instead_of_raising(monkeypatch):
    class DeadPage:
        async def __aenter__(self):
            raise RuntimeError("Termius debug port is not open")

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(server, "Page", DeadPage)
    job = make_job(total=10_000_000)
    job.source.update(tab=TAB, remote="/tmp/x")
    done, total = run(server._job_transfer_progress(job))
    assert (done, total) == (0, 10_000_000)
    line = server._transfer_status_line(job, done, total)
    assert "采样暂不可用" in line


def test_a_dead_sampler_keeps_the_last_known_progress(monkeypatch):
    class DeadPage:
        async def __aenter__(self):
            raise RuntimeError("Termius debug port is not open")

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(server, "Page", DeadPage)
    job = make_job(total=10_000_000)
    job.source.update(tab=TAB, remote="/tmp/x")
    job.transfer_sampler_ok = True
    feed(job, [(30, 4_000_000)])
    done, total = run(server._job_transfer_progress(job))
    assert (done, total) == (4_000_000, 10_000_000)
    line = server._transfer_status_line(job, done, total)
    assert "采样暂不可用" in line


# ---- B5：非传输作业的输出不变 -----------------------------------------------

def test_non_transfer_jobs_gain_no_speed_line():
    job = server._Job("run_command", TAG)
    job.finish("done")
    server._JOBS[job.id] = job
    try:
        out = run(server.job_output(job.id, session_tag=TAG))
    finally:
        server._JOBS.pop(job.id, None)
    assert "速度：" not in out
    assert "进度：" not in out