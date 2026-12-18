#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp==1.27.0", "websockets==17.2"]
# ///
"""Minimal MCP server that drives an already-open Termius session over CDP.

Termius must run with its debug port open:
    open -na Termius --args --remote-debugging-port=9222

Output is filtered before it reaches the model: ANSI stripped, trailing
whitespace and blank runs collapsed, long output capped. Host / keychain
listings are whitelisted field by field -- the Termius renderer holds
decrypted passwords and keys, and none of them are ever returned.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import errno
import hashlib
import json
import math
import os
import base64
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.request
import uuid
from pathlib import Path

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

import websockets
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

# The MCP project version. The release tag (v<version>) and the top CHANGELOG
# heading are checked against this value by .github/workflows/publish.yml; the
# plugin packages keep their own independent versions.
__version__ = "0.5.28"


# ---------- 工具调用时间预算 -------------------------------------------------
# 这份预算与 lib/limits.mjs 共用 limits.json：宿主侧把它当作 MCP 客户端整次调用
# 的硬上限，本文件把它当作「前台最多阻塞多久」。两边各写一个裸数字迟早会改一处
# 漏一处，所以只认同一份文件，并在加载时校验大小关系。
#
# limits.json 是源文件，不在 gitignore 的 runtime/ 里。仓库根一份，两个插件包根
# 各有一份由 sync-runtime.mjs 同步的副本；运行时按候选路径依次查找，缺一个不会
# 影响下一个。
#
# 注意两类时间不是一回事：
#   wait            这次调用在前台等多久，到点就交后台作业（上限 maxWaitSeconds）
#   timeout         作业自己能跑多久（沿用原来的 600 秒上限）
# 交作业之后 MCP 请求已经返回，900 秒的构建也不会再撞上客户端 180 秒的硬超时。


def _limits_candidates() -> tuple[Path, ...]:
    """按优先级列出 limits.json 的可能位置。

    根 server.py：仓库根 / 包根副本。
    插件 runtime/server.py：包根副本 / 同目录旧副本。
    每个候选独立检查，缺失就跳过。
    """
    here = Path(__file__).resolve().parent
    candidates = [here / "limits.json"]
    if here.name == "runtime":
        candidates.append(here.parent / "limits.json")
    candidates += [
        here / "plugins" / "deepseek-harness" / "limits.json",
        here / "plugins" / "claude-code" / "limits.json",
    ]
    return tuple(candidates)


def _read_limits(candidates=None) -> tuple[dict, Path]:
    """读第一份存在的 limits.json；都不存在时把尝试过的路径全部报出来。"""
    tried: list[Path] = []
    for raw in (candidates if candidates is not None else _limits_candidates()):
        path = Path(raw)
        tried.append(path)
        if not path.is_file():
            continue
        try:
            return json.loads(path.read_text(encoding="utf-8")), path
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"limits.json 无法读取或解析：{path}：{exc}") from None
    raise RuntimeError("找不到 limits.json；已尝试："
                       + ", ".join(str(path) for path in tried))


def _limits_path() -> Path:
    return _LIMITS_SOURCE


def _check_tool_limits(data: dict) -> None:
    """MCP 时限必须严格大于插件侧最大前台等待，并留出余量。"""
    timeout = int(data["mcpToolCallTimeoutMs"])
    wait_ms = int(float(data["maxWaitSeconds"]) * 1000)
    margin = int(data["minTimeoutMarginMs"])
    if timeout <= wait_ms + margin:
        raise RuntimeError(
            "limits.json 自相矛盾：mcpToolCallTimeoutMs 必须严格大于 "
            "maxWaitSeconds * 1000 + minTimeoutMarginMs"
            f"（{timeout} <= {wait_ms + margin}）")


_RUNTIME_LIMITS, _LIMITS_SOURCE = _read_limits()
_check_tool_limits(_RUNTIME_LIMITS)

MCP_TOOL_CALL_TIMEOUT_MS = int(_RUNTIME_LIMITS["mcpToolCallTimeoutMs"])
JOB_WAIT_MAX_SECONDS = float(_RUNTIME_LIMITS["maxWaitSeconds"])
JOB_WAIT_MARGIN_MS = int(_RUNTIME_LIMITS["minTimeoutMarginMs"])
JOB_WAIT_DEFAULT_SECONDS = float(_RUNTIME_LIMITS["defaultWaitSeconds"])
JOB_WAIT_ENV = "TERMIUS_TOOL_WAIT_SECONDS"
JOB_TIMEOUT_MAX_SECONDS = 600
JOB_TTL_SECONDS = 2 * 60 * 60
JOB_KEEP_MAX = 256

# 传输进度的后台采样。速度必须来自历史采样：调用方可能第一次 poll 就已经传到 60%，
# 只靠「两次 poll 的差值」算不出可信的当前速度。
TRANSFER_SAMPLE_INTERVAL = 1.0    # 采样周期（秒）
TRANSFER_SAMPLE_WINDOW = 5.0      # 当前速度取最近这段窗口，稀释单次采样的抖动
TRANSFER_SAMPLE_STALE = 4.5       # 窗口内没有新采样就当采样停摆，如实降级
TRANSFER_SAMPLER_DELAY = 0.5      # 启动延迟：几 KB 的小传输不必为采样建 CDP 连接


def _default_wait_seconds() -> float:
    raw = os.environ.get(JOB_WAIT_ENV)
    if raw is None or raw == "":
        return JOB_WAIT_DEFAULT_SECONDS
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(f"{JOB_WAIT_ENV} 必须是秒数，收到 {raw!r}") from None
    if value < 0:
        raise ValueError(f"{JOB_WAIT_ENV} 不能为负数")
    return min(value, JOB_WAIT_MAX_SECONDS)


def _wait_seconds(value: float | None) -> float:
    if value is None:
        return _default_wait_seconds()
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"wait 必须是秒数，收到 {value!r}") from None
    if seconds < 0:
        raise ValueError("wait 不能为负数")
    return min(seconds, JOB_WAIT_MAX_SECONDS)


class _Job:
    """一次已转后台的工具调用。输出、状态、退出码都留在这里，job_output 来取。"""

    def __init__(self, kind: str, tag: str | None) -> None:
        self.id = f"job-{uuid.uuid4().hex[:8]}"
        self.kind = kind
        self.tag = tag
        self.created = time.time()
        self.finished_at: float | None = None
        self.finished = False
        self.exec_status = "running"      # running / done / timeout / error
        self.recorded = False              # 工具是否已经登记过结果状态
        self.rc: int | None = None
        self.body: list[str] = []          # 最近一次抓到的完整输出
        self.final_body: list[str] | None = None
        self.emitted: list[str] = []       # 已经交给调用方的行
        self.label = ""
        self.error: str | None = None
        self.text: str | None = None       # 作业完成时工具原本会返回的整段文本
        self.text_emitted = False
        self.source: dict = {}             # job_output 去哪里抓增量输出
        self.direction: str | None = None  # put / get
        self.total_bytes = 0
        # 传输采样的历史，格式 (time.monotonic(), 已传字节)。job_output 只读这份缓存，
        # 不再在轮询时现问 Termius。
        self.transfer_samples: list[tuple[float, int]] = []
        self.transfer_task: asyncio.Task | None = None
        # 采样器确实读到了 bridge 的计数（而不是 bridge 太旧/打不开）。只有它为真时
        # job_output 才走缓存；否则保持旧的一次性 stat，进度不会冻在第一个采样点。
        self.transfer_sampler_ok = False
        self.transfer_sampler_failed = False

    def elapsed(self) -> float:
        end = self.finished_at if self.finished_at is not None else time.time()
        return max(0.0, end - self.created)

    def finish(self, text: str) -> None:
        self.text = text
        self.finished = True
        self.finished_at = time.time()
        if not self.recorded:
            self.exec_status = "done"

    def fail(self, exc: BaseException) -> None:
        self.error = str(exc) or exc.__class__.__name__
        self.exec_status = "error"
        self.finished = True
        self.finished_at = time.time()


_JOB_CURRENT: contextvars.ContextVar[_Job | None] = contextvars.ContextVar(
    "termius_current_job", default=None)
_JOBS: dict[str, _Job] = {}


def _job_feed(lines: list[str], rc_re: re.Pattern | None = None,
              prompt: str | None = None) -> None:
    """把轮询到的最新输出留一份给 job_output；结束标记和提示符不算正文。"""
    job = _JOB_CURRENT.get()
    if job is None or job.finished:
        return
    cleaned: list[str] = []
    for line in lines or []:
        text = (line or "").rstrip()
        if rc_re is not None and rc_re.match(text.strip()):
            continue
        if prompt is not None and text == prompt:
            continue
        cleaned.append(text)
    while cleaned and not cleaned[-1].strip():
        cleaned.pop()
    job.body = cleaned


def _job_source(**fields) -> None:
    job = _JOB_CURRENT.get()
    if job is None:
        return
    job.source.update({key: value for key, value in fields.items()
                       if value is not None})
    if fields.get("label"):
        job.label = str(fields["label"])


def _job_transfer(direction: str, tab: str, total: int, remote: str,
                  part: str | None = None, label: str | None = None) -> None:
    job = _JOB_CURRENT.get()
    # 采样计数按传输键控：tmux 托管的 tab 上两个 put 可以并行跑在同一条连接上，
    # 共用一个 tab id 会让两个作业的进度互相串台。job id 每作业唯一，且对旧调用方
    # 留了「不传键走 tab id」的退路（见 bridge.js 的 xferSlot）。
    transfer_key = job.id if job is not None else None
    _job_source(direction=direction, tab=tab, total=total, remote=remote,
                part=part, label=label, transfer_key=transfer_key)
    if job is not None:
        job.direction = direction
        job.total_bytes = int(total)
        _start_transfer_sampler(job)


def _job_record_out(out: dict) -> None:
    """工具拿到主命令结果时调用：退出码和最终正文以这里为准。"""
    job = _JOB_CURRENT.get()
    if job is None:
        return
    job.exec_status = str(out.get("status") or "done")
    job.recorded = True
    job.rc = out.get("rc")
    job.final_body = list(out.get("body") or [])


def _job_record_rc(rc: int | None, body: list[str] | None = None) -> None:
    job = _JOB_CURRENT.get()
    if job is None:
        return
    job.exec_status = "done" if rc in (0, None) else "failed"
    job.recorded = True
    job.rc = rc
    if body is not None:
        job.final_body = list(body)


def _job_record_multi(text: str) -> None:
    """run_on_host 一次跑多台主机：全部成功记 exit=0，否则记 1。"""
    job = _JOB_CURRENT.get()
    if job is None:
        return
    match = re.match(r"^(\d+) host\(s\), (\d+) ok, (\d+) failed", text or "")
    job.rc = 0 if match and int(match.group(3)) == 0 else 1
    job.exec_status = "done" if job.rc == 0 else "failed"
    job.recorded = True
    job.final_body = []


async def _job_runner(job: _Job, work) -> str:
    token = _JOB_CURRENT.set(job)
    try:
        try:
            text = await work
        except BaseException as exc:
            job.fail(exc)
            raise
        job.finish(text)
        return text
    finally:
        _JOB_CURRENT.reset(token)
        await _cancel_transfer_sampler(job)


def _job_task_done(task: asyncio.Task) -> None:
    """后台作业的异常已经记在 job.error 里，这里只是取走，避免告警。"""
    if not task.cancelled():
        with contextlib.suppress(Exception):
            task.exception()


def _prune_jobs() -> None:
    now = time.time()

    def discard(job: _Job) -> None:
        # 采样器理论上随作业结束就取消了；被淘汰时再兜一道，绝不留下悬挂任务。
        if job.transfer_task is not None and not job.transfer_task.done():
            job.transfer_task.cancel()
        _JOBS.pop(job.id, None)

    for job_id, job in list(_JOBS.items()):
        if job.finished and now - (job.finished_at or job.created) > JOB_TTL_SECONDS:
            discard(job)
    if len(_JOBS) <= JOB_KEEP_MAX:
        return
    finished = sorted((job for job in _JOBS.values() if job.finished),
                      key=lambda job: job.created)
    for job in finished[:max(0, len(_JOBS) - JOB_KEEP_MAX)]:
        discard(job)


def _job_pending_text(job: _Job, seconds: float) -> str:
    label = job.label or job.kind
    text = (f"[{label}] status=running job={job.id} "
            f"(前台等待 {seconds:g}s 后仍未结束，已转交后台作业)")
    if job.direction:
        text += f"\nSFTP {job.direction} 已转后台：总量 {job.total_bytes} 字节"
    elif job.body:
        text += "\n" + _cap(job.body, MAX_LINES)
    else:
        text += "\n(尚无输出)"
    text += (f"\n(用 job_output(job='{job.id}') 取回自上次查询以来的新增输出、"
             "运行状态和退出码；作业不会因为这次返回而中止)")
    job.emitted = list(job.body)
    return text


async def _dispatch_job(kind: str, tag: str | None, work, wait: float | None) -> str:
    """在前台等 wait 秒；到点仍未结束就立刻返回作业句柄，后台继续跑。
    在阈值内完成的调用原样返回工具结果，调用方感觉不到这层存在。"""
    seconds = _wait_seconds(wait)
    job = _Job(kind, tag)
    _JOBS[job.id] = job
    _prune_jobs()
    task = asyncio.create_task(_job_runner(job, work))
    task.add_done_callback(_job_task_done)
    # 先让同步校验失败（参数错误等）有机会立即冒出来，而不是在 wait=0 时被当成作业。
    await asyncio.sleep(0)
    done, _pending = await asyncio.wait({task}, timeout=seconds)
    if done:
        return task.result()
    return _job_pending_text(job, seconds)


def _job_get(job_id: str, tag: str | None) -> _Job:
    key = (job_id or "").strip()
    job = _JOBS.get(key)
    if job is None:
        raise RuntimeError(f"没有找到作业 {key!r}；它可能已过期或从未创建。")
    if job.tag is not None and tag != job.tag:
        raise RuntimeError(f"作业 {key} 属于 session_tag {job.tag!r}，当前 tag 无权查询。")
    return job


def _job_delta(previous: list[str], current: list[str]) -> list[str]:
    same = 0
    for old, new in zip(previous, current):
        if old != new:
            break
        same += 1
    return current[same:]


def _job_tmux_body(lines: list[str], start: str, mark: str) -> list[str]:
    clean = [ANSI.sub("", line).rstrip() for line in lines or []]
    begin = None
    for index in range(len(clean) - 1, -1, -1):
        if clean[index].strip() == start:
            begin = index
            break
    body = clean[(begin + 1 if begin is not None else 0):]
    rc_re = _rc_re(mark)
    body = [line for line in body if not rc_re.match(line.strip())]
    while body and not body[-1].strip():
        body.pop()
    return body


async def _job_capture(job: _Job) -> list[str] | None:
    """按作业登记的位置抓一次增量输出；抓不到就返回 None，交回最后一次缓存。"""
    source = job.source
    kind = source.get("kind")
    tab = source.get("tab")
    if kind not in ("screen", "tmux") or not tab:
        return None
    try:
        async with Page() as p:
            sessions = await p.call("sessions")
            s = next((item for item in sessions if item["id"] == tab), None)
            if s is None or not s.get("connected") or not s.get("rendered", True):
                return None
            if kind == "screen":
                data = await p.call("read", s["id"], source["start"])
                return _clean(data.get("lines") or [])
            tm = _read_tmux(tab, job.tag)
            if tm is None:
                return None
            lines = await asyncio.wait_for(
                _tmux_capture(p, s, tm, source["pane"]), timeout=5)
            return _job_tmux_body(lines, source["start"], source["mark"])
    except Exception:
        return None


async def _job_transfer_progress(job: _Job) -> tuple[int, int]:
    total = max(0, int(job.total_bytes or 0))
    if job.finished and job.exec_status == "done":
        return total, total
    done = 0
    if job.direction == "get":
        part = job.source.get("part")
        size = None
        if part:
            with contextlib.suppress(OSError):
                size = Path(part).stat().st_size
        if size is not None:
            done = size
            _record_transfer_sample(job, done)
        elif job.transfer_samples:
            # 失败后 part 文件已经被清理；至少报出最后一个采样点，而不是归零。
            done = job.transfer_samples[-1][1]
    elif job.direction == "put":
        if job.transfer_sampler_ok and not job.transfer_sampler_failed \
                and job.transfer_samples:
            # 采样器已经在读了，job_output 只取缓存：不新建 CDP 连接，也不在写流
            # 进行时另起 SFTP 请求。
            done = job.transfer_samples[-1][1]
        else:
            # 降级：Termius 不可用或 bridge 太旧时，沿用改造前的做法——轮询时问一次
            # 远端大小。这条路径只在采样完全用不了时才会走到。
            tab = job.source.get("tab")
            remote = job.source.get("remote")
            if tab and remote:
                try:
                    async with Page() as p:
                        att = await asyncio.wait_for(
                            p.call("sftpStat", tab, remote, 3), timeout=4)
                        done = int(att.get("size") or 0)
                        _record_transfer_sample(job, done)
                except Exception:
                    done = 0
    return max(0, min(done, total)), total


def _record_transfer_sample(job: _Job, bytes_done: int) -> None:
    """记一个 (时刻, 已传字节) 采样点。高频轮询会合并到 200ms 粒度，
    字节数不变时按采样周期留点，用于识别「卡住」而不是把卡住误算成速度。"""
    now = time.monotonic()
    value = max(0, int(bytes_done))
    samples = job.transfer_samples
    if samples:
        last_t, last_b = samples[-1]
        if now - last_t < 0.2:
            samples[-1] = (now, max(last_b, value))
            return
        if value == last_b and now - last_t < TRANSFER_SAMPLE_INTERVAL:
            return
    samples.append((now, value))


def _start_transfer_sampler(job: _Job) -> None:
    if job.transfer_task is not None or job.direction not in ("put", "get"):
        return
    job.transfer_task = asyncio.create_task(_transfer_sampler(job))
    job.transfer_task.add_done_callback(_job_task_done)


async def _cancel_transfer_sampler(job: _Job) -> None:
    task = job.transfer_task
    if task is None or task.done():
        return
    task.cancel()
    await asyncio.wait({task}, timeout=2)


async def _transfer_sampler(job: _Job) -> None:
    """后台持续采样，job_output 只读缓存。

    put 读 bridge 自己累计的已写字节（pipeLocalToSftp 里的 data 监听），只读 JS
    变量，不在传输进行时对同一个 SFTP 连接叠加 stat 请求；get 读本地 part 文件大小，
    完全不碰 CDP。整个作业期间只建一条 CDP 连接。"""
    await asyncio.sleep(TRANSFER_SAMPLER_DELAY)
    if job.direction == "get":
        part = job.source.get("part")
        while True:
            if part:
                with contextlib.suppress(OSError):
                    _record_transfer_sample(job, Path(part).stat().st_size)
            await asyncio.sleep(TRANSFER_SAMPLE_INTERVAL)
    tab = job.source.get("tab")
    if not tab:
        return
    transfer_key = job.source.get("transfer_key")
    try:
        async with Page() as p:
            while True:
                try:
                    stat = await asyncio.wait_for(
                        p.call("transferStat", tab, transfer_key), timeout=4)
                except Exception:
                    stat = None
                if stat is not None:
                    job.transfer_sampler_ok = True
                    _record_transfer_sample(job, stat.get("bytes") or 0)
                await asyncio.sleep(TRANSFER_SAMPLE_INTERVAL)
    except Exception:
        # Termius 关窗/重连：采样降级，job_output 退回旧的一次性 stat 路径，
        # 或如实说明这次拿不到速度；绝不让作业或轮询本身出错。
        job.transfer_sampler_failed = True


def _transfer_rate_text(bps: float) -> str:
    if bps < 1000:
        return f"{bps:.0f} B/s"
    for unit, scale in (("KB/s", 1e3), ("MB/s", 1e6), ("GB/s", 1e9)):
        if bps < scale * 1000 or unit == "GB/s":
            return f"{bps / scale:.2f} {unit}"
    return f"{bps / 1e9:.2f} GB/s"


def _transfer_eta_text(seconds: float) -> str:
    if seconds < 1:
        return "剩余不到 1 秒"
    if seconds < 60:
        return f"剩余约 {seconds:.0f} 秒"
    minutes, sec = divmod(int(round(seconds)), 60)
    if minutes < 60:
        return f"剩余约 {minutes} 分 {sec} 秒" if sec else f"剩余约 {minutes} 分"
    hours, minutes = divmod(minutes, 60)
    return f"剩余约 {hours} 小时 {minutes} 分" if minutes else f"剩余约 {hours} 小时"


def _transfer_rates(job: _Job, done: int, now: float
                    ) -> tuple[float | None, float | None, float]:
    """(当前速度, 平均速度, 当前窗口跨度)，单位字节/秒。

    当前速度取最近 TRANSFER_SAMPLE_WINDOW 秒的采样；平均速度取采样全程。
    采样不足时返回 None，调用方负责给出「采样中/暂不可用」的表述。"""
    samples = list(job.transfer_samples)
    if not samples:
        return None, None, 0.0
    if not job.finished and done > samples[-1][1]:
        samples.append((now, done))
    current = None
    span = 0.0
    last_t, last_b = samples[-1]
    if len(samples) >= 2:
        base_t, base_b = samples[-2]
        for t, b in reversed(samples[:-1]):
            if last_t - t > TRANSFER_SAMPLE_WINDOW:
                break
            base_t, base_b = t, b
        span = last_t - base_t
        if span > 0:
            current = max(0.0, (last_b - base_b) / span)
    average = None
    first_t, first_b = samples[0]
    if last_t - first_t > 0:
        average = max(0.0, (last_b - first_b) / (last_t - first_t))
    if average is None and done > 0:
        elapsed = job.elapsed()
        if elapsed > 0:
            average = done / elapsed
    return current, average, span


def _transfer_finished_span(job: _Job, done: int) -> float | None:
    """完成时的传输段时长：第一个采样点到「计数达到 done」的第一个采样点。

    传输结束后采样器可能还会记几个平点（校验期间字节数不再增长），那段不属于
    传输段，不能算进平均速度的除数。"""
    samples = job.transfer_samples
    if len(samples) < 2:
        return None
    end_t = samples[-1][0]
    for t, b in samples:
        if b >= done:
            end_t = t
            break
    span = end_t - samples[0][0]
    return span if span > 0 else None


def _transfer_status_line(job: _Job, done: int, total: int) -> str:
    """进度行之后的第二行：当前速度、剩余时间，或完成后的传输段平均速度。"""
    now = time.monotonic()
    elapsed = job.elapsed()
    if total <= 0:
        return "速度：总量为 0 字节，无法估算速度"
    current, average, span = _transfer_rates(job, done, now)
    if job.finished:
        # 完成时把两个口径分开写：平均速度的分母是采样到的传输段，作业总耗时
        # 包含建连、校验等传输之外的耗时。两者都保留，且前者自成一个算式。
        stopped = "" if done >= total else "传输已停止，"
        if done <= 0:
            body = "传输段未产生数据"
        else:
            transfer_span = _transfer_finished_span(job, done)
            span_text = f"{transfer_span:.2f}" if transfer_span is not None else ""
            shown_span = float(span_text) if span_text else 0.0
            if shown_span > 0:
                # 速度用「输出里显示的字节数和秒数」反算，读者照着除一遍就能对上。
                rate = _transfer_rate_text(done / shown_span)
                body = f"传输段平均 {rate}（{done} 字节 ÷ {span_text} 秒）"
            else:
                body = "采样不足，无法计算传输段平均速度"
        return (f"速度：{stopped}{body}；作业总耗时 {elapsed:.1f} 秒"
                "（从创建作业算起，含建连与校验）")
    if done >= total:
        return "速度：已传完，等待校验"
    fresh = bool(job.transfer_samples) and (
        now - job.transfer_samples[-1][0] <= TRANSFER_SAMPLE_STALE)
    if not fresh:
        if average is not None:
            return f"速度：采样暂不可用，平均 {_transfer_rate_text(average)}"
        return "速度：采样暂不可用（本次拿不到速度）"
    if current is None:
        if average is not None:
            return f"速度：采样中，平均 {_transfer_rate_text(average)}"
        return "速度：采样中"
    if current == 0:
        if span < 2.0:
            avg_text = f"，平均 {_transfer_rate_text(average)}" if average is not None else ""
            return f"速度：采样中，当前 0 B/s{avg_text}"
        tail = f"，平均 {_transfer_rate_text(average)}" if average is not None else ""
        return f"速度：当前 0 B/s（停滞）{tail}；剩余时间无法估算"
    avg_text = f"，平均 {_transfer_rate_text(average)}" if average is not None else ""
    remaining = max(0, total - done)
    return (f"速度：当前 {_transfer_rate_text(current)}{avg_text}；"
            f"{_transfer_eta_text(remaining / current)}")


def _job_progress_line(done: int, total: int, direction: str | None = None) -> str:
    percent = 100.0 if total <= 0 else done * 100.0 / total
    verb = "已收" if direction == "get" else "已传"
    return f"进度：{verb} {done} / 总量 {total} 字节（{percent:.1f}%）"


def _server_banner() -> str:
    """One load-time trace: which kernel version and which exact file this process
    loaded. DSH and CC may run different runtime copies on the same machine, so the
    absolute path is part of the answer, not decoration."""
    return (f"termius-mcp server {__version__} loaded from "
            f"{Path(__file__).resolve()}")


def _server_stamp() -> str:
    """First line of list_hosts / list_terminal_sessions. The full path is in the
    load banner on stderr; the stamp makes a quick "which code is this?" check cheap."""
    return f"[server {__version__}]"


# stderr is the MCP-safe diagnostic channel: stdout belongs to the protocol. The
# launchers already inherit/capture stderr (Claude Code) or log the process output
# (DSH), so this is the existing log path rather than a new logging framework.
print(_server_banner(), file=sys.stderr, flush=True)

PORT = int(os.environ.get("TERMIUS_CDP_PORT", "9222"))
# Optional URL prefix override. Unset (the normal case) means the main window is
# recognised by the shape of its URL, which is the same on every platform; set it only
# to pin the server to a specific Termius build.
TERMIUS_ORIGIN = os.environ.get("TERMIUS_ORIGIN", "")
MAIN_WINDOW_PATH = "/app.asar/ui-process/src/ui-process/main.html"


def _is_main_window(url: str) -> bool:
    """Termius' primary renderer, not its settings or background process.

    The URL is file:///.../app.asar/ui-process/src/ui-process/main.html?type=primary&id=N
    on macOS and Windows alike, so no install path is baked in. TERMIUS_ORIGIN keeps the
    old prefix match for anyone who set it."""
    if TERMIUS_ORIGIN:
        return url.startswith(TERMIUS_ORIGIN) and "type=primary" in url
    return (url.startswith("file:///") and MAIN_WINDOW_PATH in url
            and "type=primary" in url)


BRIDGE = (Path(__file__).parent / "bridge.js").read_text(encoding="utf-8")
BRIDGE_ID = hashlib.sha1(BRIDGE.encode()).hexdigest()[:12]

ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(\x07|\x1b\\)|\x1b[=>()][0-9A-Za-z]?")
PROMPT_TAIL = re.compile(r"[$#%>❯]\s*$")
# cmd.exe's default prompt is "$P$G": a drive path and ">", with NO trailing space.
# PowerShell's is "PS <path>> " and already passes the trailing-space test above.
CMD_PROMPT = re.compile(r"^(?:[A-Za-z]:\\[^>]*|\\\\[^>]*)>$")
# oh-my-zsh robbyrussell ("➜  ~", "➜  repo git:(main) ✗"). Its prompt ends in a
# directory name, so only a FULL-line match counts: anything typed after it breaks it.
PROMPT_OMZ = re.compile(r"^➜ +\S+( git:\([^)]*\))?( ✗)?$")


# zsh names its continuation prompt after what it is waiting for ("quote> ", "heredoc> ").
# Each one ends in "> " and would otherwise read as an idle shell.
PROMPT_PS2 = re.compile(r"^(quote|dquote|bquote|heredoc(\s+\S+)?|pipe|cmdand|cmdor|cursh"
                        r"|array|math|subst|else|then|do|if|while|for|case|select|repeat"
                        r"|until|func|brace|continue)>\s*$")


def _is_prompt(line: str) -> bool:
    # A line that is nothing but ">"s is bash's and sh's continuation prompt. A real PS1
    # carries something of its own (a user, a host, a path), so this costs nothing and
    # keeps the next command out of an unfinished one.
    stripped = line.strip() if line else ""
    if not line or re.fullmatch(r">+", stripped) or PROMPT_PS2.match(stripped):
        return False
    return bool(PROMPT_TAIL.search(line) or PROMPT_OMZ.match(line))


def _at_prompt(read: dict) -> bool:
    """Cursor is parked right after a prompt: the cursor row's text up to the cursor ends
    in a space, is the end of the (trimmed) prompt line, and that line looks like a prompt.
    Output such as "Downloading... 45%" fails: no space after the symbol."""
    line = ANSI.sub("", read["prompt_line"]).rstrip()
    before = ANSI.sub("", read.get("before_cursor", ""))
    if (_is_prompt(line) and before.endswith(" ")
            and bool(before.strip()) and line.endswith(before.rstrip())):
        return True
    # cmd.exe's default prompt ends at ">" with the cursor immediately after it. Only a
    # line that really is a drive path prompt qualifies; "Done>" from a program does not.
    return bool(CMD_PROMPT.fullmatch(line)) and before.rstrip() == line
MAX_LINES = 200
HINT_TABS = 8

KEYS = {
    "enter": "\r", "tab": "\t", "esc": "\x1b", "backspace": "\x7f",
    "ctrl-c": "\x03", "ctrl-d": "\x04", "ctrl-u": "\x15", "ctrl-l": "\x0c",
    "ctrl-z": "\x1a", "ctrl-r": "\x12",
    "up": "\x1b[A", "down": "\x1b[B", "right": "\x1b[C", "left": "\x1b[D",
    "q": "q", "y": "y", "n": "n",
}

READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
TYPE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True)
EXEC = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True)
CLAIM = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True,
                        openWorldHint=False)
PANEL = ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                        idempotentHint=True, openWorldHint=False)

# The policy every tool shares lives here, not repeated in each tool description: a
# description long enough to bury "it already claimed the tab for you" costs a reader
# who then calls claim_terminal for nothing.
INSTRUCTIONS = """\
Drives an already-open Termius app over its debug port. Termius holds the credentials;
this server never reads or returns one.

Reaching a host
- run_on_host is the one-call path: it connects (or reuses a tab), claims, runs and
  releases, for one host or several. Prefer it over connect_host + claim_terminal +
  run_command + release_terminal.
- connect_host ALREADY CLAIMS the tab it gives you. claim_terminal is only for adopting
  a tab a human or another session opened.
- Only saved hosts, by their exact label, their exact address, or the `#<local_id>` at
  the end of a list_hosts row; no free-form address, and no second window (tabs in
  another main window are invisible to this server).

Tabs and claims
- Pass `session_tag` on every tab tool. The full identity is `(client prefix,
  session_tag)`: the prefix comes from the process environment (`TERMIUS_CLIENT`, else
  `CLAUDECODE` -> cc, `DSH_SESSION_ID` -> dsh, else agent), the tag from the call. Tabs are
  reused and isolated only within the exact pair; two clients using the same tag never
  see, claim, type into, reuse or close each other's tabs. A `.opened`/`.claim` record
  from an older version has no client prefix and is an orphan for every prefix.
- Without `session_tag`, `run_command` / `run_script` (no named tab) and `run_on_host` /
  `put_file` / `get_file` (with a host) use a temporary tab/connection and close it
  immediately, on success or failure; `open_local_tab`, `claim_terminal`,
  `release_terminal`, `read_terminal`, `send_text`, `send_key`, `shell_info`,
  `reset_shell`, `rename_tab`, `close_tab`, `close_all` and `close_extra_tabs` are refused
  because no tag can own the tab. `list_terminal_sessions` without a tag lists only
  user-opened tabs.
- A tab this identity opened and nobody else holds is reused; a tab a human or another
  identity opened is never taken implicitly, and one claimed by another identity is never
  taken at all. Hosts are worked one at a time, so a command cannot land in the wrong tab.
- A claim ends with release_terminal, when its owning identity releases it, or after 15
  idle minutes.
- open_local_tab keeps one PRIMARY tab per identity: the first tab it created. Reuse
  tries the primary first, absolutely; only a busy, blocked or otherwise held primary
  lets another own tab be used, and only when none is usable is a new tab opened (it
  never interrupts a running tab). new_tab=true forces a separate tab. The user's Local
  Terminal is never reused. New tabs are named `<prefix>-<session_tag>` (`cc-` for
  Claude Code, `dsh-` for DSH, `agent-` otherwise), with -2/-3 for more; a reused tab is
  not renamed. rename_tab(session, name) renames an own identity's tab only.
- After each open, this identity's other non-primary tabs that are connected, idle at a
  prompt and not blocked are closed automatically; the result names what was closed and
  what was left, and why. A tab whose title is exactly `<prefix>-<session_tag>` (or that
  plus `-N`) but has no ownership record -- Termius gave it a new id on reconnect -- is
  adopted back as an own tab. A user's tab and another identity's tab are never adopted.
- close_tab closes one tab only if THIS `(client prefix, session_tag)` opened it;
  close_all does the same for all of them, the primary included; close_extra_tabs keeps
  the primary and closes the rest of this identity's tabs only where they are idle and
  unclaimed. A user's tab or another identity's tab is refused, never closed silently.
  run_on_host(close_after=true) closes only the tabs that call itself newly opened.
- Tab ids change when Termius reconnects a host; list_terminal_sessions re-reads them.

Credentials and host keys
- Login uses Termius' saved identity, key and jump hosts. A first-time host-key prompt
  is answered per TERMIUS_HOSTKEY (default "Add and continue"); a CHANGED key is never
  accepted. A login password prompt is not answered: read it and ask the human.
- sudo=true is the one place a secret moves, and Termius types its own saved password
  inside its renderer: it is never read here and never returned. It is answered during
  a `sudo -v` of its own, before your command exists, and only for a line that IS this
  call's prompt marker -- never a program's own "Password:". Your command then runs
  under `sudo -n`, which cannot prompt at all. A refused password is not typed again:
  three tries lock the account on most hosts.

Output costs
- Every result is the output only, with an exit code; the command is not echoed back.
- Output is capped. Reduce on the host (grep, awk, tail, sort | uniq -c, md5sum) rather
  than returning everything; get_file for a whole file, read_terminal(new_only=true)
  when polling.
- run_script and put_file take multi-line text as-is: do not fold a script into one
  command line or base64 it yourself.

Files
- put_file and get_file stream over the tab's existing SSH/SFTP connection: nothing is
  typed into the terminal and there is no 256 KB cap. Password-only hosts work because
  Termius already holds the credentials. run_script still uploads its script through the
  terminal.

Shells
- Each tab's interactive shell is identified at runtime, once, and cached: PowerShell,
  cmd, POSIX (bash/zsh/sh) or fish. It is never inferred from the connection protocol.
- run_command and run_on_host work on all four. put_file and get_file use the SFTP
  channel and need no shell at all. run_script runs POSIX scripts on a POSIX shell; on a
  local PowerShell tab it runs the interpreter the caller names (interpreter= or the
  script's own #! line) from files on this machine, never inline, and refuses when no
  interpreter is named. `sudo=true` needs a POSIX shell.
- shell_info shows what a tab was identified as; reset_shell forgets it and probes again
  (useful after changing the shell inside a tab, e.g. typing `bash` or `wsl.exe`).

tmux hosting
- connect_host, open_local_tab and run_on_host probe tmux after the shell is up. With
  tmux present the tab is attached to one shared session per host, always named `agent`.
  Every client (dsh / cc / agent) uses that same session; its windows carry window- and
  pane-level `@agent_owner` so one client never reuses, rewrites or reclaims another's
  work. Work windows are named `<client-prefix>-<session_tag>` (e.g. `dsh-tmux-mcp`,
  `cc-mti-platform`; `-2`, `-3`, ... for more), and `<prefix>-tmp-<token>` for a
  temporary tab with no tag. A work window left at a legacy name (such as `work`) is
  renamed in place to this format when the tab reconfigures or the next live pane
  snapshot is taken; other clients' windows and the user's windows are never renamed.
  Each work window keeps its first pane as a dashboard (`@agent_state=dashboard`, a
  self-refreshing panel) and holds at most 3 task panes. Commands from run_command
  / run_bash / run_script / run_on_host fill a window in the order left/right, then right
  top/bottom, then left top/bottom; a task that arrives when every window is full opens
  another work window. The dashboard is never allocated, and send_text / send_key refuse
  it. Keep it current with `progress(title, steps, note, session_tag)`: call it when work
  starts, after every completed step and on important results. It only rewrites a state
  file, never types into a pane, and may move the client focus to the dashboard only when
  every attached client is on an agent pane and none typed in the last ~3 seconds.
- Once a tab is hosted in tmux it is a SHARED tab, not an owned one: it is renamed `tmux`
  on this machine or `tmux <address>` on a host, and every identity (dsh / cc, any
  session_tag, any MCP process) joins that same tab instead of keeping a tab of its own.
  A shared tab is found by title before a new tab is ever opened; only a host without tmux
  keeps per-identity `<client-prefix>-<session_tag>` tabs.
- Once a tab is hosted in tmux, orchestration does not read or type the terminal screen:
  a LOCAL tab drives tmux through a subprocess on this machine (wsl.exe inside WSL on
  Windows), and an SSH tab runs the same tmux primitives over Termius' own SSH
  connection (an exec channel Termius already owns). Results are the command's exit
  status and text, not prompt matching or a stable screen. Your own command still goes
  into its task pane through send-keys and stays visible; only the tmux primitives leave
  the terminal. If that channel cannot be established (unsupported protocol, a Termius
  build without exec, tmux unreachable), the old screen-confirmed path is used and the
  result says "已降级" with the reason. That fallback creates a control pane in its own
  window on demand and switches the client to it before typing; while the out-of-band
  channel works, no control pane exists. send_text / send_key / read_terminal use the
  out-of-band channel too in tmux mode. The sudo password prompt is the one place that
  still switches the client to the target pane, because Termius' renderer must type it.
- DO NOT type tmux commands yourself: no `tmux attach`, `tmux new-session`, `send-keys`,
  `capture-pane` or manual window/pane management. Use the tools; the server owns the
  layout and the pane pool.
- A tmux tab is attached, so it looks "busy" and shows pane borders/status bar; that is
  normal. Completion is decided by the exit-code marker (or the out-of-band command's
  exit status), never by a prompt. Seeing the status bar does NOT mean a command has not
  finished.
- A task still running at `timeout` returns the output produced so far and KEEPS its
  pane. Interrupt it with send_key('ctrl-c', pane='%N'), inspect the pool with
  tmux_status, and reclaim idle panes now with tmux_reclaim. Idle panes are reused and
  expire after TERMIUS_TMUX_IDLE_TTL (default 10 minutes).
- No tmux: the tab stays in plain mode and the result says so. Ask the human before
  calling install_tmux (it installs into WSL on Windows and accepts an offline package).
  TERMIUS_TMUX=off disables automatic probing and attaching entirely.
"""

mcp = FastMCP("termius", instructions=INSTRUCTIONS)
# mcp 1.27.0's FastMCP has no `version=` parameter. It wraps a lowlevel Server
# whose `version` is what the MCP initialization handshake reports, so set that.
mcp._mcp_server.version = __version__


# ---------- CDP plumbing ----------------------------------------------------

def _target_ws() -> tuple[str, int]:
    """(websocket url, number of Termius main windows on the port).

    The tools only ever talk to ONE renderer. With several main windows the others'
    tabs are invisible, so the caller must know there is more than one and refuse to
    type. The window is picked by sorted URL so repeated calls hit the same one."""
    try:
        targets = json.load(urllib.request.urlopen(
            f"http://127.0.0.1:{PORT}/json/list", timeout=3))
    except OSError:
        how = (f"Start Termius with --remote-debugging-port={PORT}."
               if sys.platform == "win32" else
               f"Start it with: osascript -e 'quit app \"Termius\"'; open -na Termius "
               f"--args --remote-debugging-port={PORT}")
        raise RuntimeError(f"Termius debug port {PORT} is not open. {how}")
    # Refuse anything that is not Termius' own primary window.
    primary = sorted((t for t in targets if _is_main_window(t.get("url", ""))),
                     key=lambda t: t["url"])
    if not primary:
        raise RuntimeError(f"Port {PORT} is open but no Termius main window is on it.")
    return primary[0]["webSocketDebuggerUrl"], len(primary)


class Page:
    def __init__(self) -> None:
        self.ws = None
        self.n = 0
        self.windows = 1
        self._oob_ready = False

    async def __aenter__(self):
        url, self.windows = _target_ws()
        self.ws = await websockets.connect(url, max_size=64 * 1024 * 1024)
        if await self.eval("window.__kcId || null") != BRIDGE_ID:
            await self.eval(BRIDGE)
            await self.eval(f"window.__kcId = {json.dumps(BRIDGE_ID)}")
        return self

    async def __aexit__(self, *exc):
        await self.ws.close()

    async def eval(self, expr: str):
        self.n += 1
        await self.ws.send(json.dumps({
            "id": self.n, "method": "Runtime.evaluate",
            "params": {"expression": expr, "returnByValue": True, "awaitPromise": True},
        }))
        while True:
            msg = json.loads(await self.ws.recv())
            if msg.get("id") != self.n:
                continue
            res = msg.get("result", {})
            if "exceptionDetails" in res:
                d = res["exceptionDetails"]
                text = (d.get("exception") or {}).get("description") or d.get("text")
                raise RuntimeError(str(text).splitlines()[0])
            return res.get("result", {}).get("value")

    async def call(self, fn: str, *args):
        # bytes 过不了 json.dumps（TypeError: Object of type bytes is not JSON
        # serializable）。按键类参数本来就是单字节控制字符，latin-1 一一对应，
        # 在这里兜一道，免得任何一处忘了转就把整条命令打断在序列化上。
        if fn == "read":
            CDP_STATS["read"] = CDP_STATS.get("read", 0) + 1
        safe = [a.decode("latin-1") if isinstance(a, (bytes, bytearray)) else a
                for a in args]
        return await self.eval(f"window.__kc.{fn}({', '.join(json.dumps(a) for a in safe)})")

    async def oob_exec(self, tab_id: str, script: str, timeout: float) -> dict:
        """Run an orchestration command over Termius' own SSH connection.

        This is the remote out-of-band channel. It is installed from server.py (not
        bridge.js) and only ever receives tmux primitives built here; a user's command
        still goes to a tmux pane through send-keys and stays visible. The helper
        returns {ok, rc, out} or {ok: false, unavailable|sent|timeout, error}; no
        credential or host secret is returned."""
        if not self._oob_ready:
            await self.eval(OOB_BRIDGE)
            self._oob_ready = True
        expr = ("window.__kcOobExec(" + json.dumps(tab_id) + ","
                + json.dumps(script) + ","
                + str(max(1000, int(timeout * 1000))) + ")")
        return await self.eval(expr)


# Counts CDP reads for the acceptance check "a local tmux run never reads the
# terminal screen". Kept module-level so a test or harness can read it without a Page.
CDP_STATS: dict[str, int] = {"read": 0}


# ---------- filtering -------------------------------------------------------

def _clean(lines: list[str]) -> list[str]:
    out, blank = [], False
    for ln in lines:
        ln = ANSI.sub("", ln).rstrip()
        if not ln:
            if blank:
                continue
            blank = True
        else:
            blank = False
        out.append(ln)
    while out and not out[-1]:
        out.pop()
    while out and not out[0]:
        out.pop(0)
    return out


def _cap(lines: list[str], limit: int) -> str:
    if len(lines) <= limit:
        return "\n".join(lines)
    head = limit // 4
    tail = limit - head
    omitted = len(lines) - limit
    return "\n".join(lines[:head] + [f"... [{omitted} lines omitted — aggregate on the "
                                     f"remote side (grep/awk/tail) to see less] ..."] + lines[-tail:])


def _window_warning(page: Page) -> str:
    if page.windows <= 1:
        return ""
    return (f"WARNING: {page.windows} Termius main windows are open; only one is visible "
            "to this server, so tabs in the others are not listed. Close the extra "
            "windows to type.")


async def _resolve(page: Page, session: str | None, strict: bool = False,
                   tag: str | None = None) -> dict:
    # strict = the caller is about to type (or claim). Never type while part of the
    # tab list is invisible: a name that matches one tab here may exist twice.
    if strict and page.windows > 1:
        raise RuntimeError(_window_warning(page) + " Nothing was sent.")
    sessions = await page.call("sessions")
    if not sessions:
        raise RuntimeError("No open Termius session. Open one in Termius first.")
    # IDENTITY SCOPE. A caller sees its own (client prefix, session_tag) tabs and the
    # tabs a human opened; another prefix/tag's tabs, temporary tabs, and pre-tag
    # (legacy) agent tabs do not exist for it. With no tag we intentionally do not
    # filter, because the only callers are internal paths working on a tab they just
    # opened; every public tool checks the tag first.
    if tag:
        sessions = [s for s in sessions if _is_user_tab(s) or _owns_tab(s, tag)]
    if session:
        host_id = re.fullmatch(r"#(\d+)", session.strip())
        if host_id:
            hits = [s for s in sessions
                    if str(s.get("host_local_id")) == host_id.group(1)]
            if len(hits) == 1:
                return hits[0]
            what = "matches several" if hits else "matches no"
            raise RuntimeError(f"{session!r} {what} session. Open: " + _tab_hint(sessions, tag))
        key = session.lower()
        exact = [s for s in sessions
                 if key in (s["id"].lower(), (s["name"] or "").lower(),
                            (s["title"] or "").lower(), (s["address"] or "").lower())]
        hits = exact or [s for s in sessions if s["id"].lower().startswith(key)]
        if len(hits) == 1:
            return hits[0]
        what = "matches several" if hits else "matches no"
        # An id that looks like a tab id but matches nothing is almost always a tab id
        # that has aged out: Termius mints a new one when it reconnects a host, and the
        # old one keeps looking plausible, so say it instead of leaving a lookup to it.
        stale = (not hits and re.fullmatch(r"[0-9a-fA-F]{6,}(-[0-9a-fA-F-]*)?", session))
        hint = (" Tab ids change whenever Termius reconnects a host, so one from earlier "
                "in the conversation goes stale; use a host NAME, or re-read the ids with "
                "list_terminal_sessions." if stale else "")
        raise RuntimeError(f"{session!r} {what} session.{hint} Open: " + _tab_hint(sessions, tag))
    if len(sessions) == 1:
        return sessions[0]
    # Input tools must name the target: falling back to the active tab would send
    # keystrokes to whichever host the human last clicked, with no warning.
    active = [s for s in sessions if s["active"]]
    if not strict and len(active) == 1:
        return active[0]
    raise RuntimeError("Several sessions are open; pass `session`: "
                       + ", ".join(f"{s['name']} ({s['id'][:8]})" for s in sessions))


# ---------- cross-process locks ---------------------------------------------
# One lock per tab, plus a claims mutex and a connect lock. The platforms expose
# different primitives -- flock on POSIX, byte-range locks through msvcrt on Windows --
# but every call site below sees only try / wait / release.

if sys.platform == "win32":
    _LOCK_BYTES = 1

    def _try_lock(fd: int) -> bool:
        """Exclusive lock on the file, or False when another process holds it."""
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, _LOCK_BYTES)
            return True
        except OSError as e:
            if e.errno in (errno.EACCES, errno.EDEADLK, errno.EAGAIN):
                return False
            raise

    def _wait_lock(fd: int) -> None:
        """Exclusive lock, waiting until it is free. msvcrt's LK_LOCK gives up after ten
        seconds, so the waiting is done here."""
        while not _try_lock(fd):
            time.sleep(0.05)

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, _LOCK_BYTES)
else:
    def _try_lock(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False

    def _wait_lock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX)

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


def _unlink_if_unlocked(path: Path) -> bool:
    """Delete a lock file only when no process holds it: unlinking a held lock lets the
    next caller make a fresh file and two callers each believe they hold the tab.
    Windows will not delete a file that is still open -- not even by the process that has
    it open -- so there the check and the delete cannot share a handle; on POSIX they do.
    """
    fd = os.open(path, os.O_RDWR)
    if not _try_lock(fd):
        os.close(fd)
        return False
    if sys.platform != "win32":
        try:
            path.unlink(missing_ok=True)
            return True
        finally:
            _unlock(fd)
            os.close(fd)
    _unlock(fd)
    os.close(fd)
    try:
        path.unlink(missing_ok=True)
        return True
    except OSError:
        return False


# Fixed path, NOT tempfile.gettempdir(): KiroCrew gives every session its own
# TMPDIR, so a TMPDIR-based lock dir would never be shared between sessions.
if sys.platform == "win32":
    _STATE_DIR = (Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
                  / "termius-mcp")
    _DEFAULT_LOCK_DIR, _DEFAULT_FILE_DIR = _STATE_DIR / "locks", _STATE_DIR / "files"
else:
    _DEFAULT_LOCK_DIR = Path(f"/tmp/termius-mcp-locks-{os.getuid()}")
    _DEFAULT_FILE_DIR = Path(f"/tmp/termius-mcp-files-{os.getuid()}")
LOCK_DIR = Path(os.environ.get("TERMIUS_LOCK_DIR", _DEFAULT_LOCK_DIR))
LOCK_WAIT = float(os.environ.get("TERMIUS_LOCK_WAIT", "5"))
# run_command requires the screen to stay unchanged this long before it types.
SETTLE = float(os.environ.get("TERMIUS_SETTLE", "0.3"))
# A POSIX command is typed with these assignments in front of it (shell syntax, not
# `env`, so builtins such as `cd` still run in the tab's own shell). Pagers are what
# turn `git log`, `git diff`, `systemctl status` and `man` into a waiting-for-input
# screen. sudo -n builds its own environment, so the sudo path deliberately does not
# get this prefix (see _pager_guard).
#
# MANPAGER and SYSTEMD_PAGER are deliberately absent. man looks for MANPAGER, then
# PAGER, then its built-in default; systemctl looks for SYSTEMD_PAGER, then PAGER, then
# its built-in default. PAGER=cat already covers both, so dropping the two variables
# loses no coverage and keeps the prefix short enough that the caller's own command
# stays visible on screen. LESS=FRX keeps less itself out of the way: F quits when the
# text fits one screen, R preserves colours, X does not clear the screen on exit.
PAGER_ENV = "PAGER=cat GIT_PAGER=cat LESS=FRX"
# How long a pager gets to react to q / ctrl-c before the next read.
PAGER_WAIT = 0.4
# Lines of the screen kept as evidence when a stuck tab has to be closed.
PAGER_SCREEN_TAIL = 20


# 同一任务已经持有的 tab 锁（(task id, lock path) -> 重入计数）。文件锁不认识
# 「这是同一个调用自己又进来一次」：install_tmux 这类把整段操作放在一把 tab 锁里、
# 内部却还会调用自带加锁的辅助函数（_install_tmux_apply / _tmux_after_connect）的
# 路径。只有显式声明 `shared=True` 的内部辅助函数才享受这次重入；普通调用嵌套
# `_tab_lock` 仍然必须报 busy（既有契约）。
_TAB_LOCK_OWNERS: dict[tuple[int, str], int] = {}


@contextlib.asynccontextmanager
async def _tab_lock(s: dict, wait: float | None = None, shared: bool = False):
    """One input call per tab at a time. Every KiroCrew session spawns its own MCP
    process, so an asyncio.Lock would only cover one of them: use flock on a file per
    tab id, which the kernel releases even if the process dies mid-call. Wait briefly
    (a short send_key finishing), then refuse rather than queue behind a long command.
    Humans typing in Termius are not covered -- this only serialises MCP callers.

    `wait` overrides LOCK_WAIT for the few tmux orchestration bursts (pane allocation)
    that legitimately take longer than a single typed command.

    `shared=True` is for helpers that may run inside a multi-step operation already
    holding this tab (install_tmux): when the SAME asyncio task holds it, acquiring
    again is a no-op instead of deadlocking against itself. An explicit nested
    `_tab_lock` without `shared=True` still refuses with "busy", exactly as before."""
    LOCK_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", s["id"])
    path = LOCK_DIR / f"{safe}.lock"
    key = (id(asyncio.current_task()), str(path))
    if shared and _TAB_LOCK_OWNERS.get(key):
        _TAB_LOCK_OWNERS[key] += 1
        try:
            yield
        finally:
            _TAB_LOCK_OWNERS[key] -= 1
            if not _TAB_LOCK_OWNERS[key]:
                _TAB_LOCK_OWNERS.pop(key, None)
        return
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + (LOCK_WAIT if wait is None else wait)
        delay = 0.01
        while True:
            if _try_lock(fd):
                break
            if loop.time() >= deadline:
                raise RuntimeError(f"session {s['name']} is busy with another input call "
                                   "(run_command / send_key / send_text); nothing was sent. "
                                   "Check with read_terminal and retry.")
            await asyncio.sleep(delay)
            delay = min(0.1, delay * 2)
        _TAB_LOCK_OWNERS[key] = 1
        try:
            yield
        finally:
            _TAB_LOCK_OWNERS.pop(key, None)
            _unlock(fd)
    finally:
        os.close(fd)


@contextlib.asynccontextmanager
async def _tab_lock_try(s: dict):
    """非阻塞版 _tab_lock：拿不到就 yield False，让轮询器跳过这一轮。
    轮询命令等的锁常常被分配/完成命令占着；排队后再执行一条已经过时的轮询只会
    把后面的命令继续往后推。"""
    LOCK_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", s["id"])
    fd = os.open(LOCK_DIR / f"{safe}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if not _try_lock(fd):
            yield False
            return
        try:
            yield True
        finally:
            _unlock(fd)
    finally:
        os.close(fd)


# A tag serialises tab selection/creation: two calls that both decide to "open a new
# tab for tag X" must not create two tabs. The lock file is named from a hash, so a
# caller-supplied tag can never become a path.
@contextlib.asynccontextmanager
async def _tag_lock(tag: str):
    if not tag:
        yield
        return
    LOCK_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    identity = f"{_client_prefix()}\0{tag}".encode("utf-8")
    digest = hashlib.sha256(identity).hexdigest()[:16]
    fd = os.open(LOCK_DIR / f"tag-{digest}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + LOCK_WAIT
        delay = 0.01
        while True:
            if _try_lock(fd):
                break
            if loop.time() >= deadline:
                raise RuntimeError(f"session_tag {tag!r} is busy with another call; "
                                   "nothing was sent. Retry when it finishes.")
            await asyncio.sleep(delay)
            delay = min(0.1, delay * 2)
        try:
            yield
        finally:
            _unlock(fd)
    finally:
        os.close(fd)


SESSION_TAG_MAX = 32
# Everything outside this set would make a tag unsafe as a filename or as part of a
# tab title. The allowed set is deliberately the same one the state files already use.
SESSION_TAG_BAD = re.compile(r"[^A-Za-z0-9._-]")


def _sanitize_session_tag(value: str | None) -> str | None:
    """A caller's tag, or None when nothing usable was supplied.

    `../../etc` becomes `etc`, `a b` becomes `a-b`, and a tag made only of Chinese (or
    only of separators) becomes None. Truncation happens before the final trim so a
    truncated trailing dash cannot survive."""
    if value is None:
        return None
    cleaned = SESSION_TAG_BAD.sub("-", str(value)).strip("-.")[:SESSION_TAG_MAX]
    return cleaned.strip("-.") or None


def _require_tag(tag: str | None, tool: str) -> str:
    if not tag:
        raise RuntimeError(
            f"{tool} 需要 session_tag：未传 session_tag 时无法保持或定位 tab。"
            "请传 session_tag，或改用 run_command/run_script 的一次性临时 tab。")
    return tag


# ---------- tab claims ------------------------------------------------------
# A call-level lock cannot stop session B from slipping a command between two of
# session A's calls (A: `cd /srv/app`, B: `cd /tmp`, A: `rm -rf cache/`). So an
# input tool only works on a tab THIS process has claimed. One MCP process per
# KiroCrew session, so the process is the owner; a claim dies with its process or
# after CLAIM_IDLE seconds without an input call from the owner.

# Longer than run_command's 600 s cap, so a claim cannot expire while its owner's
# command is still running (the timer is refreshed when the call starts).
CLAIM_IDLE = int(os.environ.get("TERMIUS_CLAIM_IDLE", "900"))
OWNER = {"pid": os.getpid(), "token": uuid.uuid4().hex,
         # The per-session scratch dir is the only human-recognisable session handle here.
         "session": Path(os.environ.get("TMPDIR", "?").rstrip("/")).name}


@contextlib.contextmanager
def _claims_mutex():
    LOCK_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(LOCK_DIR / "claims.mutex", os.O_RDWR | os.O_CREAT, 0o600)
    locked = False
    try:
        _wait_lock(fd)                      # held for a file read/write only
        locked = True
        yield
    finally:
        if locked:
            _unlock(fd)
        os.close(fd)


def _claim_path(tab_id: str) -> Path:
    return LOCK_DIR / (re.sub(r"[^A-Za-z0-9_-]", "_", tab_id) + ".claim")


if sys.platform == "win32":
    def _alive(pid: int) -> bool:
        """A live process, without signalling it: on Windows os.kill(pid, 0) TERMINATES
        the process instead of probing it. Access denied still means it is running."""
        if pid <= 0:
            return False
        import ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        open_process = k32.OpenProcess
        open_process.argtypes = (ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong)
        open_process.restype = ctypes.c_void_p
        handle = open_process(0x1000, 0, pid)       # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() == 5     # ERROR_ACCESS_DENIED
        # A terminated process can keep its PID usable while any handle to it is open,
        # so the handle alone says it exists, not that it is running.
        get_exit_code = k32.GetExitCodeProcess
        get_exit_code.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong))
        get_exit_code.restype = ctypes.c_int
        code = ctypes.c_ulong()
        running = bool(get_exit_code(handle, ctypes.byref(code))) and code.value == 259
        k32.CloseHandle.argtypes = (ctypes.c_void_p,)
        k32.CloseHandle(handle)
        return running
else:
    def _alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True


def _read_claim(tab_id: str) -> dict | None:
    """The live claim on a tab, or None if unclaimed / owner gone / idle too long."""
    try:
        c = json.loads(_claim_path(tab_id).read_text())
    except (FileNotFoundError, ValueError):
        return None
    if not isinstance(c, dict):
        return None
    try:
        pid = int(c.get("pid", 0))
        last = float(c.get("last", 0))
    except (TypeError, ValueError):
        return None
    if not _alive(pid) or time.time() - last > CLAIM_IDLE:
        return None
    return c


def _write_json(path: Path, payload: dict, tmp_suffix: str) -> None:
    """Atomic, and 0600 from the moment it exists. These files name the owning session
    and its token: not a credential, but an ownership handle, and no other account on
    the machine has any business reading it."""
    tmp = path.with_suffix(tmp_suffix)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(json.dumps(payload))
    except BaseException:
        os.unlink(tmp)
        raise
    os.replace(tmp, path)


def _write_claim(tab_id: str, since: float | None = None,
                 tag: str | None = None, temp: str | None = None,
                 client: str | None = None) -> None:
    now = time.time()
    if tag and client is None:
        client = _client_prefix()
    payload = {**OWNER, "tag": tag, "temp": temp, "since": since or now,
               "last": now}
    if tag:
        payload["client"] = client
    _write_json(_claim_path(tab_id), payload, ".tmp")


def _opened_path(tab_id: str) -> Path:
    return LOCK_DIR / (re.sub(r"[^A-Za-z0-9_-]", "_", tab_id) + ".opened")


def _mark_opened(tab_id: str, target: dict | None = None,
                 title: str | None = None, tag: str | None = None,
                 temp: str | None = None, client: str | None = None) -> None:
    """Record that a caller opened this tab.

    The full identity is `(client, tag)`: `client` is the process's stable client
    prefix (cc/dsh/agent or TERMIUS_CLIENT) and `tag` is the caller's session_tag. A
    record without `client` is legacy and is owned by no prefix. `temp` marks a one-shot
    tab that no identity owns and that is closed before its call returns. The process
    token is kept as metadata (diagnostics and old-state tolerance), never as an
    ownership test.
    """
    LOCK_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    if tag and client is None:
        client = _client_prefix()
    payload = {"session": OWNER["session"], "token": OWNER["token"],
               "pid": OWNER["pid"], "at": time.time(), "tag": tag,
               "temp": temp}
    if tag:
        payload["client"] = client
    if target is not None:
        payload.update({"host_local_id": target.get("local_id"),
                        "label": target.get("label"),
                        "address": target.get("address")})
    if title:
        payload["title"] = title
    _write_json(_opened_path(tab_id), payload, ".otmp")


def _read_opened(tab_id: str) -> dict | None:
    try:
        opened = json.loads(_opened_path(tab_id).read_text())
    except (FileNotFoundError, ValueError):
        return None
    return opened if isinstance(opened, dict) else None


def _opened_tag(opened: dict | None) -> str | None:
    return (opened or {}).get("tag") or None


def _opened_client(opened: dict | None) -> str | None:
    return (opened or {}).get("client") or None


def _owns_tab(s: dict, tag: str | None = None,
              client: str | None = None) -> bool:
    """True only for a tab opened under this exact (client, session_tag), or one this
    exact identity has joined through the shared tmux record.

    `client` defaults to this process's stable prefix. The process token is not
    consulted: a restarted process with the same client prefix and tag still recognises
    its tabs. A record without a client field is legacy and belongs to no prefix.
    """
    if not tag:
        return False
    if client is None:
        client = _client_prefix()
    if _shared_member(_read_shared(s["id"]), client, tag):
        return True
    opened = _read_opened(s["id"])
    return (_opened_tag(opened) == tag and opened is not None
            and _opened_client(opened) == client)


def _is_user_tab(s: dict) -> bool:
    """No .opened record at all: a tab a human opened. Never reused or closed by us.

    A shared tab joined by another identity has no .opened record either, but it is
    ours to use (the .shared member list says so), so it must not be reported as the
    user's tab."""
    if _read_shared(s["id"]) is not None:
        return False
    return _read_opened(s["id"]) is None


# ---------- tab lifecycle: primary tab and title adoption -------------------
# One tab per identity is the primary work tab: the first one created. It is preferred
# for reuse, and extra idle tabs are closed after an open. The flag lives in the
# .opened record; a record written by an older version has none, and then the earliest
# live tab counts as primary, so old state keeps working without a migration.

def _created_at(opened: dict | None) -> float:
    try:
        return float((opened or {}).get("at", 0))
    except (TypeError, ValueError):
        return 0.0


def _creation_key(s: dict) -> tuple[float, str]:
    return (_created_at(_read_opened(s["id"])), s["id"])


def _opened_primary(opened: dict | None) -> bool:
    return bool((opened or {}).get("primary"))


def _own_tabs(sessions: list[dict], tag: str) -> list[dict]:
    return [s for s in sessions if _owns_tab(s, tag)]


def _pick_primary(sessions: list[dict], tag: str) -> dict | None:
    """This tag's primary tab: the flagged one, else its earliest live tab (old state)."""
    own = sorted(_own_tabs(sessions, tag), key=_creation_key)
    if not own:
        return None
    flagged = [s for s in own if _opened_primary(_read_opened(s["id"]))]
    return (flagged or own)[0]


def _sync_primary(sessions: list[dict], tag: str) -> dict | None:
    """Return the primary tab and persist the flag, legacy records included.

    At most one tab carries `primary`. Closing the primary promotes the earliest
    surviving tab the next time this runs (an open, or a close path)."""
    primary = _pick_primary(sessions, tag)
    if primary is None:
        return None
    for s in sessions:
        if not _owns_tab(s, tag):
            continue
        opened = _read_opened(s["id"])
        if opened is None:
            continue
        want = s["id"] == primary["id"]
        if _opened_primary(opened) != want:
            if want:
                opened["primary"] = True
            else:
                opened.pop("primary", None)
            _write_json(_opened_path(s["id"]), opened, ".otmp")
    return primary


def _tab_title(s: dict) -> str:
    """The tab's visible title. Termius exposes `title`; `name` is the host label (or,
    for a local tab, the same title), and is only the fallback."""
    for key in ("title", "name"):
        value = s.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _tab_title_matches(title: str, tag: str) -> bool:
    """TRUE only for exactly `<prefix>-<tag>` or `<prefix>-<tag>-N` with N >= 2.

    A fuzzy or prefix match is not enough: a user's tab, an older agent tab whose name
    merely starts the same way, and another identity's tab must never look like ours."""
    base = f"{_client_prefix()}-{tag}"
    if title == base:
        return True
    return re.fullmatch(re.escape(base) + r"-([2-9]|[1-9][0-9]+)", title) is not None


def _orphan_titles(live: set[str], tag: str) -> dict[str, dict]:
    """This identity's records for tabs Termius no longer lists, keyed by title.

    A reconnect gives a tab a new id and leaves its old record behind. Carrying that
    record's `at` and primary flag onto the adopted tab keeps creation order and which
    tab is primary stable across the reconnect."""
    out: dict[str, dict] = {}
    try:
        files = list(LOCK_DIR.glob("*.opened"))
    except OSError:
        return out
    for path in files:
        if path.stem in live:
            continue
        try:
            rec = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(rec, dict) or rec.get("temp"):
            continue
        if _opened_tag(rec) != tag or _opened_client(rec) != _client_prefix():
            continue
        title = rec.get("title")
        if not isinstance(title, str) or not _tab_title_matches(title.strip(), tag):
            continue
        title = title.strip()
        prev = out.get(title)
        if prev is None or _created_at(rec) < _created_at(prev):
            out[title] = rec
    return out


def _adoptable(s: dict, tag: str) -> bool:
    """A tab with this identity's exact title but no usable ownership record.

    A `Local Terminal` (or any title that is not the exact pattern), another live
    identity's recorded tab, and a tab another tag is using right now are excluded."""
    opened = _read_opened(s["id"])
    if opened is not None:
        if opened.get("temp"):
            return False
        # Another (client prefix, tag) owns it: never taken, whatever the title says.
        if _opened_tag(opened) and _opened_client(opened):
            return False
    claim = _read_claim(s["id"])
    if claim and not _mine(claim, tag):
        return False
    return _tab_title_matches(_tab_title(s), tag)


def _adopt_tab(s: dict, tag: str, title: str, source: dict | None,
               fallback_at: float) -> None:
    _mark_opened(s["id"], title=title, tag=tag)
    opened = _read_opened(s["id"])
    if opened is None:
        return
    if source is not None:
        try:
            opened["at"] = float(source["at"])
        except (KeyError, TypeError, ValueError):
            opened["at"] = fallback_at
        if source.get("primary"):
            opened["primary"] = True
        for key in ("host_local_id", "label", "address"):
            if source.get(key) is not None:
                opened[key] = source[key]
    else:
        # Unknown creation time: keep the order Termius lists the tabs in, which is
        # the order they were opened.
        opened["at"] = fallback_at
    _write_json(_opened_path(s["id"]), opened, ".otmp")


def _adopt_titled_tabs(sessions: list[dict], tag: str) -> list[dict]:
    """Adopt this identity's titled tabs whose id changed (record missing or stale).

    Runs before reuse/cleanup so a reconnected tab is recognised instead of ignored.
    Must be called before the marker sweep, which deletes the orphan records that
    donate `at` / primary."""
    live = {s["id"] for s in sessions}
    orphans = _orphan_titles(live, tag)
    adopted = []
    for i, s in enumerate(sessions):
        if _owns_tab(s, tag) or not _adoptable(s, tag):
            continue
        title = _tab_title(s)
        source = _read_opened(s["id"]) or orphans.get(title)
        _adopt_tab(s, tag, title, source, time.time() + i * 1e-6)
        adopted.append(s)
    return adopted


def _forget_tab(tab_id: str) -> None:
    """Remove the per-tab state files after a successful close, so a later connect_host
    cannot reuse a dead tab or inherit its claim/shell/dirty state."""
    for path in (_opened_path(tab_id), _claim_path(tab_id), _dirty_path(tab_id),
                 _shell_path(tab_id), _tmux_path(tab_id), _shared_path(tab_id),
                 _tmux_gate_path(tab_id), _tmux_plain_path(tab_id)):
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)
    with contextlib.suppress(OSError):
        safe = re.sub(r"[^A-Za-z0-9_-]", "_", tab_id)
        _unlink_if_unlocked(LOCK_DIR / f"{safe}.lock")
    _LAST_ROW.pop(tab_id, None)
    _LAST_RECLAIM.pop(tab_id, None)
    for key in [k for k in _LAST_OOB if k[0] == tab_id]:
        _LAST_OOB.pop(key, None)


def _write_opened_title(tab_id: str, title: str) -> None:
    opened = _read_opened(tab_id)
    if opened is not None:
        opened["title"] = title
        _write_json(_opened_path(tab_id), opened, ".otmp")


def _session_short_id(raw: str) -> str:
    """The first 8 alphanumerics of a client session id. DSH prefixes its value with
    `session-`, so that prefix is dropped before taking the short form."""
    raw = re.sub(r"^session-", "", str(raw or ""), flags=re.IGNORECASE)
    clean = re.sub(r"[^A-Za-z0-9]", "", raw)
    return (clean or uuid.uuid4().hex)[:8]


def _client_tag() -> tuple[str, str]:
    """(prefix, short id) for this MCP process's client environment.

    TERMIUS_CLIENT names the client explicitly and wins. Without it: CLAUDECODE means a
    bare Claude Code launch (DSH starts Claude Code as a child, so CC is checked before
    DSH), and DSH_SESSION_ID is used when the harness passes it through. The session-id
    variable is only trusted when its matching harness flag is present: an inherited
    CLAUDE_CODE_SESSION_ID must not override an explicit DSH session, or a test process
    that merely has both in its environment."""
    forced = re.sub(r"[^A-Za-z0-9._-]+", "-",
                    os.environ.get("TERMIUS_CLIENT") or "").strip("-.")
    if os.environ.get("CLAUDECODE"):
        default = "cc"
        short = _session_short_id(os.environ.get("CLAUDE_CODE_SESSION_ID")
                                  or OWNER["token"])
    elif os.environ.get("DSH_SESSION_ID"):
        default = "dsh"
        short = _session_short_id(os.environ["DSH_SESSION_ID"])
    else:
        default = "agent"
        short = _session_short_id(OWNER["token"])
    return forced or default, short


def _client_prefix() -> str:
    return _client_tag()[0]


def _base_tab_title(host: str | None = None, tag: str | None = None) -> str:
    """`<prefix>-<session_tag>`, plus a host slug for remote tabs.

    With no tag this keeps the old process-identity title used by callers that have not
    moved to tags yet; tagged tabs always use the caller's tag and never the process id.
    """
    if tag:
        title = f"{_client_prefix()}-{tag}"
    else:
        prefix, short = _client_tag()
        title = f"{prefix}-{short}"
    if host:
        slug = re.sub(r"[^A-Za-z0-9._-]+", "-", str(host)).strip("-")[:48]
        if slug:
            title += f"-{slug}"
    return title[:80]


def _temp_tab_title(host: str | None = None) -> str:
    """A visibly temporary title. It uses this process's short token and a per-call
    nonce, not a caller tag, so it can never be mistaken for (or collide with) a tag's
    work tab or another concurrent temporary call."""
    title = f"{_client_prefix()}-tmp-{OWNER['token'][:8]}-{uuid.uuid4().hex[:4]}"
    if host:
        slug = re.sub(r"[^A-Za-z0-9._-]+", "-", str(host)).strip("-")[:48]
        if slug:
            title += f"-{slug}"
    return title[:90]


async def _next_tab_title(p: Page, host: str | None = None,
                          tag: str | None = None) -> str:
    """A title for a NEW tab, unique among this identity's live remembered titles.

    The first one is `<prefix>-<tag>`, the second `...-2`, and so on. Stale .opened
    files for tabs Termius no longer has are ignored, so reopening after a user closed an
    agent tab starts at the base name again. A legacy record without a client prefix is
    ownerless and does not consume a title in this identity's sequence."""
    base = _base_tab_title(host, tag)
    titles = set()
    for s in await p.call("sessions"):
        opened = _read_opened(s["id"]) or {}
        title = opened.get("title")
        if tag is None or _owns_tab(s, tag):
            if isinstance(title, str) and title:
                titles.add(title)
            continue
        # A live tab this identity would adopt (its record is missing after a reconnect)
        # still occupies its title; picking it again would create two identical names.
        visible = _tab_title(s)
        if visible and _tab_title_matches(visible, tag):
            titles.add(visible)
    title = base
    n = 2
    while title in titles:
        title = f"{base}-{n}"
        n += 1
    return title[:90]


async def _rename_tab(p: Page, s: dict, title: str) -> None:
    """Set a tab's visible title (the UPDATE_TAB_TITLE action needs the tab path, which
    the bridge resolves from the terminal id) and remember it in the ownership record."""
    await p.call("renameTab", s["id"], title)
    _write_opened_title(s["id"], title)


# ---------- shared titles ----------------------------------------------------
# 共享 tab 的标题不再编码身份，而是编码“这块屏属于谁”：本地是 tmux，远程按主机地址
# 区分。身份（client/tag）改为写在 .shared 的 members 里，标题因此可以被多个客户端
# 共同认领。40 的长度上限来自终端 tab 栏：更长的标题会被 Termius 截断，匹配就失效。
SHARED_TITLE_MAX = 40


def _scope_is_local(scope) -> bool:
    """Whether a scope describes this machine.

    Internal callers pass `{"scope": "local"}` or `{"scope": "host", ...}`; a raw
    `_resolve_ref` target has no `scope` key but does carry host fields, and the
    literal string "local" is accepted too. Everything else is a host.
    """
    if isinstance(scope, dict):
        kind = scope.get("scope")
        if kind:
            return kind == "local"
        return not any(scope.get(k) for k in
                       ("host_local_id", "local_id", "address", "label"))
    return not scope or str(scope).strip().lower() == "local"


def _shared_scope_title(scope) -> str:
    """`tmux` for the local machine, `tmux <地址>` for a host.

    The slug rule is the one `_base_tab_title` uses for host titles, address first:
    a label can be renamed or shared by two hosts, an address identifies the machine.
    标题里用空格而不是连字符：`tmux 10.168.4.160` 一眼就能和用户自己起的名字区分开。
    """
    if _scope_is_local(scope):
        return "tmux"
    if isinstance(scope, dict):
        host = str(scope.get("address") or scope.get("label") or "")
    else:
        host = str(scope)
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", host).strip("-")
    slug = slug[:SHARED_TITLE_MAX - len("tmux ")].rstrip("-")
    return f"tmux {slug}"[:SHARED_TITLE_MAX] if slug else "tmux"


def _shared_title_matches(title: str, base: str) -> bool:
    """`base`, or `base-2` / `base-3` ... -- the same suffix rule as `_tab_title_matches`.

    A prefix or fuzzy match is not enough: `tmux-other` or `tmuxweb` is another tab,
    and `tmux-1` is not a suffix this server ever hands out.
    """
    if title == base:
        return True
    return re.fullmatch(re.escape(base) + r"-([2-9]|[1-9][0-9]+)", title) is not None


def _shared_title_rank(title: str, base: str) -> int:
    """1 for base, N for base-N. Used to pick the lowest-numbered candidate."""
    if title == base:
        return 1
    m = re.fullmatch(re.escape(base) + r"-([2-9]|[1-9][0-9]+)", title)
    return int(m.group(1)) if m else 10 ** 9


async def _next_shared_title(p: Page, base: str) -> str:
    """The first shared title no live tab is showing. Stale records are ignored: the
    title is a property of a tab that exists right now."""
    titles = {_tab_title(s) for s in await p.call("sessions")}
    title, n = base, 2
    while title in titles:
        title = f"{base}-{n}"
        n += 1
    return title[:90]


# ---------- dirty tabs ------------------------------------------------------
# A command that did not come back to a marker leaves the tab in an unknown state: the
# shell may be at a continuation prompt, a program may still own the foreground, or the
# marker may simply have been swallowed by a comment. The next line typed into that tab
# can run somewhere nobody meant it to, so the tab is blocked until a human-visible
# interrupt (ctrl-c) is seen to return it to a clean prompt. The marker is a file, not
# process memory, because every KiroCrew session has its own MCP process and a tab is
# reused across them.
def _dirty_path(tab_id: str) -> Path:
    return LOCK_DIR / (re.sub(r"[^A-Za-z0-9_-]", "_", tab_id) + ".dirty")


def _mark_dirty(tab_id: str, reason: str, pager: bool = False) -> None:
    LOCK_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    _write_json(_dirty_path(tab_id),
                {"reason": reason, "pager": bool(pager), "at": time.time()}, ".dtmp")


def _dirty_info(tab_id: str) -> dict | None:
    try:
        info = json.loads(_dirty_path(tab_id).read_text())
    except (FileNotFoundError, ValueError):
        return None
    return info if isinstance(info, dict) else None


def _dirty_reason(tab_id: str) -> str | None:
    info = _dirty_info(tab_id)
    return info.get("reason") if info else None


def _dirty_pager(tab_id: str) -> bool:
    return bool((_dirty_info(tab_id) or {}).get("pager"))


def _clear_dirty(tab_id: str) -> None:
    _dirty_path(tab_id).unlink(missing_ok=True)


def _dirty_message(s: dict, reason: str, pager: bool = False) -> str:
    """The way out depends on what is on screen. A pager ignores ctrl-c by design, so
    telling the caller to send it would leave the tab blocked forever."""
    short = s["id"][:8]
    if pager:
        key_hint = (f"Send send_key('q', session='{short}') to quit the pager: ctrl-c is "
                    "ignored inside less. ")
    else:
        key_hint = f"Send send_key('ctrl-c', session='{short}') to interrupt it. "
    return (f"tab {s['name']} is blocked: {reason}. Nothing was typed. {key_hint}"
            "Every later run_command / run_script that gets stuck will try the same "
            "escape automatically, and a tab this session_tag opened may be closed if "
            "that fails. You can also "
            f"close_tab(session='{short}', session_tag=...) yourself.")


def _raise_if_dirty(s: dict) -> None:
    info = _dirty_info(s["id"])
    if info and info.get("reason"):
        raise RuntimeError(_dirty_message(s, info["reason"], bool(info.get("pager"))))


# ---------- shell identity ---------------------------------------------------
# The interactive shell is a property of the TAB, not of Termius' connection protocol:
# a local tab is PowerShell on a default Windows install, bash when Termius is pointed at
# wsl.exe, cmd when it is pointed at cmd.exe, and an SSH host can end anywhere too. The
# only trustworthy answer is the one the shell itself gives, so the first command typed
# into a tab probes it and the answer is cached on disk next to the tab's other markers
# (another MCP process may use the same tab later and must not probe it again).
SHELL_KINDS = ("posix", "powershell", "cmd", "fish")
SHELL_PROBE_TIMEOUT = float(os.environ.get("TERMIUS_SHELL_PROBE_TIMEOUT", "12"))
SHELL_FISH_TIMEOUT = 5.0
SHELL_CLEAN_TIMEOUT = 5.0
# A probe is one short command plus one line of output. If a tab's buffer says the probe
# used far more rows than that, do not erase an unbounded part of the user's screen.
SHELL_CLEAN_MAX_ROWS = 40


def _shell_path(tab_id: str) -> Path:
    return LOCK_DIR / (re.sub(r"[^A-Za-z0-9_-]", "_", tab_id) + ".shell")


def _read_shell(tab_id: str) -> dict | None:
    try:
        info = json.loads(_shell_path(tab_id).read_text())
    except (FileNotFoundError, ValueError):
        return None
    if not isinstance(info, dict) or info.get("kind") not in SHELL_KINDS + ("unknown",):
        return None
    return info


def _write_shell(tab_id: str, info: dict) -> None:
    LOCK_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    _write_json(_shell_path(tab_id), info, ".shtmp")


def _clear_shell(tab_id: str) -> None:
    _shell_path(tab_id).unlink(missing_ok=True)


def _shell_name(info: dict) -> str:
    kind = info.get("kind") or "unknown"
    family = info.get("family")
    version = info.get("version")
    if kind in ("posix", "fish") and family:
        return family + (f" {version}" if version else "")
    return kind


def _unknown_shell_message(s: dict, reason: str, evidence: str = "") -> str:
    seen = f" The shell said: {evidence}" if evidence else ""
    return (f"could not identify the shell in tab {s['name']} ({s['id'][:8]}): {reason}."
            f"{seen} Nothing was run and the result was cached, so the next command will "
            "fail the same way instead of typing into an unknown shell again. Fix the tab "
            f"(or use a supported shell), then call reset_shell(session='{s['id'][:8]}') "
            "to probe it again.")


def _mine(c: dict | None, tag: str | None = None,
          client: str | None = None) -> bool:
    """Whether a live claim belongs to this exact (client, tag). No process-token
    comparison: one MCP process may serve several identities, and a restarted process
    with the same client prefix and tag still owns its claims. A claim without a client
    field is legacy and belongs to no prefix."""
    if not tag or not c:
        return False
    if client is None:
        client = _client_prefix()
    return c.get("tag") == tag and c.get("client") == client


def _tab_hint(sessions: list[dict], tag: str | None = None) -> str:
    """Name a few candidate tabs, not every one of them. A vault worked for a while has
    dozens of tabs open, and spelling them all out turns one wrong id into a wall of
    text -- the cost this server exists to avoid. This tag's own tabs come first."""
    ordered = sorted(sessions, key=lambda s: not _owns_tab(s, tag))
    shown = ordered[:HINT_TABS]
    out = ", ".join(f"{s['name']} ({s['id'][:8]})" for s in shown)
    rest = len(ordered) - len(shown)
    return out + (f", and {rest} more (list_terminal_sessions)" if rest else "")


def _describe(c: dict) -> str:
    tag = c.get("tag")
    client = c.get("client")
    identity = (f"client {client!r}, session_tag {tag!r}, "
                if tag and client else f"session_tag {tag!r}, " if tag else "")
    return (f"session {c.get('session')} ({identity}pid {c.get('pid')}), "
            f"idle {int(time.time() - c['last'])}s of {CLAIM_IDLE}s")


async def _close_tab_now(p: Page, s: dict, tag: str | None = None,
                         require_idle: bool = False,
                         require_unclaimed: bool = False) -> None:
    """Close one tab through Termius' own tab-bar callback, then forget its state.
    A claim by another tag refuses the close. `tag=None` is the temporary-tab path: any
    claim at all refuses it, because a temporary tab belongs to no tag.

    `require_idle` re-checks, inside the tab lock, that nothing is running and the tab
    is not blocked; the automatic convergence uses it so a command that started between
    the caller's look and this close is never pulled away.

    `require_unclaimed` refuses even a claim of the caller's own tag: `close_after`
    uses it so a tab that a concurrent call has just reused is never closed under it."""
    async with _tab_lock(s, shared=True):
        claim = _read_claim(s["id"])
        if require_unclaimed and claim:
            raise RuntimeError(
                f"tab {s['name']} ({s['id'][:8]}) was claimed by {_describe(claim)} "
                "after this call released it; a concurrent call is using it, so it was "
                "left open")
        if claim and not _mine(claim, tag):
            raise RuntimeError(f"tab {s['name']} is claimed by {_describe(claim)}; refusing "
                               "to close it")
        if require_idle:
            reason = _dirty_reason(s["id"])
            if reason:
                raise RuntimeError(f"blocked: {reason}")
            tm = _read_tmux(s["id"], tag)
            if tm:
                try:
                    busy = await _tmux_busy_panes(p, s, tm, locked=True)
                except Exception as e:
                    raise RuntimeError(f"tmux 状态无法确认（{e}）") from e
                if busy:
                    raise RuntimeError("a task is still running in tmux pane(s) "
                                       + ", ".join(x["id"] for x in busy))
            elif not _at_prompt(await p.call("read", s["id"])):
                raise RuntimeError("a command is running in it (not at a shell prompt)")
        tm = _read_tmux(s["id"], tag)
        if tm:
            # 关闭前收敛：空闲 pane 清掉；还有任务在跑就保留会话（不杀 busy）。
            with contextlib.suppress(Exception):
                await _tmux_cleanup(p, s, tm, kill_session=True, locked=True)
        await p.call("closeTab", s["id"])
    _forget_tab(s["id"])


async def _close_tabs(sessions: list[dict], p: Page | None = None,
                      tag: str | None = None,
                      require_unclaimed: bool = False) -> tuple[int, list[str]]:
    """(closed count, errors) for tabs owned by `tag`. Non-owned tabs are never closed.
    A tab that is already gone or claimed by another tag is an explicit error.
    `require_unclaimed` also refuses a tab a concurrent call of the same tag is using."""
    if p is None:
        async with Page() as page:
            return await _close_tabs(sessions, page, tag,
                                     require_unclaimed=require_unclaimed)
    closed, errors = 0, []
    closed_ids: set[str] = set()
    for s in sessions:
        if not _owns_tab(s, tag):
            errors.append(f"{s['name']} ({s['id'][:8]}): not opened by this session "
                              f"(session_tag {tag!r})")
            continue
        try:
            await _close_tab_now(p, s, tag, require_unclaimed=require_unclaimed)
        except Exception as e:
            errors.append(f"{s['name']} ({s['id'][:8]}): {e}")
        else:
            closed += 1
            closed_ids.add(s["id"])
    if tag and closed_ids:
        try:
            remaining = await p.call("sessions")
        except Exception:
            remaining = [x for x in sessions if x["id"] not in closed_ids]
        _sync_primary(remaining, tag)     # closing the primary promotes the earliest
    return closed, errors


async def _converge_extra_tabs(p: Page, sessions: list[dict], tag: str,
                               keep: set[str]) -> tuple[list[dict], list[str]]:
    """Close this tag's idle extra tabs, never touching `keep` (the primary and the tab
    the caller just used). A tab that is disconnected, blocked, busy or held by another
    live tag is left alone and reported with the reason."""
    closed, kept = [], []
    for s in sessions:
        if s["id"] in keep or not _owns_tab(s, tag):
            continue
        if _read_shared(s["id"]) is not None:
            # 共享 tab 是别的身份也要用的屏，自动收敛绝不能把它关掉。
            kept.append(f"{s['name']} ({s['id'][:8]}): shared tab")
            continue
        if not s.get("connected"):
            kept.append(f"{s['name']} ({s['id'][:8]}): not connected")
            continue
        try:
            await _close_tab_now(p, s, tag, require_idle=True)
        except Exception as e:
            kept.append(f"{s['name']} ({s['id'][:8]}): {e}")
        else:
            closed.append(s)
    return closed, kept


def _convergence_note(adopted: list[dict], closed: list[dict],
                      kept: list[str]) -> str:
    bits = []
    if adopted:
        bits.append(f"re-adopted {len(adopted)} tab(s) after Termius changed their id")
    if closed:
        bits.append("closed " + str(len(closed)) + " extra idle tab(s): "
                    + ", ".join(f"{s['name']} ({s['id'][:8]})" for s in closed))
    if kept:
        bits.append("left open: " + "; ".join(kept))
    return ("; " + "; ".join(bits)) if bits else ""


def _require_claim(s: dict, tag: str | None = None) -> None:
    """Refuse input unless this tag holds the tab; refresh the idle timer.

    A shared-tab member is allowed to take over another identity's claim (E1); a
    non-shared tab still refuses exactly as before."""
    with _claims_mutex():
        c = _read_claim(s["id"])
        if not _mine(c, tag) and not _is_shared_member(s, tag):
            who = f"claimed by {_describe(c)}" if c else "not claimed"
            raise RuntimeError(f"session {s['name']} is {who}; nothing was sent. "
                               "Call claim_terminal first"
                               + (" or wait for it to be released." if c else "."))
        _write_claim(s["id"], c["since"] if c else None, tag)


def _touch_claim(s: dict, tag: str | None = None) -> None:
    """Refresh the idle timer for a claim this identity holds.

    A shared-tab member also refreshes (or takes over) a claim another identity left
    behind: membership means this identity may hold the tab (E1)."""
    with _claims_mutex():
        c = _read_claim(s["id"])
        if _mine(c, tag) or _is_shared_member(s, tag):
            _write_claim(s["id"], c["since"] if c else None, tag)


# A per-tab marker is named after a Termius tab id (a uuid); claims.mutex and
# connect.lock are not and must survive the sweep.
TAB_STEM = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F-]{4,}$")

# 调用方读完 tab 列表的时间点，供紧接着的 _sweep_markers 使用。走 ContextVar 而不是
# 关键字参数：legacy 测试把 _sweep_markers 换成了只认 (sessions, partial, tag) 的包装。
_SWEEP_SINCE: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "kc_sweep_since", default=None)


def _marker_before(path: Path, since: float | None) -> bool:
    """Whether `path` existed before the caller's tab-list snapshot.

    A file written after the snapshot belongs to a tab that appeared after the list was
    read -- another caller is opening it right now. Its stat can race with that writer,
    so a failure to stat means "not safely older"."""
    if since is None:
        return True
    try:
        return path.stat().st_mtime < since
    except OSError:
        return False


def _claim_refreshed(claim: dict, since: float) -> bool:
    """Whether a live claim was last touched after the snapshot.

    Then the tab is being worked in right now (a same-tag call refreshes the claim's
    `last` on every command), even if the tab appeared before the snapshot."""
    last = claim.get("last")
    return isinstance(last, (int, float)) and last > since


def _sweep_markers(sessions: list[dict], partial: bool = False,
                   tag: str | None = None, since: float | None = None) -> None:
    """Delete markers for tabs Termius no longer has. Nothing expires these files on its
    own: a session that ends leaves its .opened and .lock behind, and they accumulate
    (63 files, some two days old, before this existed). Best effort -- a sweep must never
    fail the call it is folded into.

    `partial` means the tab list is known to be incomplete (more than one Termius main
    window), and then nothing is swept: a tab that is alive in the window this server
    cannot see looks exactly like a tab that is gone.

    A live claim for a gone tab is left alone unless it carries this call's tag: it may
    have been opened after the list was read, by a caller that is working in it now.
    `since` is that list's snapshot time: a marker written afterwards belongs to a tab
    another caller is opening right now (concurrent connect_host calls no longer hold a
    shared tag lock), so it is never swept even when its claim carries this tag."""
    if partial:
        return
    cutoff = since if since is not None else _SWEEP_SINCE.get()
    # Only an explicit snapshot may hide *files* by mtime; without one, a marker written
    # in the same clock tick as this sweep must still be collectable (its claim decides).
    claim_cutoff = cutoff if cutoff is not None else time.time()
    try:
        live = {s["id"] for s in sessions}
        stale = [f for f in LOCK_DIR.iterdir()
                 if f.suffix in (".opened", ".claim", ".lock", ".dirty", ".shell",
                                 ".tmux", ".shared", ".tmuxgate", ".tmuxplain")
                 and TAB_STEM.match(f.stem) and f.stem not in live
                 and _marker_before(f, cutoff)]
    except OSError:
        return
    for gone in [t for t in _LAST_ROW if t not in live]:
        _LAST_ROW.pop(gone, None)           # same reason: nothing else ever drops these
    for f in stale:
        try:
            if f.suffix == ".lock":
                # Only when nobody holds it. Unlinking a held lock file would let the
                # next caller create a fresh inode and two callers each believe they
                # hold the tab -- exactly what the lock exists to prevent.
                _unlink_if_unlocked(f)
            else:
                # A live claim means the tab is not gone at all: it was opened after the
                # tab list this sweep ran against was read, and a session is working in
                # it right now. Taking its .claim would free a tab someone holds; taking
                # its .opened would make reuse stop recognising the tab, so the next
                # connect_host opens a duplicate. A claim refreshed after the snapshot
                # protects every marker of that tab, not just the .claim file.
                with _claims_mutex():
                    c = _read_claim(f.stem)     # None once dead or idled out
                    if c is None or (_mine(c, tag)
                                     and not _claim_refreshed(c, claim_cutoff)):
                        f.unlink(missing_ok=True)
        except OSError:
            continue


# ---------- tools -----------------------------------------------------------

@mcp.tool(annotations=READ)
async def list_hosts(query: str | None = None,
                     session_tag: str | None = None) -> str:
    """List saved Termius hosts: label (or address when the label is empty), address,
    port, group, username, auth type. Every row ends with `#<local_id>` (e.g. `#84`),
    which connect_host and run_on_host accept as a unique reference. Passwords and keys
    are never included. `query` filters by label/address/group. `session_tag` is
    accepted for a uniform tool surface and does not change host visibility. The first
    line is `[server <version>]`, identifying which server.py this process loaded."""
    async with Page() as p:
        hosts = await p.call("hosts")
    if query:
        q = query.lower()
        hosts = [h for h in hosts if any(q in str(h.get(k) or "").lower()
                                         for k in ("label", "address", "group"))]
    rows = [f"{h.get('label') or h.get('address') or '#' + str(h['local_id'])}"
            f"\t{h['username'] or '-'}@{h['address']}:{h['port'] or 22}"
            f"\tgroup={h['group'] or '-'}\tauth={h['auth']}"
            + (f"\tjump={h['jump_hosts']}" if h["jump_hosts"] else "")
            # Termius' own saved OS, when the host has one: free, and worth having
            # before choosing commands. connect_host probes the live host for the rest.
            + (f"\tos={h['os']}" if h.get("os") else "")
            + f"\t#{h['local_id']}"
            for h in hosts]
    return _server_stamp() + "\n" + ("\n".join(rows) or "(no hosts)")


CONNECT_WAIT_MAX = 120
# A same-host connect already in progress holds its per-host lock for at most `wait`
# (capped at CONNECT_WAIT_MAX above). Wait that long so the second call can reuse the
# tab the first one opened instead of failing.
CONNECT_LOCK_WAIT = CONNECT_WAIT_MAX + 10

# "#84" names a saved host by Termius' own local id. Only all digits after the # is an
# id reference; anything else is a label, exactly as before.
HOST_REF_ID = re.compile(r"#(\d+)")


def _host_id(ref: str) -> str | None:
    m = HOST_REF_ID.fullmatch(ref.strip())
    return m.group(1) if m else None


async def _resolve_ref(p: Page, ref: str) -> tuple[dict, bool]:
    """(saved host, may_reuse) for a label, an address, or '#<local_id>'.

    The order is fixed: id, then an exact case-insensitive label that is unique, then an
    exact address. may_reuse is true whenever the resolved saved host has its own
    local_id -- that is the exact identity `_session_is_for` matches on, and it works for
    the many hosts whose label is empty. Only a record without a local_id falls back to a
    unique non-empty label."""
    want_id = _host_id(ref)
    hosts = await p.call("hosts")
    if want_id is not None:
        hits = [h for h in hosts if str(h.get("local_id")) == want_id]
        if not hits:
            raise RuntimeError(f"no saved host has local_id {want_id} (see list_hosts)")
        if len(hits) > 1:
            raise RuntimeError(f"{len(hits)} saved hosts have local_id {want_id}; "
                               "nothing was opened")
        target = hits[0]
    else:
        want = ref.strip().lower()
        if not want:
            raise ValueError("host is empty; pass a label, an address, or #<local_id>")
        labelled = [h for h in hosts if str(h.get("label") or "").lower() == want]
        if len(labelled) > 1:
            raise RuntimeError(f"{len(labelled)} saved hosts are labelled "
                               f"{json.dumps(ref)}; rename one in Termius or pass its "
                               "#<local_id>")
        if labelled:
            target = labelled[0]
        else:
            address = ref.strip()
            by_addr = [h for h in hosts if str(h.get("address") or "") == address]
            if not by_addr:
                raise RuntimeError(f"no saved host has address {address} (see list_hosts)")
            if len(by_addr) > 1:
                cands = ", ".join(f"#{h['local_id']} ({h.get('address')})" for h in by_addr)
                raise RuntimeError(f"{len(by_addr)} saved hosts have address {address}: "
                                   f"{cands}; pass the #<local_id> of the one you mean")
            target = by_addr[0]
    label = str(target.get("label") or "").strip()
    # local_id is the exact saved-host identity. It is present for every real vault entry,
    # including the label-less ones that used to open a new tab on every transfer.
    unique = target.get("local_id") is not None or (
        bool(label) and sum(
            1 for h in hosts
            if str(h.get("label") or "").strip().lower() == label.lower()) == 1)
    return target, unique


def _connect_allowed(label: str) -> bool:
    """TERMIUS_CONNECT_ALLOW (comma separated labels) limits connect_host. Unset = any
    saved host; the client's per-call approval is then the only gate. A host with no
    label is judged by its address."""
    raw = os.environ.get("TERMIUS_CONNECT_ALLOW", "").strip()
    if not raw:
        return True
    return label.strip().lower() in {x.strip().lower() for x in raw.split(",") if x.strip()}


def _hostkey_mode() -> str:
    """TERMIUS_HOSTKEY: what connect_host does with a first-time host-key prompt.
    add (default) = press "Add and continue" (trust on first use, key remembered so a
    later change is NOT auto-accepted); once = press "Continue"; ask = press nothing."""
    m = os.environ.get("TERMIUS_HOSTKEY", "add").strip().lower()
    return m if m in ("add", "once", "ask") else "ask"


def _connect_lock_key(target: dict, host: str) -> str:
    """The physical identity that must not be connected twice at once: the saved host.

    Per host, not per session_tag: two tags connecting the same saved host would still
    produce two tabs unless the two calls queue behind the same file lock. Different
    hosts hash to different files, so their connects run in parallel."""
    if target.get("local_id") is not None:
        return f"id:{target['local_id']}"
    address = str(target.get("address") or "").strip()
    if address:
        return f"addr:{address.lower()}"
    label = str(target.get("label") or "").strip()
    if label:
        return f"label:{label.lower()}"
    return "ref:" + str(host or "").strip().lower()


@contextlib.asynccontextmanager
async def _connect_lock(key: str):
    """One connect at a time for ONE saved host, across all MCP processes: the new tab
    is found by diffing the tab list, so two simultaneous connects of the same host
    could each take the other's tab. Different hosts connect in parallel."""
    LOCK_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    digest = hashlib.sha256(str(key).encode("utf-8")).hexdigest()[:16]
    fd = os.open(LOCK_DIR / f"connect-{digest}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + CONNECT_LOCK_WAIT
        while True:
            if _try_lock(fd):
                break
            if loop.time() >= deadline:
                raise RuntimeError("another connect_host call for this host is in "
                                   "progress; nothing was opened. Retry shortly.")
            await asyncio.sleep(0.2)
        try:
            yield
        finally:
            _unlock(fd)
    finally:
        os.close(fd)


def _reuse_tab(sessions: list[dict], target: dict, label: str,
               claim: bool, tag: str) -> dict | None:
    """(a connected tab of `target` this TAG opened and may use, whether THIS call
    created its claim), claimed if `claim`. Own claim first, then an unclaimed one.
    (None, False) = no tab of that host at all (open one). Raises when tabs exist but
    cannot be used safely, so the caller never opens a duplicate behind another tag's
    back. The second element decides who may release: a claim the caller already held is
    not this call's to give away."""
    # Only tabs this tag opened through connect_host. A tab a human opened, or one another
    # tag opened, is never taken implicitly (claim_terminal does that, explicitly).
    want = (label or "").strip().lower()
    name = (label or "").strip() or str(target.get("address") or "") \
        or f"#{target.get('local_id')}"
    tabs = [s for s in sessions
            if s["connected"] and _session_is_for(s, target, want)
            and _owns_tab(s, tag) and _read_shared(s["id"]) is None]
    if not tabs:
        return None, False
    with _claims_mutex():
        claims = {t["id"]: _read_claim(t["id"]) for t in tabs}
        mine = [t for t in tabs if _mine(claims[t["id"]], tag)]
        free = [t for t in tabs if not claims[t["id"]]]
        pick = mine or free
        if len(pick) == 1:
            t = pick[0]
            held = bool(claims[t["id"]])         # already ours before this call
            if claim:
                _write_claim(t["id"], claims[t["id"]]["since"] if claims[t["id"]] else None,
                             tag)
            return t, not held
        if len(pick) > 1:
            ids = ", ".join(t["id"][:8] for t in pick)
            raise RuntimeError(f"{len(pick)} tabs of {name} are available ({ids}); nothing "
                               "was opened or claimed. Pick one with claim_terminal, or "
                               "pass new_tab=true.")
        held = "; ".join(f"{t['id'][:8]} by {_describe(claims[t['id']])}" for t in tabs)
        raise RuntimeError(f"every connected tab of {name} is claimed by another session "
                           f"({held}); nothing was opened. Wait for release, or pass "
                           "new_tab=true to open a separate tab.")


# run_on_host may type only into a tab this process opened AND that is sitting at a
# prompt. A reused tab gets a short grace period (a shell may still be drawing its
# prompt); a tab with a program in the foreground is refused, never interrupted.
REUSED_PROMPT_WAIT = 5.0
NEW_PROMPT_WAIT_MAX = 30.0


def _session_is_for(s: dict, target: dict, want: str) -> bool:
    """Whether a Termius session belongs to `target`: the saved host's exact local_id
    when both sides expose it, else the unique label, else the exact address."""
    hid = target.get("local_id")
    if hid is not None and s.get("host_local_id") is not None:
        return str(s["host_local_id"]) == str(hid)
    if want:
        return (s["host"] or "").lower() == want
    address = str(target.get("address") or "")
    return bool(address) and str(s.get("address") or "") == address


def _claim_for_run(s: dict, tag: str, claim: bool = True) -> bool | None:
    """Claim the tab for this tag; None when another live tag holds it.

    A shared tab is co-owned by its members, so a member may take the claim from
    another identity: whoever runs last becomes the holder. Non-shared tabs keep the
    old refusal."""
    with _claims_mutex():
        c = _read_claim(s["id"])
        if c and not _mine(c, tag) and not _is_shared_member(s, tag):
            return None
        held = bool(c)
        if claim:
            _write_claim(s["id"], c["since"] if c else None, tag)
        return not held


async def _pick_own_tab(p: Page, sessions: list[dict], target: dict, label: str | None,
                        wait: float, tag: str,
                        claim: bool = True) -> tuple[dict | None, bool]:
    """(one of this TAG's tabs for the host that is at a prompt, new_claim).

    Only tabs carrying this tag's .opened marker are considered: a tab a human or another
    tag opened is never touched. Several own tabs are fine here: the first usable one is
    taken instead of failing, so repeated run_on_host calls reuse one tab. If an own tab
    exists but none is at a prompt, refuse after a short bounded wait -- a running
    program is not interrupted."""
    want = (label or "").strip().lower()
    own = [s for s in sessions
           if s.get("connected") and _session_is_for(s, target, want)
           and _owns_tab(s, tag) and _read_shared(s["id"]) is None]
    if not own:
        return None, False
    with _claims_mutex():
        claims = {s["id"]: _read_claim(s["id"]) for s in own}
    usable = [s for s in own if claims[s["id"]] is None or _mine(claims[s["id"]], tag)]
    if not usable:
        return None, False           # every own tab is held elsewhere: open a new one
    usable.sort(key=lambda s: s["id"])
    for s in usable:
        try:
            data = await p.call("read", s["id"])
        except Exception:
            continue
        if _tab_accepts_input(s, data, tag):
            claimed = _claim_for_run(s, tag, claim)
            if claimed is not None:
                return s, claimed
    # Nothing is at a prompt right now. A shell that has just started may still draw
    # one, so wait a moment; then refuse rather than type into a running program.
    s = usable[0]
    if _claim_for_run(s, tag, claim=False) is None:
        return None, False           # lost it to another tag while we looked
    loop = asyncio.get_running_loop()
    deadline = loop.time() + min(wait, REUSED_PROMPT_WAIT)
    while loop.time() < deadline:
        await asyncio.sleep(0.4)
        try:
            data = await p.call("read", s["id"])
        except Exception:
            break
        if _tab_accepts_input(s, data, tag):
            claimed = _claim_for_run(s, tag, claim)
            if claimed is not None:
                return s, claimed
    raise RuntimeError(f"tab {s['id'][:8]} is not at a shell prompt (a command is still "
                       "running in this tab, or text is already typed); nothing was sent. "
                       "This tab is not usable right now: read_terminal to see what is "
                       "running, or use another tab. This server will not interrupt a "
                       "program it did not start.")


async def _wait_for_prompt(p: Page, s: dict, deadline: float) -> bool:
    """Wait for a newly connected tab's shell to draw an idle prompt. Read-only."""
    loop = asyncio.get_running_loop()
    while True:
        try:
            data = await p.call("read", s["id"])
        except Exception:
            data = None
        if data is not None and _at_prompt(data):
            return True
        if loop.time() >= deadline:
            return False
        await asyncio.sleep(0.4)


# ---------- host probe -----------------------------------------------------
# Which OS / userland the caller is actually talking to, read once from the shell that
# just opened. Without it the caller discovers the answer by failure: `ss -H` and
# `ip -br` do not exist before iproute2 4.x, and these hosts predate it, so a command
# written for a current Linux comes back as a usage error and has to be sent again.
# One line, read-only, in a SUBSHELL so sourcing os-release leaves no variables behind.
PROBE_MARK = "kcprobe"
PROBE_FIELDS = ("os", "kernel", "arch", "shell", "iproute2")
# `[ -r ... ] &&` before sourcing, never a bare `.`: a dot that cannot find its file is a
# special-builtin error that EXITS a POSIX shell, so on a host without /etc/os-release
# (CentOS 6 has /etc/redhat-release instead) the whole line would die before printf.
# `echo none` not `echo -`: zsh's echo prints a lone "-" as an empty line.
PROBE_CMD = (
    "([ -r /etc/os-release ] && . /etc/os-release; "
    f"printf '{PROBE_MARK} os=%s|kernel=%s|arch=%s|shell=%s|iproute2=%s\\n' "
    '"${PRETTY_NAME:-$(head -1 /etc/redhat-release 2>/dev/null || uname -sr)}" '
    '"$(uname -r)" "$(uname -m)" "${SHELL##*/}" "$(ss -V 2>/dev/null || echo none)")'
)
PROBE_TIMEOUT = 15
# A fresh shell may still be printing its MOTD; wait for the prompt before typing.
PROBE_PROMPT_TRIES = 15


def _parse_probe(lines: list[str]) -> dict | None:
    """The marked line's fields. The echoed command carries the same words but starts
    with `printf`, so only a line that BEGINS with the marker counts."""
    for ln in reversed(lines):
        ln = ln.lstrip()
        if not ln.startswith(PROBE_MARK + " "):
            continue
        kv = {}
        for part in ln[len(PROBE_MARK) + 1:].split("|"):
            k, _, v = part.partition("=")
            if k.strip() in PROBE_FIELDS and v.strip() not in ("", "-"):
                kv[k.strip()] = v.strip()
        return kv or None
    return None


async def _probe_host(p: Page, s: dict) -> tuple[dict | None, str | None]:
    """(facts, error) for the tab that just connected. NEVER raises: a connect that
    worked must not be reported as failed because the probe was not, and the caller
    still gets the tab id either way. The error is returned, not swallowed."""
    try:
        reason = _dirty_reason(s["id"])
        if reason:
            return None, f"tab is blocked: {reason}"
        for _ in range(PROBE_PROMPT_TRIES):
            if _at_prompt(await p.call("read", s["id"])):
                break
            await asyncio.sleep(0.4)
        async with _tab_lock(s):
            status, last, _ = await _run_locked(p, s, PROBE_CMD, PROBE_TIMEOUT)
    except Exception as e:                      # reported in the return value, see above
        return None, str(e) or e.__class__.__name__
    body = list(last or [])
    if status == "done" and body:
        body = body[:-1]                        # drop the fresh prompt
    facts = _parse_probe(body)
    if not facts:
        return None, f"no probe line came back (status: {status})"
    return facts, None


# ssh already wrote WHY it failed into the tab. Without reading it the caller is told
# only "not connected" and has to go digging -- checking its own egress IP, opening a
# second tab -- to tell a dropped VPN from a refused password.
CONNECT_HINTS = (
    (("operation timed out", "connection timed out", "no route to host",
      "network is unreachable", "host is down"),
     "nothing answered: VPN down, firewall, or the host is off"),
    (("connection refused",), "something answered but refused the SSH port"),
    (("permission denied", "authentication failed", "too many authentication failures",
      "no supported authentication"),
     "sshd answered and refused the credentials, so the network path is fine"),
    (("can not be established", "host key", "authenticity"),
     "a host-key prompt is waiting to be answered"),
    (("name or service not known", "could not resolve", "nodename nor servname"),
     "the host name did not resolve"),
)


async def _connect_trouble(p: Page, s: dict) -> str:
    """One sentence on why a tab opened but never connected, plus ssh's own last lines."""
    try:
        data = await p.call("read", s["id"])
    except Exception:
        return ""
    # A bare shell prompt says nothing about the failure; quoting it back as evidence
    # would only look like evidence.
    tail = [ln for ln in _clean(data["lines"])[-8:] if ln.strip() and not _is_prompt(ln)]
    low = " ".join(tail).lower()
    hint = next((h for needles, h in CONNECT_HINTS if any(n in low for n in needles)), None)
    shown = " | ".join(tail[-3:])
    if hint:
        return f"{hint}. Terminal says: {shown}"
    return f"Terminal says: {shown}" if shown else _said_nothing(s)


def _said_nothing(s: dict) -> str:
    """An empty tab is itself the answer, not a reason to go and look. Termius writes a
    refused port, a rejected credential, a host-key prompt and a DNS failure into the
    tab; with no route at all it writes nothing and ssh's own timeout never arrives
    (verified 2026-12-03 with the VPN down: DISCONNECTED, not one character on screen).
    So silence points outward -- at this machine's path to the host, not at the host."""
    where = f" from {s['address']}" if s.get("address") else ""
    return ("nothing was printed at all" + where + ", so the packets are being dropped on "
            "the way out: no route to the host (VPN down?) or a firewall discarding them. "
            "A refused port, a rejected credential, a host-key prompt or a DNS failure "
            "would each have written a line. Check this machine's route, not the host")


async def _connect_tab(host: str, dry_run: bool = False, wait: int = 30,
                       new_tab: bool = False, probe: bool = True,
                       ready: bool = False, tag: str | None = None,
                       temp: bool = False, tmux: bool = False) -> dict:
    """Get a CLAIMED tab for a saved host and return the parts (never a message):
    {kind: dry-reuse|dry-open|reused|opened, s, label, hostkey, facts, ...}.
    connect_host turns this into text; run_on_host uses the tab directly.

    `tag` scopes reuse and ownership. `temp=True` always opens a fresh, unclaimed tab,
    marked temporary, for one-shot work; the caller must close it.

    `ready=True` (run_on_host) additionally requires the tab to be at a shell prompt
    before it is used: own tabs are checked first and busy ones are skipped; a newly
    opened tab gets a bounded wait for its prompt."""
    if not tag and not temp and not dry_run:
        raise RuntimeError("connect_host 需要 session_tag；未传时无法保持 tab。")
    wait = max(1, min(int(wait), CONNECT_WAIT_MAX))
    async with Page() as p:
        # Several main windows: the new tab might land in one this server cannot see.
        if p.windows > 1:
            raise RuntimeError(_window_warning(p) + " Nothing was opened.")
        # Resolve the reference first: TERMIUS_CONNECT_ALLOW is written in labels, and a
        # label-less host is judged by its address. Nothing is opened here, so this does
        # not need the per-host connect lock.
        target, reuse_ok = await _resolve_ref(p, host)
        who = (str(target.get("label") or "").strip()
               or str(target.get("address") or "").strip())
        if not _connect_allowed(who):
            raise RuntimeError(f"host {host!r} is not in TERMIUS_CONNECT_ALLOW; "
                               "nothing was opened.")
        async with _connect_lock(_connect_lock_key(target, host)):
            snapshot_at = time.time()
            existing = await p.call("sessions")
            if tag:
                # before this tab's own markers are written; markers younger than the
                # snapshot belong to a concurrent connect of another host
                token = _SWEEP_SINCE.set(snapshot_at)
                try:
                    _sweep_markers(existing, tag=tag)
                finally:
                    _SWEEP_SINCE.reset(token)
            before = {s["id"] for s in existing}
            res = await p.call("connectHost", host, True)
            want = (res["label"] or "").lower()
            if not new_tab and not temp:
                # 共享 tab 优先：同一主机最终只留一个 tab。本身份即使有自己的空闲
                # tab，只要存在可加入的共享 tab 也必须进那一个，不能留在自己命名的
                # tab 上——否则 DSH 与 CC 各占一个 tab，「共享」名存实亡。
                if tag and not dry_run:
                    scope = _host_scope(target, res["label"])
                    joined, new_claim = await _join_shared_tab(
                        p, existing, scope, target, res["label"], tag)
                    if joined is not None:
                        tm_state = _read_tmux(joined["id"], tag)
                        return {"kind": "reused", "s": joined,
                                "label": res["label"], "new_claim": new_claim,
                                "tmux": {"enabled": True,
                                         "version": (tm_state or {}).get("version"),
                                         "state": tm_state,
                                         "note": "已加入共享 tmux tab"}}
                reuse, new_claim = None, False
                if ready:
                    reuse, new_claim = await _pick_own_tab(
                        p, existing, target, res["label"], wait, tag,
                        claim=not dry_run)
                elif reuse_ok:
                    reuse, new_claim = _reuse_tab(existing, target, res["label"],
                                                  claim=not dry_run, tag=tag)
                if reuse:
                    tm_state = _read_tmux(reuse["id"], tag)
                    return {"kind": "dry-reuse" if dry_run else "reused", "s": reuse,
                            "label": res["label"], "new_claim": new_claim,
                            "tmux": ({"enabled": True, "version": tm_state.get("version"),
                                      "state": tm_state, "note": "已在 tmux 模式"}
                                     if tm_state else
                                     {"enabled": _tmux_enabled(), "version": None,
                                      "state": None,
                                      "note": "复用的 tab 不重复探测 tmux"})}
            if dry_run:
                return {"kind": "dry-open", "label": res["label"], "address": res["address"]}
            res = await p.call("connectHost", host, False)
            want = (res["label"] or "").lower()
            loop = asyncio.get_running_loop()
            deadline = loop.time() + wait
            new: list[dict] = []
            hostkey = None          # what we pressed on a first-time host-key prompt
            hostkey_err = None
            prompt_error = None
            mode = _hostkey_mode()
            while True:
                await asyncio.sleep(0.5)
                seen = await p.call("sessions")
                # Exact saved-host id when the bridge exposes it; label or address as
                # the fallback. A local tab (no saved host) never matches.
                new = [s for s in seen if s["id"] not in before
                       and _session_is_for(s, target, want)]
                if len(new) == 1 and not new[0]["connected"] and mode != "ask" \
                        and hostkey is None and hostkey_err is None:
                    try:
                        hostkey = await p.call("answerHostKey", res["address"], mode)
                    except RuntimeError as e:      # several prompts name it: leave to the human
                        hostkey_err = str(e)
                if len(new) > 1 or (len(new) == 1 and new[0]["connected"]) \
                        or loop.time() >= deadline:
                    break
            if len(new) != 1:
                what = "several new tabs appeared" if new else "no new tab appeared"
                shown = res.get("label") or res.get("address")
                raise RuntimeError(f"{what} for {shown} within {wait}s; nothing was "
                                   "claimed. Check list_terminal_sessions.")
            s = new[0]
            host_name = target.get("label") or target.get("address")
            if temp:
                title = _temp_tab_title(host_name)
            else:
                title = await _next_tab_title(p, host_name, tag)
            with _claims_mutex():
                _mark_opened(s["id"], target, title=title, tag=tag,
                             temp=(OWNER["token"] if temp else None))
            if tag and not temp:
                _sync_primary(seen, tag)  # the tag's first tab is its primary
            # New tab, so this is the one naming dispatch allowed by the "do not rewrite
            # a reused tab's title" rule. A failure here must not lose a connected tab.
            with contextlib.suppress(Exception):
                await _rename_tab(p, s, title)
            if temp:
                s["name"] = title
                if ready and s["connected"]:
                    limit = min(wait, NEW_PROMPT_WAIT_MAX)
                    if not await _wait_for_prompt(p, s, loop.time() + limit):
                        # Return the tab anyway so the caller can close it and report.
                        s["_temp_prompt_error"] = (
                            f"临时 tab {s['id'][:8]} opened but its shell did not reach a "
                            f"prompt within {limit:g}s; nothing was run. read_terminal "
                            "to see why.")
                        prompt_error = s["_temp_prompt_error"]
            elif ready and s["connected"]:
                # A new tab reports connected before its shell has drawn a prompt. Wait
                # for it here so the first run_on_host does not have to be retried.
                limit = min(wait, NEW_PROMPT_WAIT_MAX)
                if not await _wait_for_prompt(p, s, loop.time() + limit):
                    raise RuntimeError(
                        f"tab {s['id'][:8]} opened but its shell did not reach a prompt "
                        f"within {limit:g}s; nothing was sent. read_terminal to see why.")
                if _claim_for_run(s, tag, claim=not dry_run) is None:
                    raise RuntimeError(f"tab {s['id'][:8]} was claimed by another session "
                                       "while it was starting; nothing was sent.")
            else:
                with _claims_mutex():
                    _write_claim(s["id"], tag=tag)
        # Outside the connect lock (another connect need not wait for this), inside the
        # claim: only a tab that reached a shell can answer.
        facts, facts_err, trouble = None, None, None
        tmux_info = None
        if s["connected"]:
            if probe:
                facts, facts_err = await _probe_host(p, s)
            # tmux 探测/attach 放在普通探测之后：先拿到主机事实，再切换承载方式。
            # probe=false 的 connect_host 明确要求不键入任何东西，此时不自动探测。
            if tmux:
                tmux_info = await _tmux_after_connect(
                    p, s, tag, temp=temp, scope=_host_scope(target, res["label"]),
                    allow_join=not new_tab)
        else:
            trouble = await _connect_trouble(p, s)
    # 竞态接管（`_tmux_enter_mode` 的改名前二次判定）已经把 s 换成另一个 agent 先建好的
    # 共享 tab：这个 tab 不是本次调用开出来的，close_after 绝不能把它关掉，所以对外
    # 报成 reused。
    kind = "reused" if (tmux_info or {}).get("joined") else "opened"
    return {"kind": kind, "s": s, "wait": wait, "hostkey": hostkey, "new_claim": True,
            "hostkey_err": hostkey_err, "facts": facts, "facts_err": facts_err,
            "trouble": trouble, "temp": temp, "prompt_error": prompt_error,
            "tmux": tmux_info}


@mcp.tool(annotations=EXEC)
async def connect_host(host: str, dry_run: bool = False, wait: int = 30,
                       new_tab: bool = False, probe: bool = True,
                       session_tag: str | None = None) -> str:
    """Get a tab for a SAVED Termius host AND CLAIM IT -- no separate claim_terminal
    call is needed. `host` is the host's exact label, its exact address, or the
    `#<local_id>` at the end of a list_hosts row (needed when the label is empty or
    shared). `session_tag` is the caller's persistent identity: tabs are reused and
    isolated per tag. A tab this tag opened earlier and nobody else holds is reused;
    `new_tab=true` always opens a new one. Without a tag only `dry_run=true` is useful:
    a persistent connection has nothing to execute and close, so a real untagged call is
    refused -- use run_on_host for a temporary, self-closing connection.
    The new tab is probed and its OS / kernel / arch / shell / iproute2 version
    reported, so commands can be written for the userland that is really there
    (`probe=false` skips it). When tmux is installed the tab is attached to this host's
    agent session and later commands run in task panes; the result says which mode is
    active, and a host without tmux stays in plain mode. `dry_run=true` resolves the
    host and opens nothing.
    Reuse, host-key and credential rules: see this server's instructions.
    To run one command on one or several hosts, prefer run_on_host."""
    tag = _sanitize_session_tag(session_tag)
    if not tag and not dry_run:
        raise RuntimeError(
            "connect_host 需要 session_tag：未传时无法保持 tab。请传 session_tag；"
            "一次性连接请改用 run_on_host，它会在执行后立即关闭临时 tab。")
    # No tag lock here: `_connect_tab` serialises tab creation per saved host, and the
    # wait for the prompt / probe / tmux attach can last CONNECT_WAIT_MAX seconds.
    # Holding the tag for that long made every other call of this tag answer "busy".
    r = await _connect_tab(host, dry_run=dry_run, wait=wait, new_tab=new_tab,
                           probe=probe, tag=tag, tmux=probe)
    if r["kind"] == "dry-reuse":
        return (f"dry run ok: would reuse tab {r['s']['id'][:8]} "
                f"({r['label']}); nothing was opened or claimed.")
    if r["kind"] == "dry-open":
        if r["label"]:
            return (f"dry run ok: would open {r['label']} ({r['address']}) "
                    "in a new tab; nothing was opened.")
        # A label-less host is shown by its address, never as "None".
        return (f"dry run ok: would open {r['address']} "
                "in a new tab; nothing was opened.")
    s = r["s"]
    if r["kind"] == "reused":
        return (f"[{s['name']}] reused existing tab {s['id'][:8]} - connected. "
                f"Claimed by this session; use session='{s['id'][:8]}'. "
                "Pass new_tab=true to open a separate tab instead."
                + _tmux_note(r.get("tmux")))
    hostkey, facts = r["hostkey"], r["facts"]
    state = "connected"
    if not s["connected"]:
        state = f"NOT connected after {r['wait']}s — " + (
            r.get("trouble") or "read_terminal to see why, do not guess an answer")
    if facts:
        state += " — " + "; ".join(f"{k}={facts[k]}" for k in PROBE_FIELDS if k in facts)
    elif r["facts_err"]:
        state += f" (host probe found nothing: {r['facts_err']})"
    note = ""
    if hostkey:
        note = (f" First-time host key {hostkey['fingerprint'] or '(fingerprint unreadable)'} "
                f"for {hostkey['address']} was accepted via \"{hostkey['pressed']}\" "
                "(TERMIUS_HOSTKEY); verify it if this host is new to you.")
    elif r["hostkey_err"]:
        note = f" Host-key prompt left unanswered: {r['hostkey_err']}"
    return (f"[{s['name']}] opened as tab {s['id'][:8]} — {state}.{note} Claimed by this "
            f"session; use session='{s['id'][:8]}'."
            + _tmux_note(r.get("tmux")))


HOSTS_MAX = 20


async def _pick_idle_own(p: Page, sessions: list[dict], wait: float, tag: str,
                         protocol: str | None = None,
                         prefer: str | None = None) -> dict | None:
    """One of this tag's tabs at a prompt, not dirty and not held by another tag.
    `protocol` optionally restricts to "local". `prefer` (the primary tab's id) is
    tried first, absolutely; only when it is busy, dirty or held elsewhere are the
    other tabs considered. Waits up to `wait` seconds for a busy tab; never interrupts
    it. None means "open a new tab"."""
    own = [s for s in sessions
           if s.get("connected") and _owns_tab(s, tag)
           and (protocol is None or (s.get("protocol") or "").lower() == protocol)
           and not _dirty_reason(s["id"])]
    if not own:
        return None
    with _claims_mutex():
        claims = {s["id"]: _read_claim(s["id"]) for s in own}
    usable = [s for s in own if claims[s["id"]] is None or _mine(claims[s["id"]], tag)
              or _is_shared_member(s, tag)]
    if not usable:
        return None
    usable.sort(key=lambda s: (s["id"] != prefer,
                               _created_at(_read_opened(s["id"])), s["id"]))

    async def pick_now() -> dict | None:
        for s in usable:
            if _dirty_reason(s["id"]):
                continue
            if _claim_for_run(s, tag, claim=False) is None:
                continue
            tm = _read_tmux(s["id"], tag)
            if tm is not None:
                attached = await _tmux_tab_attached_oob(p, s, tm)
                if attached is False:
                    continue
                if attached is True:
                    if _claim_for_run(s, tag, True) is None:
                        continue
                    return s
                # None: no out-of-band channel, fall through to the screen check.
            try:
                data = await p.call("read", s["id"])
            except Exception:
                continue
            if not _tab_accepts_input(s, data, tag):
                continue
            if _claim_for_run(s, tag, True) is None:
                continue
            return s
        return None

    s = await pick_now()
    if s is not None:
        return s
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0.0, wait)
    while loop.time() < deadline:
        await asyncio.sleep(0.4)
        s = await pick_now()
        if s is not None:
            return s
    return None


async def _idle_own_local_tab(p: Page, sessions: list[dict], wait: float, tag: str,
                              prefer: str | None = None) -> dict | None:
    return await _pick_idle_own(p, sessions, wait, tag, protocol="local", prefer=prefer)


async def _idle_own_tab(p: Page, sessions: list[dict], wait: float,
                        tag: str) -> dict | None:
    return await _pick_idle_own(p, sessions, wait, tag)


async def _wait_connected(p: Page, s: dict) -> dict:
    """The local connection flag can lag its first prompt; get the fresh record."""
    for _ in range(50):
        live = next((x for x in await p.call("sessions") if x["id"] == s["id"]), None)
        if live and live.get("connected"):
            return live
        await asyncio.sleep(0.2)
    return s


async def _open_tagged_local(p: Page, tag: str) -> tuple[dict, str]:
    """(the tab, the id Termius actually opened). A tab that never reaches a prompt is
    left open and owned so it can be diagnosed.

    tmux 承载不在这里做：`open_local_tab` 和 `_tab_for_run` 各自在拿到新 tab 后调
    一次 `_tmux_after_connect`。两处都调会让第一次的失败先把 tab 弄脏，第二次只能
    报“not at a shell prompt”，把真正的根因盖掉。返回的 id 与 tab 的 id 不同时，
    说明发生了竞态接管——命令落在了另一个 agent 先建好的那个 tab 上。"""
    res = await p.call("openLocalTab")
    new_id = res.get("id") if isinstance(res, dict) else None
    if not new_id:
        raise RuntimeError("Termius did not return a new local tab id; nothing was claimed")
    sessions = []
    for _ in range(10):
        sessions = await p.call("sessions")
        if any(s["id"] == new_id for s in sessions):
            break
        await asyncio.sleep(0.15)
    s = next((x for x in sessions if x["id"] == new_id), None)
    if s is None:
        with contextlib.suppress(Exception):
            await p.call("closeTab", new_id)
        raise RuntimeError(f"Termius opened tab {new_id[:8]} but it is not in the "
                           "session list; nothing was claimed")
    title = await _next_tab_title(p, tag=tag)
    _mark_opened(s["id"], title=title, tag=tag)
    _sync_primary(sessions, tag)          # the first tab of a tag becomes primary
    if _claim_for_run(s, tag, True) is None:
        raise RuntimeError(f"the new tab {s['id'][:8]} was claimed by another tag "
                           "before this call could claim it")
    loop = asyncio.get_running_loop()
    if not await _wait_for_prompt(p, s, loop.time() + NEW_PROMPT_WAIT_MAX):
        raise RuntimeError(f"Local Terminal tab {s['id'][:8]} opened but did not reach "
                           f"a prompt within {NEW_PROMPT_WAIT_MAX:g}s; it is left open "
                           f"and owned by session_tag {tag!r}. read_terminal to see why, "
                           f"or close_tab(session='{s['id'][:8]}', "
                           f"session_tag={tag!r}).")
    _touch_claim(s, tag)
    s = await _wait_connected(p, s)
    s["name"] = title
    with contextlib.suppress(Exception):
        await _rename_tab(p, s, title)
    with contextlib.suppress(Exception):
        await _ensure_shell(p, s)
    return s, new_id


async def _tab_for_run(p: Page, sessions: list[dict],
                       tag: str) -> tuple[dict, bool]:
    """(the tab a tagged one-shot call should use, whether this call opened it).

    Order: the local shared tmux tab this identity may join, then an idle tab of this
    identity, and only then a new tab. 共享 tab 排在前面是硬要求：一个主机最终只能有
    一个 tab，哪怕本身份自己有别的空闲 tab，也要进共享的那一个——否则 DSH 与 CC 各
    自留在自己命名的 tab 上，「共享」就只是名义上的。
    """
    joined, _new_claim = await _join_shared_tab(
        p, sessions, {"scope": "local", "host_local_id": None,
                      "address": None, "label": None}, None, None, tag)
    if joined is not None:
        return joined, False
    s = await _idle_own_tab(p, sessions, REUSED_PROMPT_WAIT, tag)
    if s is not None:
        return s, False
    tab, _opened_id = await _open_tagged_local(p, tag)
    # 新 tab 已到干净提示符：有 tmux 就自动承载。只在这里调一次——open_local_tab
    # 走不到 _tab_for_run，它自己在 else 分支调；两处都调会让第一次的失败先把 tab
    # 弄脏，第二次只能报“not at a shell prompt”，把真正的根因盖掉。
    await _tmux_after_connect(p, tab, tag)
    return tab, True


async def _open_temp_local(p: Page) -> dict:
    """Open a visibly temporary Local Terminal. No tag owns it and no claim is written;
    the caller must close it before returning."""
    if p.windows > 1:
        raise RuntimeError(_window_warning(p) + " Nothing was run.")
    res = await p.call("openLocalTab")
    new_id = res.get("id") if isinstance(res, dict) else None
    if not new_id:
        raise RuntimeError("Termius did not return a new local tab id; nothing was run")
    sessions = []
    for _ in range(10):
        sessions = await p.call("sessions")
        if any(s["id"] == new_id for s in sessions):
            break
        await asyncio.sleep(0.15)
    s = next((x for x in sessions if x["id"] == new_id), None)
    if s is None:
        with contextlib.suppress(Exception):
            await p.call("closeTab", new_id)
        raise RuntimeError(f"Termius opened tab {new_id[:8]} but it is not in the "
                           "session list; nothing was run")
    title = _temp_tab_title()
    _mark_opened(s["id"], title=title, temp=OWNER["token"])
    with contextlib.suppress(Exception):
        await _rename_tab(p, s, title)
    s["name"] = title
    loop = asyncio.get_running_loop()
    if not await _wait_for_prompt(p, s, loop.time() + NEW_PROMPT_WAIT_MAX):
        note = await _close_temp(p, s)
        raise RuntimeError(f"临时 tab {s['id'][:8]} opened but did not reach a prompt "
                           f"within {NEW_PROMPT_WAIT_MAX:g}s; nothing was run. {note}")
    return await _wait_connected(p, s)


async def _close_temp(p: Page, s: dict) -> str:
    """Close a temporary tab. Never forces: a dirty/uninterruptible tab is reported."""
    if s.get("_closed"):
        s.pop("_temp_close_error", None)
        return ""                       # the pager-escape path already closed it
    try:
        if s["id"] not in {x["id"] for x in await p.call("sessions")}:
            s.pop("_temp_close_error", None)
            return ""                   # closed through another dict for the same tab
    except Exception:
        pass
    try:
        await _close_tab_now(p, s, tag=None)
    except Exception as e:
        note = f"临时 tab {s['id'][:8]} 未能关闭，原因 {e}"
        s["_temp_close_error"] = note
        return note
    s.pop("_temp_close_error", None)
    return f"临时 tab {s['id'][:8]} 已关闭"


def _temp_note(s: dict, temp: bool) -> str:
    if not temp:
        return ""
    return s.get("_temp_close_error") or ""


async def _tmux_reuse_probe(p: Page, s: dict, tag: str, shared: bool) -> dict:
    """复用一个 plain tab 时的 tmux 门控结论。

    没有有效结论（或已过期）才补一次探测：复用快路径不能每次都探测，但也不能永远
    不测——主机可能刚被装上 tmux。已经在 tmux 模式的 tab 不会走到这里；共享 tab 也
    不探测（那块屏可能已经 attach，键入会落进当前 pane）。探测结论按 tab 缓存
    TMUX_PLAIN_PROBE_TTL 秒。"""
    old = {"enabled": _tmux_enabled(), "version": None, "state": None,
           "note": "复用的 tab 不重复探测 tmux"}
    if shared or not _tmux_enabled():
        return old
    cached = _tmux_plain_read(s["id"])
    if cached is not None:
        gate = cached["gate"]
        return {"enabled": True, "version": gate.get("version"), "state": None,
                "note": cached.get("note") or gate.get("note") or old["note"],
                "gate": gate}
    try:
        data = await p.call("read", s["id"])
        if _tmux_status_line(data):
            return {"enabled": True, "version": None, "state": None,
                    "note": "tab 在一个不由本服务器管理的 tmux client 里；"
                            "没有探测，也没有接管。"}
        shell = await _ensure_shell(p, s)
        probe = await _tmux_plain_run(p, s, shell, _tmux_probe_script(),
                                      TMUX_PROBE_TIMEOUT)
        info = _tmux_parse_probe(probe.get("body") or [])
        if probe.get("status") != "done" or info is None:
            return {"enabled": True, "version": None, "state": None,
                    "note": "复用的 tab 的 tmux 探测没有返回可解析的结果；"
                            "按 plain 模式继续"}
        gate = _tmux_host_gate(info.get("version"))
    except Exception as e:
        return {"enabled": True, "version": None, "state": None,
                "note": f"复用的 tab 的 tmux 探测失败：{e}；按 plain 模式继续"}
    if gate["ok"]:
        attach = await _tmux_after_connect(p, s, tag)
        if attach.get("state"):
            return attach              # 已承载：状态文件写好，下次复用走 state 分支
        note = attach.get("error") or attach.get("note") or "tmux 已可用但本次没有承载"
        _tmux_plain_write(s["id"], gate, note)
        return {"enabled": True, "version": gate["version"], "state": None,
                "note": note, "gate": gate}
    _tmux_plain_write(s["id"], gate, gate["note"])
    return {"enabled": True, "version": gate["version"], "state": None,
            "note": gate["note"], "gate": gate}


@mcp.tool(annotations=EXEC)
async def open_local_tab(new_tab: bool = False,
                         session_tag: str | None = None) -> str:
    """Get a Local Terminal tab for this session_tag. It REUSES this tag's primary tab
    whenever that tab is at a prompt; only when the primary is busy, blocked or held by
    another live tag are the tag's other tabs considered, and only when none is usable
    is a tab opened. A busy tab is never interrupted. `new_tab=true` forces a separate
    tab (a clean shell, or real parallel work). The user's own Local Terminal is never
    reused, claimed or touched.

    After a successful open (reuse or new) this tag's other NON-primary tabs that are
    connected, idle at a prompt and not blocked are closed automatically. The returned
    text says which tab was used, which were closed and which were left and why.

    A tab whose visible title is exactly `<client>-<session_tag>` (or that plus `-2`,
    `-3`, ...) but whose ownership record is missing -- Termius gives a tab a new id
    when it reconnects -- is adopted back as this tag's tab, so a reconnect does not
    leave an empty owned tab behind while a duplicate is opened next to it.

    `session_tag` is required: without one there is no identity under which a tab could
    be kept, so the call is refused rather than leaving an orphan. A new tab gets an
    automatic name `<client>-<session_tag>` (+2/+3 for further tabs); reuse does not
    rewrite a title. Reusing a shell keeps its working directory and variables -- that
    is what makes it one continuous work tab. When tmux is present a new tab is attached
    to this host's agent session (the result says so); commands then run in task panes
    while the tab shows the control pane. The returned session id works with
    run_command / shell_info / rename_tab / close_tab / close_extra_tabs."""
    tag = _sanitize_session_tag(session_tag)
    if not tag:
        raise RuntimeError(
            "未传 session_tag 时无法保持 tab，请传 session_tag 或改用 "
            "run_command/run_script（它们会开一次性临时 tab 并在结束时关闭）。")
    async with _tag_lock(tag):
        async with Page() as p:
            if p.windows > 1:
                raise RuntimeError(_window_warning(p) + " Nothing was opened.")
            sessions = await p.call("sessions")
            # Adoption runs before the sweep: the sweep deletes the old ids it migrates
            # `at` / primary from, and a reconnected tab must be recognised, not ignored.
            adopted = _adopt_titled_tabs(sessions, tag)
            _sweep_markers(sessions, tag=tag)
            primary = _sync_primary(sessions, tag)
            ordinal = sum(1 for s in sessions if _owns_tab(s, tag)) + 1
            s = None
            tmux_info = None
            shared_scope = {"scope": "local", "host_local_id": None,
                            "address": None, "label": None}
            if not new_tab:
                s = await _idle_own_local_tab(
                    p, sessions, REUSED_PROMPT_WAIT, tag,
                    prefer=primary["id"] if primary is not None else None)
                if s is None:
                    # 自己的空闲 tab 都没有时，加入已有的本地共享 tab；加入成功就
                    # 不再 openLocalTab。
                    s, _new_claim = await _join_shared_tab(
                        p, sessions, shared_scope, None, None, tag,
                        skip_members=True)
            if s is not None:
                _touch_claim(s, tag)
                opened = _read_opened(s["id"]) or {}
                shared = _read_shared(s["id"])
                if not shared and not opened.get("title") and \
                        (s.get("name") or "").startswith("Local Terminal"):
                    title = await _next_tab_title(p, tag=tag)
                    try:
                        await _rename_tab(p, s, title)
                    except Exception:
                        pass
                    else:
                        s["name"] = title
                with contextlib.suppress(Exception):
                    if not shared:
                        # 共享 tab 已经 attach 在 tmux 里：缺 .shell 缓存时探测会
                        # 把命令敲进当前 pane，而加入共享 tab 本身不允许键入。
                        await _ensure_shell(p, s)
                state = _read_tmux(s["id"], tag)
                if state:
                    with contextlib.suppress(Exception):
                        await _tmux_oob_ready(p, s, state)
                        state = _read_tmux(s["id"], tag) or state
                    tmux_info = {"enabled": True, "version": state.get("version"),
                                 "state": state, "note": "已在 tmux 模式"}
                else:
                    tmux_info = await _tmux_reuse_probe(p, s, tag, bool(shared))
                which = ("primary tab" if primary is not None
                         and s["id"] == primary["id"] else "non-primary tab")
                head = (f"[{s['name']}] reused existing tab {s['id'][:8]} ({which}) — "
                        f"connected. Claimed by session_tag {tag!r}; use "
                        f"session='{s['id'][:8]}'.")
            else:
                s, opened_id = await _open_tagged_local(p, tag)
                tmux_info = await _tmux_after_connect(
                    p, s, tag, allow_join=not new_tab)
                if s["id"] != opened_id:
                    # 竞态接管：另一个 agent 抢先建成了共享 tab，本调用刚开的那个已经
                    # 被关掉，命令落在已有的那个上。
                    head = (f"[{s['name']}] reused existing shared tab "
                            f"{s['id'][:8]} — connected. Claimed by session_tag "
                            f"{tag!r}; use session='{s['id'][:8]}'.")
                else:
                    head = (f"[{s['name']}] opened as tab {s['id'][:8]} — tab #{ordinal} "
                            f"for session_tag {tag!r}, connected. Claimed by this session; "
                            f"use session='{s['id'][:8]}'.")
            sessions = await p.call("sessions")
            primary = _sync_primary(sessions, tag)
            keep = {s["id"]}
            if primary is not None:
                keep.add(primary["id"])
            closed, kept = await _converge_extra_tabs(p, sessions, tag, keep)
    return head + _convergence_note(adopted, closed, kept) + _tmux_note(tmux_info)


# ---------- dashboard updates from host-driven calls -------------------------
# run_on_host / run_script drive a remote host, but the panel explaining *what is
# happening* on that host lives in that host's tab. These helpers write it only through
# the out-of-band channel: the screen path types into a pane and can create kcctl-*
# windows, which housekeeping must never do. Every failure is a returned note, never
# an exception, and a dashboard write can never change a command's result.
_DASH_SECRET_KV = re.compile(
    r"(?i)\b(password|passwd|token|secret|apikey|api[_-]?key|key)(\s*[=:]\s*)"
    r"(\"[^\"]*\"|'[^']*'|\S+)")
_DASH_SECRET_FLAG = re.compile(
    r"(?i)(--?(?:password|passwd|token|secret|apikey|api-key|key)\s+)(\S+)")


def _dash_command_summary(command: str, limit: int = 80) -> str:
    """One redacted line for the panel: whitespace collapsed, secret values masked,
    then truncated to `limit` characters."""
    text = " ".join((command or "").split())
    text = _DASH_SECRET_KV.sub(lambda m: f"{m.group(1)}{m.group(2)}***", text)
    text = _DASH_SECRET_FLAG.sub(lambda m: f"{m.group(1)}***", text)
    return text[:limit] + ("…" if len(text) > limit else "")


async def _dash_action_for_tab(p: Page, s: dict, tag: str | None, *,
                               goal: str | None = None, stage: str | None = None,
                               note: str | None = None,
                               create: bool = False) -> str:
    """Update one host's dashboard. Returns "" on success or one explanatory line.

    `create=True` (a goal/stage was passed) may create the work window + dashboard when
    the tab is in tmux mode but has none. Without it, a missing dashboard is left
    alone. An unavailable out-of-band channel always skips — this path never falls back
    to the screen channel. Never raises and never influences the command's result."""
    name = s.get("name") or s["id"][:8]
    tm = _read_tmux(s["id"], tag)
    if tm is None:
        return (f"[{name}] 面板：该 tab 是 plain 模式，没有 dashboard 可更新"
                if (goal or stage) else "")
    kind, why = None, ""
    with contextlib.suppress(Exception):
        kind, why = await _tmux_oob_ready(p, s, tm)
    if not kind:
        return (f"[{name}] 面板：带外通道不可用，已跳过 dashboard 更新"
                + (f"（{why[:OOB_DIAG_LIMIT]}）" if why else ""))
    try:
        owner = tm.get("owner") or _tmux_owner(tm.get("tag"), bool(tm.get("temp")))
        if create:
            windows, panes = await _tmux_work_window_ensure(p, s, tm, owner)
        else:
            windows, panes = await _tmux_live(p, s, tm)
        found = _tmux_find_dashboard(windows, panes, owner,
                                     tm.get("work_base") or tm.get("work_name"))
        dash = found[1] if found else None
        if dash is None:
            return f"[{name}] 面板：没有可用的 dashboard pane" if create else ""
        window = next((w for w in windows if w["id"] == dash["window"]), None)
        width = max(1, int(dash.get("width") or 80) - 1)
        height = int(dash.get("height") or 24)
        window_name = window["name"] if window else None
        existing = await _tmux_dash_read(p, s, tm, dash, owner, window_name)
        if existing is None:
            return (f"[{name}] 面板：读不到现有内容，已跳过更新"
                    "（避免把已有的任务清单覆盖成初步面板）")
        if any(line == DASH_END_MARK for line in existing.splitlines()):
            # 全部子任务完成、循环已交还 shell：自动刷新不复活它；下次 progress 才接管。
            return ""
        # §3.5：自动刷新没有显式 tasks；有 DSH todo 时优先用它重建子任务段。
        # 手动面板（header 不含 DSH todo）保持 footer-only，尊重「手动覆盖自动」。
        # 未结束的「正在做」段落必须活过这次刷新；全部 done 的则随刷新清掉。
        entry = _doing_entry(existing)
        doing = entry["lines"] if entry is not None and not entry["finished"] else None
        dsh_tasks, dsh_label = _read_dsh_todos(tag) if tag else (None, "")
        text = None
        if dsh_tasks and _dashboard_task_source(existing) != "manual":
            text = _dashboard_render(
                goal or _dashboard_goal_text(existing), dsh_tasks, note,
                width=width, height=height, who=owner, source=dsh_label,
                doing=doing)
        else:
            base = existing if doing else _dashboard_strip_doing(existing)
            text = _dashboard_patch_footer(base, note, width=width)
        if text is None:
            if doing:
                # 没有子任务段可保留（例如只有目标 + 段落的旧面板）：重绘目标与段落，
                # 命令摘要进最近一行，不额外塞预备期内容。
                text = _dashboard_render(
                    goal or _dashboard_goal_text(existing), [], note,
                    width=width, height=height, who=owner, doing=doing)
            else:
                text = _dashboard_render(
                    goal or _dashboard_goal_text(existing), [], None,
                    width=width, height=height, who=owner,
                    stage=stage or ("正在执行远程命令" if goal else None),
                    activity=[note] if note else None)
        wrote, err = await _tmux_dash_write(
            p, s, tm, dash, text, owner, window_name)
        if not wrote:
            return f"[{name}] 面板未更新：{err}"
        if _tmux_dash_handed_back(dash):
            with contextlib.suppress(Exception):
                await _tmux_dash_resume(p, s, tm, dash, int(time.time()))
        return ""
    except Exception as e:
        return f"[{name}] 面板未更新：{e}"


async def _run_one_host(name: str, command: str, timeout: int, sudo: bool,
                        claimed: dict, opened: list[dict] | None = None,
                        tag: str | None = None, goal: str | None = None,
                        stage: str | None = None) -> tuple[dict, dict, str]:
    async with Page() as p:
        # 连接（等提示符 / probe / tmux attach）不持 tag 锁：`_connect_tab` 自己按
        # 主机串行化 tab 的创建与复用，同 tag 在别的 tab 上的调用不必等这次连接。
        r = await _connect_tab(name, probe=False, ready=True,
                               wait=min(CONNECT_WAIT_MAX, max(10, timeout)), tag=tag,
                               tmux=True)
        s = r["s"]
        # Only a claim THIS call created may be released at the end. Releasing one the
        # caller already held (connect_host, then run_on_host on the same host) would
        # take the tab out from under its own session's next command, and hand
        # another session the gap.
        if r.get("new_claim"):
            claimed[s["id"]] = s["name"]
        if not s["connected"]:
            raise RuntimeError(f"tab {s['id'][:8]} opened but never connected. "
                               + (r.get("trouble") or "read_terminal to see why")
                               + "; the tab stays open so you can read it"
                               + ("" if r.get("new_claim")
                                  else ", and your existing claim on it is untouched"))
        # A tab that never connected is deliberately left open for diagnosis. Once it
        # did connect, this call may close it afterwards if close_after=true.
        if opened is not None and r.get("kind") == "opened":
            opened.append(s)
        async with _tag_lock(tag):
            live = await _resolve(p, s["id"][:8], strict=True, tag=tag)
            # 面板先行：goal/stage 明确要求时连 dashboard 一起建；否则只更新已有面板。
            # 失败只留一行 note，绝不影响下面的命令。
            dash_note = await _dash_action_for_tab(
                p, live, tag, goal=goal, stage=stage,
                note=_dash_command_summary(command), create=bool(goal or stage))
            tm = _read_tmux(live["id"], tag)
            if tm is None:
                # plain 模式：同一块屏无法并发，执行段留在 tag 锁内（决策表要求串行）。
                async with _tab_lock(live):
                    _require_claim(live, tag)
                    out = await _exec(p, live, command, timeout, sudo=sudo)
                    _touch_claim(live, tag)
            else:
                _require_claim(live, tag)
        # tmux 模式：派发到本次调用自己的 task pane 不在 tag 锁内，同 tag 的其它调用
        # 可以在命令运行期间继续工作。
        if tm is not None:
            out = await _tmux_exec(p, live, command, timeout, sudo=sudo, tag=tag)
            _touch_claim(live, tag)
    # 连接时探测到的版本门控结果不能跟着 r 一起丢掉：放到 out 上带出去，由
    # _run_on_host_tagged 收集进结果头部，避免被长输出挤到最后。询问过就以询问
    # 结局代替 ⚠ 文本（两者是同一件事的两种送达方式）。
    info = r.get("tmux")
    ask = _tmux_ask_result(info)
    if ask is not None:
        out["tmux_ask_note"] = ask
    else:
        gate_note = _tmux_gate_broadcast(s["id"], info)
        if gate_note:
            out["tmux_gate_note"] = gate_note
    return out, s, dash_note


async def _live_temp_tab(p: Page, s: dict) -> dict:
    """The current session record for a temporary tab, by exact id. Deliberately does not
    go through _resolve: an untagged caller must not inspect any tag's .opened state."""
    live = next((x for x in await p.call("sessions") if x["id"] == s["id"]), None)
    if live is None:
        raise RuntimeError(f"临时 tab {s['id'][:8]} disappeared before it could be used")
    return live


async def _run_one_temp_host(name: str, command: str, timeout: int,
                             sudo: bool) -> tuple[dict, dict, str]:
    """Connect temporarily, run one command, and close the tab even on failure."""
    r = await _connect_tab(name, probe=False, ready=True, temp=True,
                           wait=min(CONNECT_WAIT_MAX, max(10, timeout)), tmux=True)
    s = r["s"]
    out, err, note = None, None, ""
    async with Page() as p:
        try:
            if not s["connected"]:
                raise RuntimeError(f"临时 tab {s['id'][:8]} opened but never connected. "
                                   + (r.get("trouble") or "read_terminal to see why"))
            if r.get("prompt_error"):
                raise RuntimeError(r["prompt_error"])
            live = await _live_temp_tab(p, s)
            if _read_tmux(live["id"]):
                out = await _tmux_exec(p, live, command, timeout, sudo=sudo)
            else:
                async with _tab_lock(live):
                    out = await _exec(p, live, command, timeout, sudo=sudo)
            info = r.get("tmux")
            ask = _tmux_ask_result(info)
            if ask is not None:
                out["tmux_ask_note"] = ask
            else:
                gate_note = _tmux_gate_broadcast(live["id"], info)
                if gate_note:
                    out["tmux_gate_note"] = gate_note
        except Exception as e:
            err = e
        finally:
            note = await _close_temp(p, s)
    if err is not None:
        if "未能关闭" in note:
            if isinstance(err, SudoRefused):
                raise SudoRefused(f"{err}; {note}") from err
            raise RuntimeError(f"{err}; {note}") from err
        raise err
    return out, s, note


def _host_names(hosts: list[str] | str) -> list[str]:
    names = [hosts] if isinstance(hosts, str) else list(hosts)
    names = [n for n in (str(x).strip() for x in names) if n]
    if not names:
        raise ValueError("hosts is empty")
    if len(names) > HOSTS_MAX:
        raise ValueError(f"at most {HOSTS_MAX} hosts per call ({len(names)} given)")
    return names


@mcp.tool(annotations=EXEC)
async def run_on_host(hosts: list[str] | str, command: str, timeout: int = 60,
                      sudo: bool = False, repeat: int = 1, interval: int = 0,
                      keep: bool = False, close_after: bool = False,
                      goal: str | None = None, stage: str | None = None,
                      session_tag: str | None = None) -> str:
    """Run ONE command on one or SEVERAL saved hosts in a SINGLE call: it connects (or
    reuses a tab), claims, runs and releases by itself, so no connect_host /
    claim_terminal / run_command / release_terminal round trips are needed.
    Each entry of `hosts` is a host label, an exact address, or a `#<local_id>` from
    list_hosts. Each host reports its own output and `exit=N`; a host that fails is
    reported and the others still run. Hosts are done one at a time, never in parallel,
    so a command can never land in the wrong tab. Per-host output is capped, so aggregate
    on the remote side (grep / awk / sort | uniq -c) rather than returning everything.
    `repeat` / `interval`: take N samples of the same command, round 1 across every host,
    then wait `interval` seconds and do round 2.
    `session_tag` scopes tabs: with it, this tag's tabs are reused and kept isolated;
    without it, every host gets a temporary tab that is closed immediately after the
    command, whether it succeeded, failed or timed out. `keep=true` therefore needs a
    session_tag (a temporary tab cannot be kept).
    `sudo=true` as in run_command. `keep=true` leaves tagged tabs claimed for follow-up.
    `close_after=true` closes the tagged tab(s) THIS call newly opened after every round;
    a tab that was reused is never closed, and a tab that never connected is left open
    for diagnosis. When the tab is in tmux mode the command runs in a task pane, so a
    timed-out host keeps its pane and is reported as still running.
    `goal` / `stage` (same meaning as in progress) also update **every** host's own
    dashboard before the command runs; when the host is in tmux mode but has no
    dashboard yet, one is created. Without them only a dashboard that already exists is
    refreshed with a redacted 80-character summary of the command as its latest action
    (never creating one). These updates only ever use the out-of-band channel: without
    it they are skipped and one line says so. A dashboard failure never changes the
    command's output or exit status.

    Long task: the foreground block lasts TERMIUS_TOOL_WAIT_SECONDS (default 45 s,
    capped at 100 s). A sweep still running then returns `status=running job=<id>`;
    poll `job_output(job=<id>)` for new output, state and a summary exit code (0 only
    when every host succeeded). `timeout` still bounds each host's command."""
    if _JOB_CURRENT.get() is None:
        return await _dispatch_job(
            "run_on_host", _sanitize_session_tag(session_tag),
            run_on_host(hosts=hosts, command=command, timeout=timeout, sudo=sudo,
                        repeat=repeat, interval=interval, keep=keep,
                        close_after=close_after, goal=goal, stage=stage,
                        session_tag=session_tag),
            None)
    names = _host_names(hosts)
    if "\n" in command or "\r" in command:
        raise ValueError("one command per call (no newlines); use run_script for a script")
    timeout = max(1, min(int(timeout), JOB_TIMEOUT_MAX_SECONDS))
    repeat = max(1, min(int(repeat), 10))
    interval = max(0, min(int(interval), 300))
    cap = max(20, MAX_LINES // (len(names) * repeat))
    goal = _progress_text(goal, 300) or None
    stage = _progress_text(stage, 300) or None
    tag = _sanitize_session_tag(session_tag)
    if not tag:
        if keep:
            raise RuntimeError("keep=true 需要 session_tag；未传时临时 tab 会在执行后关闭。")
        out = await _run_on_host_temp(names, command, timeout, sudo, repeat, interval, cap)
        if goal or stage:
            out += ("\n(未传 session_tag：临时 tab 没有持久 dashboard，"
                    "已跳过 goal/stage 面板更新)")
        _job_record_multi(out)
        return out

    # tag 锁由每个 host 的 tab 解析段自己持有（_run_one_host）；命令执行段在锁外，
    # 同一个 tag 的其它调用不必等这一轮扫完所有主机。
    out = await _run_on_host_tagged(names, command, timeout, sudo, repeat, interval,
                                    keep, close_after, cap, tag,
                                    goal=goal, stage=stage)
    _job_record_multi(out)
    return out


async def _run_on_host_temp(names: list[str], command: str, timeout: int, sudo: bool,
                            repeat: int, interval: int, cap: int) -> str:
    blocks, note_lines, ok, failed = [], [], 0, 0
    sudo_dead: dict[str, str] = {}
    for rnd in range(1, repeat + 1):
        if rnd > 1 and interval:
            await asyncio.sleep(interval)
        for name in names:
            label = name if repeat == 1 else f"{name} round {rnd}/{repeat}"
            key = name.strip().lower()
            if key in sudo_dead:
                failed += 1
                blocks.append(f"=== {label} SKIPPED: {sudo_dead[key]}")
                continue
            try:
                out, s, note = await _run_one_temp_host(name, command, timeout, sudo)
            except SudoRefused as e:
                failed += 1
                blocks.append(f"=== {label} FAILED: {e}")
                sudo_dead[key] = (f"sudo was refused on this host in round {rnd}; the "
                                  "password was not typed again")
                continue
            except Exception as e:
                failed += 1
                blocks.append(f"=== {label} FAILED: {e}")
                continue
            ok += 1
            body = _cap(out["body"], cap) if out["body"] else "(no output)"
            ask = out.get("tmux_ask_note")
            if isinstance(ask, dict):
                line = (f"{ask.get('prefix') or '⚠'} {name} [{s['id'][:8]}]: "
                        f"{ask.get('text')}")
            else:
                gate_note = out.get("tmux_gate_note") or ""
                line = f"⚠ {name} [{s['id'][:8]}]: {gate_note}" if gate_note else ""
            if line and line not in note_lines:
                note_lines.append(line)
            blocks.append(f"=== {label} [{s['id'][:8]}]" + _rc_bit(out) + f"; {note}\n"
                          + body)
    head = f"{len(names)} host(s), {ok} ok, {failed} failed"
    if repeat > 1:
        head += f", {repeat} rounds {interval}s apart"
    head += "; 临时 tab 在每次执行后关闭"
    return "\n".join([head] + note_lines + blocks)


async def _run_on_host_tagged(names: list[str], command: str, timeout: int, sudo: bool,
                              repeat: int, interval: int, keep: bool, close_after: bool,
                              cap: int, tag: str, goal: str | None = None,
                              stage: str | None = None) -> str:
    blocks, note_lines, ok, failed, claimed = [], [], 0, 0, {}
    opened_tabs: list[dict] = []
    # A host that refused sudo is not asked again in a later round or a repeated name:
    # the password is already known to be wrong, and three tries lock the account.
    sudo_dead: dict[str, str] = {}
    try:
        for rnd in range(1, repeat + 1):
            if rnd > 1 and interval:
                await asyncio.sleep(interval)
            for name in names:
                label = name if repeat == 1 else f"{name} round {rnd}/{repeat}"
                key = name.strip().lower()
                if key in sudo_dead:
                    failed += 1
                    blocks.append(f"=== {label} SKIPPED: {sudo_dead[key]}")
                    continue
                try:
                    out, s, dash_note = await _run_one_host(
                        name, command, timeout, sudo, claimed, opened_tabs, tag,
                        goal=goal, stage=stage)
                except SudoRefused as e:
                    failed += 1
                    blocks.append(f"=== {label} FAILED: {e}")
                    sudo_dead[key] = (f"sudo was refused on this host in round {rnd}; the "
                                      "password was not typed again")
                    continue
                except Exception as e:          # one host must not take the others down
                    failed += 1
                    blocks.append(f"=== {label} FAILED: {e}")
                    continue
                ok += 1
                ask = out.get("tmux_ask_note")
                if isinstance(ask, dict):
                    line = (f"{ask.get('prefix') or '⚠'} {name} [{s['id'][:8]}]: "
                            f"{ask.get('text')}")
                else:
                    gate_note = out.get("tmux_gate_note") or ""
                    line = (f"⚠ {name} [{s['id'][:8]}]: {gate_note}"
                            if gate_note else "")
                if line and line not in note_lines:
                    note_lines.append(line)
                blocks.append(f"=== {label} [{s['id'][:8]}]" + _rc_bit(out) + "\n"
                              + (_cap(out["body"], cap) if out["body"] else "(no output)")
                              + (f"\n{dash_note}" if dash_note else ""))
    finally:
        if not keep:
            for tid in claimed:
                with _claims_mutex():
                    if _mine(_read_claim(tid), tag):
                        _claim_path(tid).unlink(missing_ok=True)
    close_note = ""
    if close_after:
        if opened_tabs:
            # 只关「本次新开、且此刻仍无人认领」的 tab：finally 里已经先释放了本次的
            # claim，同 tag 的并发调用可能已经复用并重新认领了它。
            closed, close_errors = await _close_tabs(opened_tabs, tag=tag,
                                                     require_unclaimed=True)
            close_note = f"; closed {closed} tab(s) newly opened by this call"
            if close_errors:
                close_note += "; skipped closing: " + " / ".join(close_errors)
        else:
            close_note = "; close_after: no tab was newly opened, reused tab left open"
    head = f"{len(names)} host(s), {ok} ok, {failed} failed"
    if repeat > 1:
        head += f", {repeat} rounds {interval}s apart"
    if keep:
        head += "; tabs left claimed"
    elif close_after:
        head += "; tabs released"
    else:
        head += "; tabs released (they stay open for reuse)"
    return "\n".join([head + close_note] + note_lines + blocks)


# ---------- file transfer ---------------------------------------------------
# run_script still uploads its script through the terminal (it then runs it with the
# shell's own interpreter), so that path keeps the keyboard-sized cap. put_file/get_file
# go through Termius' SFTP channel and are not capped by this.
XFER_MAX = 256 * 1024
XFER_CHUNK = 1024
XFER_DIR = Path(os.environ.get("TERMIUS_FILE_DIR", _DEFAULT_FILE_DIR))
# BSD base64 has no positional file argument and spells decode -D; GNU uses -d. Reading
# from stdin and trying both spellings covers Linux, macOS and the old userlands.
B64_DEC = "base64 -d < {src} > {dst} 2>/dev/null || base64 -D < {src} > {dst}"
# NOT `md5sum < src | cut ... || md5 -q src`: a pipeline's status is the LAST command's,
# so on a host without md5sum that would exit 0 with empty output and the fallback would
# never run -- a verified-looking transfer with no checksum behind it.
MD5 = ("if command -v md5sum >/dev/null 2>&1; then md5sum < {src} | cut -d' ' -f1; "
       "else md5 -q {src}; fi")


def _one_line(value: str | None, what: str) -> str | None:
    """A newline in any of these ends the command line early, so the rest of it -- the
    exit-code marker included -- becomes a second command. run_command refuses newlines
    for the same reason."""
    if value is not None and ("\n" in value or "\r" in value):
        raise ValueError(f"{what} must be a single line (no newlines)")
    return value


@contextlib.asynccontextmanager
async def _target(host: str | None, session: str | None, timeout: int, keep: bool = False,
                  tag: str | None = None, temp: bool = False,
                  create_local: bool = False, ready: bool = False,
                  tmux: bool = False, gate_sink: list | None = None):
    """Yield (page, tab) for a saved host, a tab this tag claimed, or a tag's own idle
    tab when neither is named.

    `temp=True` opens a one-shot tab (host required, or local when create_local) and
    closes it in this context's finally, even on failure. `tag` scopes every lookup and
    claim. The tab lock is held throughout, so a multi-step transfer cannot be
    interleaved with another caller's command.

    `gate_sink`, when given, collects (tab id, tmux info) from a host connection so the
    caller can broadcast the version-gate note after its own work has succeeded; a
    probe result must not be recorded as told when the result never reaches the user."""
    if (host is None) == (session is None):
        if not (create_local and host is None and session is None):
            raise ValueError("pass exactly one of host= (a saved Termius host, connected "
                             "for you) or session= (a tab this session already claimed)")
    if not tag and not temp:
        raise RuntimeError("_target needs session_tag, or temp=True")
    tid = None
    try:
        if temp:
            if host is not None:
                r = await _connect_tab(host, probe=False, temp=True, ready=ready,
                                       wait=min(CONNECT_WAIT_MAX, max(10, timeout)),
                                       tmux=tmux)
                s = r["s"]
                if gate_sink is not None:
                    gate_sink.append((s["id"], r.get("tmux")))
                if not s["connected"] or r.get("prompt_error"):
                    reason = (r.get("trouble") if not s["connected"] else None) \
                        or r.get("prompt_error") or "read_terminal to see why"
                    async with Page() as p:
                        note = await _close_temp(p, s)
                    raise RuntimeError(f"{reason}; {note}")
                async with Page() as p:
                    try:
                        live = await _live_temp_tab(p, s)
                        if tmux and _read_tmux(live["id"]):
                            yield p, live       # tmux 模式：不跨整个任务持锁
                        else:
                            async with _tab_lock(live):
                                yield p, live
                    except BaseException as e:
                        note = await _close_temp(p, s)
                        if "未能关闭" in note:
                            raise RuntimeError(f"{e}; {note}") from e
                        raise
                    else:
                        await _close_temp(p, s)
            else:
                async with Page() as p:
                    s = await _open_temp_local(p)
                    if tmux:
                        await _tmux_after_connect(p, s, None, temp=True)
                    try:
                        if tmux and _read_tmux(s["id"]):
                            yield p, s
                        else:
                            async with _tab_lock(s):
                                yield p, s
                    except BaseException as e:
                        note = await _close_temp(p, s)
                        if "未能关闭" in note:
                            raise RuntimeError(f"{e}; {note}") from e
                        raise
                    else:
                        await _close_temp(p, s)
            return

        if host is not None:
            # 连接不持 tag 锁：`_connect_tab` 按主机串行化 tab 的创建与复用。
            r = await _connect_tab(host, probe=False, tag=tag,
                                   wait=min(CONNECT_WAIT_MAX, max(10, timeout)),
                                   tmux=tmux)
            if gate_sink is not None:
                gate_sink.append((r["s"]["id"], r.get("tmux")))
            # Same rule as run_on_host: release only a claim this call created. Set
            # before the connected check, so a tab that never comes up does not leave
            # this call's claim sitting on it for the next quarter of an hour.
            if r.get("new_claim"):
                tid = r["s"]["id"]
            if not r["s"]["connected"]:
                raise RuntimeError(f"tab {r['s']['id'][:8]} opened but never connected "
                                   "(host-key or password prompt? read_terminal)")
            session = r["s"]["id"][:8]
        async with Page() as p:
            async with _tag_lock(tag):
                if session is None:
                    sessions = await p.call("sessions")
                    _sweep_markers(sessions, tag=tag)
                    s, opened = await _tab_for_run(p, sessions, tag)
                    if opened:
                        tid = s["id"]
                else:
                    s = await _resolve(p, tid[:8] if tid else session, strict=True,
                                       tag=tag)
            if tmux and _read_tmux(s["id"], tag):
                _require_claim(s, tag)
                yield p, s
                _touch_claim(s, tag)
            else:
                async with _tab_lock(s):
                    _require_claim(s, tag)
                    yield p, s
                    _touch_claim(s, tag)
    finally:
        if not temp and tid and not keep:
            with _claims_mutex():
                if _mine(_read_claim(tid), tag):
                    _claim_path(tid).unlink(missing_ok=True)


async def _step(p: Page, s: dict, command: str, timeout: int, what: str) -> dict:
    """One command that must succeed, or the transfer stops and says where. A missing
    exit code is a failure here, not a pass: without it there is no evidence the step
    worked, and reporting "(mode 755)" for a chmod that never ran is worse than
    stopping."""
    out = await _exec(p, s, command, timeout)
    if out["status"] != "done" or out["rc"] != 0:
        tail = " / ".join(out["body"][-3:]) or "(no output)"
        rc = "none came back" if out["rc"] is None else out["rc"]
        blocked = ("; the tab is blocked until send_key('ctrl-c') or send_key('q') "
                   "escapes it") if out["status"] in ("timeout", "waiting-for-input") else ""
        raise RuntimeError(f"{what} failed (exit={rc}, status={out['status']}): {tail}"
                           + blocked)
    return out


async def _put_bytes(p: Page, s: dict, data: bytes, remote: str, timeout: int) -> str:
    """Type `data` into `remote` and return the md5 both sides agree on."""
    if len(data) > XFER_MAX:
        raise ValueError(f"{len(data)} bytes is over the {XFER_MAX} byte cap for typing a "
                         "file into a terminal; split it or use a real transfer")
    b64 = base64.b64encode(data).decode()
    q = shlex.quote(remote)
    stage = f"/tmp/.kc-{uuid.uuid4().hex[:8]}.b64"
    qs = shlex.quote(stage)
    chunks = [b64[i:i + XFER_CHUNK] for i in range(0, len(b64), XFER_CHUNK)] or [""]
    try:
        for i, chunk in enumerate(chunks):
            # umask 077 while it is created: the staging file holds the whole payload and
            # the destination may hold a key or a config, and the host's default umask is
            # usually 022. A `mode` the caller asked for is applied afterwards.
            await _step(p, s, f"( umask 077; printf '%s' {shlex.quote(chunk)} "
                              f"{'>' if i == 0 else '>>'} {qs} )",
                        timeout, f"writing chunk {i + 1}/{len(chunks)}")
        await _step(p, s, f"( umask 077; {B64_DEC.format(src=qs, dst=q)} )", timeout,
                    "decoding on the host")
        out = await _step(p, s, MD5.format(src=q), timeout, "checksumming on the host")
    finally:
        # From the first chunk on, so a failure half way does not leave the payload
        # sitting in /tmp on the host. A blocked tab is not typed into: the staging file
        # stays there instead, and the caller is told the tab needs ctrl-c.
        with contextlib.suppress(Exception):
            await _exec(p, s, f"rm -f {qs}", timeout)
    remote_md5 = (out["body"][-1].split()[0] if out["body"] else "")
    local_md5 = hashlib.md5(data).hexdigest()
    if remote_md5 != local_md5:
        raise RuntimeError(f"the file arrived corrupted: host md5 {remote_md5 or '(none)'} "
                           f"!= local {local_md5}; {remote} may be partial")
    return local_md5


def _mode_value(mode: str | None) -> int | None:
    """The `mode` tool argument is a string like "755"; SFTP wants the numeric mode."""
    if mode is None or mode == "":
        return None
    try:
        return int(mode, 8)
    except ValueError:
        raise ValueError("mode must be an octal string such as '755'") from None


def _stage_content(data: bytes) -> Path:
    """A 0600 file the Termius renderer can read on this same machine. This is the only
    place a `content=` payload touches disk; no bytes cross the CDP wire."""
    XFER_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=XFER_DIR, prefix=".kcstage-", suffix=".bin")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(name, 0o600)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise
    return Path(name)


async def _sftp_call(p: Page, s: dict, method: str, args: tuple,
                     timeout: int, what: str):
    """Call a bridge SFTP method and keep a dead CDP connection from hanging the tool.
    The renderer enforces the same timeout and closes its SFTP channel; this outer guard
    only covers a renderer that stopped answering."""
    try:
        return await asyncio.wait_for(p.call(method, s["id"], *args), timeout + 15)
    except asyncio.TimeoutError:
        raise RuntimeError(f"{what} did not finish within {timeout}s") from None
    except RuntimeError as e:
        raise RuntimeError(f"{what} failed: {e}") from None


@mcp.tool(annotations=EXEC)
async def put_file(remote_path: str, content: str | None = None, local_path: str | None = None,
                   host: str | None = None, session: str | None = None,
                   mode: str | None = None, timeout: int = 60, keep: bool = False,
                   session_tag: str | None = None) -> str:
    """Write a file onto a host through Termius' own SFTP channel: `content` (or
    `local_path` read on this machine) is handed to the renderer as a local staging path,
    so nothing is typed into the terminal and there is no 256 KB keyboard cap. The file is
    streamed over the SSH connection Termius already holds, so password-only hosts work
    too. The remote size is always checked; md5 is read back and compared for files up to
    64 MB. `mode` (e.g. "755") is applied after the write.
    Target: `host=` a saved Termius host (connected and released for you) or `session=`
    a tab you hold. With `session_tag`, tabs are reused and kept isolated per tag.
    Without it, `host=` uses a temporary connection that is closed immediately after the
    transfer; `session=` needs a tag because a temporary call may not close someone
    else's tab. `keep=true` needs a tag.

    Long transfer: the foreground block lasts TERMIUS_TOOL_WAIT_SECONDS (default 45 s,
    capped at 100 s). An upload still running then returns `status=running job=<id>`;
    `job_output(job=<id>)` reports bytes sent / total / percentage, current and average
    speed, time left, and the final result. `timeout` still bounds the transfer itself."""
    if _JOB_CURRENT.get() is None:
        return await _dispatch_job(
            "put_file", _sanitize_session_tag(session_tag),
            put_file(remote_path=remote_path, content=content, local_path=local_path,
                     host=host, session=session, mode=mode, timeout=timeout,
                     keep=keep, session_tag=session_tag),
            None)
    if (content is None) == (local_path is None):
        raise ValueError("pass exactly one of content= or local_path=")
    _one_line(remote_path, "remote_path")
    _one_line(mode, "mode")
    mode_int = _mode_value(mode)
    tag = _sanitize_session_tag(session_tag)
    if not tag:
        if session is not None:
            raise RuntimeError("put_file 的 session= 需要 session_tag；未传时无法关闭一个"
                               "不属于临时调用的 tab。请传 session_tag，或改用 host=。")
        if keep:
            raise RuntimeError("keep=true 需要 session_tag；临时连接会在传完后关闭。")
        if host is None:
            raise ValueError("pass host= (temporary, closed after the transfer) when no "
                             "session_tag is supplied")
    if local_path is not None:
        src = Path(local_path)
        if not src.is_file():
            raise ValueError(f"local_path is not a file: {local_path}")
        size = src.stat().st_size
        md5 = hashlib.md5()
        with src.open("rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                md5.update(chunk)
        local_md5 = md5.hexdigest()
        stage = None
    else:
        data = content.encode()
        size = len(data)
        local_md5 = hashlib.md5(data).hexdigest()
        stage = _stage_content(data)
    try:
        async with _target(host, session, timeout, keep, tag=tag,
                           temp=not tag) as (p, s):
            _job_transfer("put", s["id"], size, remote_path, label=s.get("name"))
            transfer_key = _JOB_CURRENT.get().source.get("transfer_key")
            remote = await _sftp_call(
                p, s, "sftpPut",
                (str((stage or src).resolve()), remote_path, mode_int, size, timeout,
                 transfer_key),
                timeout, f"SFTP upload to {remote_path}")
            if remote.get("size") != size:
                raise RuntimeError(f"the upload is {remote.get('size')} bytes on the host, "
                                   f"expected {size}; {remote_path} may be partial")
            if remote.get("md5") is not None and remote["md5"] != local_md5:
                raise RuntimeError(f"the file arrived corrupted: host md5 {remote['md5']} "
                                   f"!= local {local_md5}; {remote_path} may be partial")
    finally:
        if stage is not None:
            stage.unlink(missing_ok=True)
    check = (f"md5 {local_md5} verified on both sides" if remote.get("md5") is not None
             else f"md5 {local_md5}, remote size {size} verified (md5 read-back skipped)")
    note = _temp_note(s, not tag)
    _job_record_rc(0)
    return (f"[{s['name']}] wrote {size} bytes to {remote_path}"
            + (f" (mode {mode})" if mode else "") + ", " + check
            + (f"; {note}" if note else ""))


@mcp.tool(annotations=EXEC)
async def get_file(remote_path: str, host: str | None = None, session: str | None = None,
                   max_bytes: int = 256 * 1024 * 1024, timeout: int = 60,
                   inline: bool = False, keep: bool = False,
                   session_tag: str | None = None) -> str:
    """Copy a file off a host through Termius' own SFTP channel and return its local path,
    size and md5 -- not its contents, so a big file cannot flood the conversation.
    `inline=true` also returns the text when it is small. `max_bytes` (default 256 MB) is
    an accidental-download guard, checked against the remote size with SFTP stat before
    anything is transferred; it is not an SFTP limit. Ordinary files need no override;
    raise it if you really need a larger file, and for a very large file reducing it on
    the host first (grep / tail / sort | uniq -c) is usually cheaper.
    With `session_tag`, tabs are reused and isolated per tag. Without it, `host=` uses a
    temporary connection closed immediately after the read; `session=` needs a tag
    because a temporary call may not close someone else's tab.

    Long transfer: the foreground block lasts TERMIUS_TOOL_WAIT_SECONDS (default 45 s,
    capped at 100 s). A download still running then returns `status=running job=<id>`;
    `job_output(job=<id>)` reports bytes received / total / percentage, current and
    average speed, time left, and the final local path. `timeout` still bounds the
    transfer itself."""
    if _JOB_CURRENT.get() is None:
        return await _dispatch_job(
            "get_file", _sanitize_session_tag(session_tag),
            get_file(remote_path=remote_path, host=host, session=session,
                     max_bytes=max_bytes, timeout=timeout, inline=inline,
                     keep=keep, session_tag=session_tag),
            None)
    _one_line(remote_path, "remote_path")
    tag = _sanitize_session_tag(session_tag)
    if not tag:
        if session is not None:
            raise RuntimeError("get_file 的 session= 需要 session_tag；未传时无法关闭一个"
                               "不属于临时调用的 tab。请传 session_tag，或改用 host=。")
        if keep:
            raise RuntimeError("keep=true 需要 session_tag；临时连接会在读完后关闭。")
        if host is None:
            raise ValueError("pass host= (temporary, closed after the read) when no "
                             "session_tag is supplied")
    XFER_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    local = XFER_DIR / f"{re.sub(r'[^A-Za-z0-9._-]', '_', Path(remote_path).name)}"
    part = XFER_DIR / f".kcget-{uuid.uuid4().hex[:8]}.part"
    try:
        async with _target(host, session, timeout, keep, tag=tag,
                           temp=not tag) as (p, s):
            try:
                att = await _sftp_call(p, s, "sftpStat", (remote_path, timeout),
                                       timeout, f"sizing {remote_path}")
            except RuntimeError as e:
                raise RuntimeError(f"could not read the size of {remote_path}: {e}") from None
            n = int(att.get("size") or 0)
            if n > max_bytes:
                raise ValueError(f"{remote_path} is {n} bytes, over max_bytes={max_bytes}. "
                                 "This is the accidental-download guard, not an SFTP "
                                 "limit: raise max_bytes if you really need this file. "
                                 "For a very large file, reducing it on the host first "
                                 "(tail / grep / sort | uniq -c) is usually cheaper than "
                                 "moving it all")
            _job_transfer("get", s["id"], n, remote_path, part=str(part),
                          label=s.get("name"))
            _job_source(local=str(local))
            got = await _sftp_call(
                p, s, "sftpGet",
                (remote_path, str(part.resolve()), n, max_bytes, timeout),
                timeout, f"SFTP download of {remote_path}")
            if got.get("size") != n:
                raise RuntimeError(f"{remote_path} is {n} bytes on the host but "
                                   f"{got.get('size')} came back; treat this as a failed "
                                   "read")
        if not part.exists():
            raise RuntimeError(f"the SFTP download of {remote_path} produced no local file")
        data = part.read_bytes()
        md5 = hashlib.md5(data).hexdigest()
        if got.get("md5") is not None and got["md5"] != md5:
            raise RuntimeError(f"what came back for {remote_path} does not match the "
                               f"renderer: md5 {md5} here, {got['md5']} there; treat this "
                               "as a failed read")
        os.replace(part, local)
        os.chmod(local, 0o600)
    finally:
        part.unlink(missing_ok=True)
    head = (f"[{s['name']}] {remote_path} -> {local} ({len(data)} bytes, "
            f"md5 {md5})")
    note = _temp_note(s, not tag)
    if note:
        head += f"; {note}"
    _job_record_rc(0)
    if inline and len(data) <= 4096:
        try:
            return head + "\n" + data.decode()
        except UnicodeDecodeError:
            return head + "\n(not text, so not shown inline)"
    return head


# ---------- local script execution (Windows / PowerShell tabs) ---------------
# A Windows Local Terminal tab runs PowerShell 5.1, and a script must NOT be handed to
# it inline: PowerShell re-parses the quotes and a failing script then reports exit 0
# (measured: `& bash.exe -lc '...; exit 42'` came back 0). So on this machine the script
# and its arguments are written to files and a tiny wrapper runs them; the terminal only
# ever sees the wrapper's path, never the caller's text.
GIT_BASH_PATHS = (
    r"C:\Program Files\Git\bin\bash.exe",
    r"C:\Program Files\Git\usr\bin\bash.exe",
    r"C:\Program Files\Git\bin\sh.exe",
    r"C:\Program Files\Git\usr\bin\sh.exe",
)

# The wrapper runs the script in a child process, so `exit N` and an unhandled error both
# arrive as the child's exit code, and the wrapper's own exit code is the script's.
LOCAL_WRAPPER = """\
$ErrorActionPreference = 'Continue'
$cfg = Get-Content -Raw -Encoding UTF8 -LiteralPath __CFG__ | ConvertFrom-Json
$scriptArgs = @()
if ($cfg.args -ne $null) { $scriptArgs = @($cfg.args) }
if ($cfg.mode -eq 'powershell') {
    & $cfg.ps_exe -NoProfile -ExecutionPolicy Bypass -File $cfg.script @scriptArgs
} else {
    # Mirrors PAGER_ENV. This powershell.exe is a child of the tab, so these variables
    # reach only the script interpreter and vanish when this wrapper exits.
    $env:PAGER = 'cat'
    $env:GIT_PAGER = 'cat'
    $env:LESS = 'FRX'
    $interp = @()
    if ($cfg.interp_args -ne $null) { $interp = @($cfg.interp_args) }
    & $cfg.exe @interp $cfg.script @scriptArgs
}
$rc = $LASTEXITCODE
if ($null -eq $rc) { $rc = 0 }
exit $rc
"""

# Script file suffix and encoding per interpreter. PowerShell 5.1 reads a .ps1 without a
# BOM as GBK, so Chinese turns into mojibake; utf-8-sig is the only safe encoding there.
SCRIPT_SUFFIX = {
    "powershell": (".ps1", True),
    "bash": (".sh", False),
    "python": (".py", False),
    "perl": (".pl", False),
    "ruby": (".rb", False),
    "node": (".js", False),
}


def _git_bash() -> str | None:
    """Git for Windows' bash. The System32 bash.exe is the WSL launcher, not a shell that
    can run a script from this machine's temp dir, so it is not accepted."""
    for path in GIT_BASH_PATHS:
        if os.path.isfile(path):
            return path
    for name in ("bash", "sh"):
        found = shutil.which(name)
        if found and "git" in found.lower() and "windowsapps" not in found.lower():
            return found
    return None


def _powershell_exe() -> str | None:
    for name in ("powershell", "pwsh"):
        found = shutil.which(name)
        if found and os.path.isfile(found) and "windowsapps" not in found.lower():
            return found
    fallback = (Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
                / "WindowsPowerShell" / "v1.0" / "powershell.exe")
    return str(fallback) if fallback.is_file() else None


def _split_win_args(text: str) -> list[str]:
    """Split an `args` string the way a Windows command line does: whitespace separates,
    single or double quotes group, backslashes stay literal (a Windows path must not be
    eaten as an escape)."""
    out, cur, quote = [], [], None
    for ch in text:
        if quote:
            if ch == quote:
                quote = None
            else:
                cur.append(ch)
        elif ch in "\"'":
            quote = ch
        elif ch.isspace():
            if cur:
                out.append("".join(cur))
                cur = []
        else:
            cur.append(ch)
    if quote:
        raise ValueError("args has an unbalanced quote")
    if cur:
        out.append("".join(cur))
    return out


def _shebang_words(text: str) -> list[str]:
    """The interpreter words of a `#!` line, or [] when the script has none."""
    if not text.startswith("#!"):
        return []
    return _split_win_args(text.split("\n", 1)[0][2:].strip())


def _is_powershell(exe: str) -> bool:
    return Path(exe).name.lower() in ("powershell.exe", "pwsh.exe")


def _resolve_program(words: list[str]) -> tuple[str, list[str]]:
    """(executable, extra argv) for an interpreter request. Nothing is substituted
    silently: an interpreter that is not there is an error, not a different one."""
    if not words:
        raise ValueError("interpreter is empty")
    name, extra = words[0], words[1:]
    low = name.lower()
    if low in ("sh", "bash", "sh.exe", "bash.exe", "/bin/sh", "/bin/bash",
               "/usr/bin/sh", "/usr/bin/bash"):
        exe = _git_bash()
        if not exe:
            raise ValueError(
                "this script needs a POSIX shell, but Git Bash was not found (looked for "
                r"C:\Program Files\Git\bin\bash.exe and for bash/sh on PATH). Install Git "
                'for Windows, or pass interpreter="powershell" to run it as a PowerShell '
                "script.")
        return exe, extra
    if low in ("powershell", "powershell.exe", "pwsh", "pwsh.exe"):
        exe = _powershell_exe()
        if not exe:
            raise ValueError("PowerShell (powershell.exe / pwsh) was not found on this "
                             "machine")
        return exe, extra
    found = shutil.which(name)
    if found and "windowsapps" in found.lower():
        found = None                      # the Microsoft Store alias is not an interpreter
    if found and os.path.isfile(found):
        return found, extra
    if os.path.isfile(name):
        return name, extra
    raise ValueError(f"interpreter {name!r} was not found on PATH")


def _local_plan(text: str, interpreter: str | None) -> tuple[str, str, list[str], str, bool]:
    """(mode, exe, extra args, file suffix, needs BOM) for a script run on THIS machine.

    The interpreter is always named: either explicitly (`interpreter=`) or by the script's
    own `#!` line. Nothing is guessed, because running a script under a different language
    than the caller meant gives a different answer without saying so."""
    if interpreter:
        words = _split_win_args(interpreter)
        exe, extra = _resolve_program(words)
    else:
        shebang = _shebang_words(text)
        if shebang and shebang[0].lower().rsplit("/", 1)[-1] == "env":
            shebang = shebang[1:]
        if not shebang:
            raise ValueError("no interpreter was named for this script: pass "
                             "interpreter= (e.g. \"powershell\", \"bash\", \"python3\") "
                             "or give the script a #! line")
        exe, extra = _resolve_program(shebang)
    mode = "powershell" if _is_powershell(exe) else "exe"
    key = Path(exe).stem.lower()
    suffix, bom = SCRIPT_SUFFIX.get(key, (".sh", False))
    return mode, exe, extra, suffix, bom


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


async def _run_script_local(p: Page, s: dict, text: str, args: str,
                            interpreter: str | None, timeout: int) -> dict:
    """Run a script on THIS machine, through the tab's shell.

    The script and its arguments live in a private directory under TERMIUS_FILE_DIR that
    is unique per call (so two sessions never share a name), and the directory is removed
    when the call ends. Only the wrapper's path is typed into the terminal: the script's
    own text is never echoed there and never passes through PowerShell's parser."""
    mode, exe, extra, suffix, bom = _local_plan(text, interpreter)
    argv = _split_win_args(args)
    XFER_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmpdir = Path(tempfile.mkdtemp(prefix="kcscript-", dir=str(XFER_DIR)))
    try:
        script_path = tmpdir / ("script" + suffix)
        script_path.write_text(text, encoding="utf-8-sig" if bom else "utf-8",
                              newline="\n")
        cfg_path = tmpdir / "args.json"
        cfg_path.write_text(json.dumps(
            {"mode": mode, "script": str(script_path), "args": argv, "exe": exe,
             "interp_args": extra, "ps_exe": _powershell_exe() or ""},
            ensure_ascii=False), encoding="utf-8", newline="\n")
        wrapper_path = tmpdir / "wrapper.ps1"
        wrapper_path.write_text(LOCAL_WRAPPER.replace("__CFG__", _ps_quote(str(cfg_path))),
                               encoding="utf-8-sig", newline="\n")
        ps = _powershell_exe()
        if not ps:
            raise RuntimeError("PowerShell (powershell.exe) was not found on this machine")
        cmd = (f"& {_ps_quote(ps)} -NoProfile -ExecutionPolicy Bypass "
               f"-File {_ps_quote(str(wrapper_path))}")
        return await _exec(p, s, cmd, timeout)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


# ---------- bash semantics on a non-POSIX local tab -------------------------
# A Windows Local Terminal tab runs PowerShell (5.1 rejects `&&` outright), cmd or fish,
# where `a && b`, `$(...)` and `> file` mean something else or nothing. run_bash writes
# the line to a file and has Git Bash read it, so the tab's own shell only ever sees the
# paths of this call's files. A trap in that file records where bash ended, and the tab
# is moved there afterwards so the next command starts in the same directory.

def _fish_quote(value: str) -> str:
    """One fish argument. Single quotes keep `$` literal; only \\ and ' need escaping."""
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _bash_launch(kind: str, bash: str, script: Path) -> str:
    """The one line typed into the tab: shell-specific quoting of two paths this server
    made. The caller's command is NOT part of it."""
    if kind == "powershell":
        return f"& {_ps_quote(bash)} {_ps_quote(str(script))}"
    if kind == "cmd":
        return f'"{bash}" "{script}"'
    # fish: forward slashes for both, so native and MSYS fish agree on the path
    return (f"{_fish_quote(bash.replace(chr(92), '/'))} "
            f"{_fish_quote(script.as_posix())}")


def _bash_script(command: str, cwd_file: Path) -> str:
    """The file Git Bash executes. The EXIT trap is what survives `exit N` and still
    leaves the ending directory behind; the command line itself is untouched, so quotes,
    `$`, backslashes and `!` mean to bash exactly what they mean in bash.

    The pager variables are exported after the trap and before the caller's text. They
    live only in this private Git Bash process: the PowerShell/cmd tab that launched it
    keeps its own environment, and nothing extra appears on the typed command line."""
    return ("__kc_cwd_file=" + shlex.quote(cwd_file.as_posix()) + "\n"
            + "trap 'printf \"%s\" \"$(pwd -W 2>/dev/null || pwd)\" > "
              "\"$__kc_cwd_file\"' EXIT\n"
            + f"export {PAGER_ENV}\n"
            + command + "\n")


def _native_path(path: str) -> str:
    """A path bash reported, as PowerShell/cmd take it. Git Bash says `C:/...` (pwd -W)
    or `/c/...` (plain pwd). A POSIX tab never reaches this."""
    if os.name != "nt":
        return path
    if path.startswith("//"):
        return "\\\\" + path[2:].replace("/", "\\")
    drive = re.fullmatch(r"/([A-Za-z])/(.*)", path)
    if drive:
        path = f"{drive.group(1).upper()}:/{drive.group(2)}"
    return path.replace("/", "\\")


def _cd_cmd(kind: str, path: str) -> str:
    if kind == "powershell":
        return f"Set-Location -LiteralPath {_ps_quote(path)}"
    if kind == "cmd":
        return f'cd /d "{path}"'
    return f"cd {_fish_quote(path.replace(chr(92), '/'))}"


async def _run_bash_git(p: Page, s: dict, kind: str, command: str,
                        timeout: int, tag: str | None = None) -> tuple[dict, str | None]:
    """Run one line under Git Bash; (result, the directory bash ended in or None).

    The script and its cwd file live in a private directory that is removed when the
    call ends. Only _bash_launch's two paths are typed into the terminal."""
    bash = _git_bash()
    if not bash:
        raise ValueError(
            "run_bash runs this line with bash semantics through Git Bash, but Git Bash "
            "was not found (looked for " + GIT_BASH_PATHS[0] + " and for bash/sh on "
            "PATH). Install Git for Windows, or use run_command to run the line in this "
            "tab's own shell.")
    XFER_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmpdir = Path(tempfile.mkdtemp(prefix="kcbash-", dir=str(XFER_DIR)))
    try:
        cwd_file = tmpdir / "cwd.txt"
        script = tmpdir / "command.sh"
        script.write_text(_bash_script(command, cwd_file), encoding="utf-8",
                          newline="\n")
        out = await _exec(p, s, _bash_launch(kind, bash, script), timeout, tag=tag)
        try:
            cwd = cwd_file.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            cwd = ""
        return out, cwd or None
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


async def _sync_bash_cwd(p: Page, s: dict, kind: str, cwd: str,
                         timeout: int) -> str:
    """Move the tab to where bash ended. A note is returned only when it could not."""
    path = _native_path(cwd)
    try:
        out = await _exec(p, s, _cd_cmd(kind, path), min(timeout, 30))
    except Exception as e:
        return f"\n(cwd was not synced to {path}: {e})"
    if out["status"] != "done" or out["rc"] != 0:
        return (f"\n(cwd was not synced to {path}: exit={out['rc']} "
                f"status={out['status']})")
    return ""


async def _run_bash_locked(p: Page, s: dict, command: str, timeout: int,
                           sudo: bool, tag: str | None = None) -> tuple[dict, str]:
    """One run_bash line, with the tab lock already held."""
    _raise_if_dirty(s)
    shell = await _ensure_shell(p, s)
    kind = shell.get("kind")
    if kind == "posix":
        return await _exec(p, s, command, timeout, sudo=sudo, tag=tag), ""
    if sudo:
        raise ValueError(f"sudo=true is only supported on a POSIX shell; this tab is "
                         f"{_shell_name(shell)}")
    if (s.get("protocol") or "").lower() != "local":
        raise ValueError(
            f"run_bash runs Git Bash on THIS machine, but this tab is a REMOTE "
            f"{_shell_name(shell)} session; the line would run on the wrong computer. "
            "Use run_command (the remote shell) or run_on_host.")
    out, cwd = await _run_bash_git(p, s, kind, command, timeout, tag=tag)
    if out["status"] != "done":
        return out, ""                     # the tab is blocked; do not type a cd into it
    if not cwd:
        return out, ("\n(bash did not report its ending directory (an `exec`, or the "
                     "line's own EXIT trap, replaces the one set here); the tab's "
                     "current directory was left unchanged)")
    return out, await _sync_bash_cwd(p, s, kind, cwd, timeout)


@mcp.tool(annotations=EXEC)
async def run_script(script: str | None = None, local_path: str | None = None,
                     host: str | None = None, session: str | None = None,
                     args: str = "", interpreter: str | None = None, timeout: int = 120,
                     sudo: bool = False, keep: bool = False,
                     goal: str | None = None, stage: str | None = None,
                     session_tag: str | None = None) -> str:
    """Run a MULTI-LINE script and get its output and `exit=N` back.

    On a POSIX shell (a remote host, or a POSIX tab) the script is uploaded to a temp file
    on the host, executed there and removed again -- unchanged behaviour.

    On a LOCAL PowerShell tab the script is written to a file on this machine and run
    there by a small wrapper. The script's text is never typed into the terminal and
    never passes through PowerShell's parser: passed inline, PowerShell re-quotes it and
    a failing script reports exit 0.

    Name the interpreter there: `interpreter="powershell"`, `"bash"`, `"python3", ...`,
    or give the script a `#!` line, which names its own interpreter. Without one of the
    two the call is refused rather than run under a language nobody asked for.

    `script` is the text (or `local_path` to read it here). `args` is appended to the
    command on a POSIX tab and passed to the script on a local PowerShell tab.
    `sudo=true` runs the script as root on a POSIX host.

    `session_tag` is the caller's persistent identity. With it, the tag's idle tab is
    reused (or a tagged Local Terminal is opened), and `host=`/`session=` work as before.
    Without it, a temporary tab is opened (remote when `host=` is given, local otherwise)
    and closed immediately after the script finishes or fails. `session=` and `keep=true`
    need a tag because an untagged call may not keep or close a tab it did not create.
    In tmux mode the script is uploaded to a temporary file and run in a task pane (never
    pasted through send-keys as a multi-line string).
    `goal` / `stage` (same meaning as in progress) also update this host's dashboard,
    creating one when the tab is in tmux mode but has none; without them an existing
    dashboard gets the script's first line as its latest action. Dashboard updates only
    use the out-of-band channel (otherwise they are skipped with one note) and never
    change the script's output or exit status.

    Long task: the foreground block lasts TERMIUS_TOOL_WAIT_SECONDS (default 45 s,
    capped at 100 s). A script still running then returns `status=running job=<id>`
    immediately; poll `job_output(job=<id>)` for output since the previous poll, state
    and the final exit code. `timeout` still bounds the job itself, and the temporary
    script/tab cleanup runs when the background job ends."""
    if _JOB_CURRENT.get() is None:
        return await _dispatch_job(
            "run_script", _sanitize_session_tag(session_tag),
            run_script(script=script, local_path=local_path, host=host,
                       session=session, args=args, interpreter=interpreter,
                       timeout=timeout, sudo=sudo, keep=keep, goal=goal,
                       stage=stage, session_tag=session_tag),
            None)
    if (script is None) == (local_path is None):
        raise ValueError("pass exactly one of script= or local_path=")
    _one_line(args, "args")
    _one_line(interpreter, "interpreter")
    goal = _progress_text(goal, 300) or None
    stage = _progress_text(stage, 300) or None
    tag = _sanitize_session_tag(session_tag)
    if not tag:
        if session is not None:
            raise RuntimeError("run_script 的 session= 需要 session_tag；未传时临时 tab "
                               "不属于调用方。请传 session_tag，或改用 host=。")
        if keep:
            raise RuntimeError("keep=true 需要 session_tag；未传时临时 tab 会在脚本结束后关闭。")
    text = (Path(local_path).read_text(encoding="utf-8")
            if local_path is not None else script)
    if not text.strip():
        raise ValueError("the script is empty")
    shebang = text.startswith("#!")
    remote = f"/tmp/.kc-{uuid.uuid4().hex[:8]}.sh"
    q = shlex.quote(remote)
    if shebang and not interpreter:
        runner = q
    else:
        # Quote each word, not the whole string: `interpreter="python3 -u"` is a command
        # with a flag, and quoting it whole looks for a file called "python3 -u".
        words = shlex.split(interpreter) if interpreter else ["sh"]
        if not words:
            raise ValueError("interpreter is empty")
        runner = " ".join(shlex.quote(w) for w in words) + f" {q}"
    dash_note = ""
    gate_infos: list = []
    lead_notes: list[str] = []
    async with contextlib.AsyncExitStack() as stack:
        # 解析 / 创建 tab 不持 tag 锁：host= 的连接由 _connect_tab 按主机串行化，
        # 等待提示符 / probe / tmux attach 期间同 tag 的其它调用不必排队。
        p, s = await stack.enter_async_context(
            _target(host, session, timeout, keep, tag=tag, temp=not tag,
                    create_local=True, ready=True, tmux=True,
                    gate_sink=gate_infos))
        async with _tag_lock(tag):
            tm = _read_tmux(s["id"], tag)
            dash_note = ""
            if tm is not None and tag is not None:
                first = (text.strip().splitlines() or [""])[0]
                dash_note = await _dash_action_for_tab(
                    p, s, tag, goal=goal, stage=stage,
                    note=_dash_command_summary(
                        first + (f" {args}" if args else "")),
                    create=bool(goal or stage))
            elif goal or stage:
                dash_note = (f"[{s['name']}] 面板：临时 tab（无 session_tag），"
                             "已跳过 dashboard 更新")
            if tm is None:
                shell = await _ensure_shell(p, s)
                kind = shell.get("kind")
                if kind == "posix":
                    try:
                        await _put_bytes(p, s, text.encode(), remote, min(timeout, 120))
                        if shebang and not interpreter:
                            await _step(p, s, f"chmod 700 {q}", timeout, "chmod")
                        out = await _exec(p, s, f"{runner}{(' ' + args) if args else ''}",
                                          timeout, sudo=sudo, tag=tag)
                    finally:
                        # Covers a failed upload too: the script is the caller's text, and leaving
                        # it in /tmp on the host is exactly what this tool exists to avoid. A blocked
                        # tab must not turn the original "marker never came back" error into a
                        # second, less useful one.
                        with contextlib.suppress(Exception):
                            await _exec(p, s, f"rm -f {q}", min(timeout, 30))
                elif kind == "powershell" and (s.get("protocol") or "").lower() == "local" \
                        and (interpreter or shebang):
                    if sudo:
                        raise ValueError("sudo=true is only supported on a POSIX shell; this tab "
                                         "is powershell")
                    out = await _run_script_local(p, s, text, args, interpreter, timeout)
                elif kind == "powershell" and (s.get("protocol") or "").lower() == "local":
                    raise ValueError(
                        "run_script needs a POSIX shell, or an explicit interpreter= to run a "
                        "script on this local PowerShell tab (interpreter=\"powershell\", "
                        "\"bash\", \"python3\", ...). A script with a #! line names its own "
                        "interpreter and needs no interpreter=. Nothing is guessed here: a "
                        "script run under the wrong language would answer something else.")
                elif kind == "powershell":
                    raise ValueError("run_script cannot run on a REMOTE PowerShell tab: the "
                                     "script would have to be uploaded to that host first. Use "
                                     "put_file for the file and run_command to run it.")
                else:
                    raise ValueError(f"run_script runs POSIX scripts on a POSIX shell and "
                                     f"PowerShell scripts on a local PowerShell tab; this tab is "
                                     f"{_shell_name(shell)}")
        # tmux 模式：上传成临时文件再执行，绝不用 send-keys 拼多行脚本。派发到本次
        # 调用自己的 task pane 不在 tag 锁内——命令运行期间同 tag 的其它调用可以继续
        # 工作。plain 模式已在上面锁内执行。
        if tm is not None:
            out = await _tmux_run_script(p, s, tm, text, args, interpreter,
                                         timeout, sudo, tag=tag)
        # 脚本已经成功执行，提示才算送到；在这里播报，_target 尚未退出、临时 tab
        # 尚未关闭，去重记录不会写在一个随即被 _forget_tab 清掉的 tab 上。提示必须
        # 放在结果第一行：脚本输出可能很长，末尾的提示等于没送到。询问过就报询问
        # 结局，没询问才报 ⚠ 版本门控文本。
        for tid, info in gate_infos:
            ask = _tmux_ask_result(info)
            if ask is not None:
                lead_notes.append(f"{ask.get('prefix') or '⚠'} {ask['text']}")
                continue
            gate_note = _tmux_gate_broadcast(tid, info)
            if gate_note:
                lead_notes.append(f"⚠ {gate_note}")
    note = _temp_note(s, not tag)
    _job_record_out(out)
    return ("".join(f"{ln}\n" for ln in lead_notes)
            + _fmt_result(s["name"], out, MAX_LINES) + (f"\n{note}" if note else "")
            + (f"\n{dash_note}" if dash_note else ""))


@mcp.tool(annotations=READ)
async def list_keychain(session_tag: str | None = None) -> str:
    """List Termius keychain entries by name only: identities (with whether a password
    is stored), SSH keys, hardware keys, known hosts. No secret material is returned.
    `session_tag` is accepted for a uniform tool surface and does not change keychain
    scope."""
    async with Page() as p:
        k = await p.call("keychain")
    out = ["identities:"]
    out += [f"  {i['label']}\tuser={i['username'] or '-'}\tpassword={'yes' if i['has_password'] else 'no'}"
            f"\tkey={i['ssh_key'] or '-'}" for i in k["identities"]] or ["  (none)"]
    out.append("ssh_keys:")
    out += [f"  {x['label']}" for x in k["ssh_keys"]] or ["  (none)"]
    if k["hardware_keys"]:
        out.append("hardware_keys:")
        out += [f"  {x['label']}" for x in k["hardware_keys"]]
    out.append("known_hosts:")
    out += [f"  {x['hostnames']}\t{x['key_type'] or '-'}" for x in k["known_hosts"]] or ["  (none)"]
    return "\n".join(out)


@mcp.tool(annotations=READ)
async def list_terminal_sessions(session_tag: str | None = None) -> str:
    """List terminal sessions open in Termius (SSH and local tabs): id prefix, name,
    protocol, address, connection state. Any of id prefix / name / address can be
    passed as `session` to the other tools.

    With `session_tag`, only this tag's agent tabs and the tabs a human opened are
    listed (user tabs are marked as such); other tags' tabs and temporary tabs are
    hidden. Without a tag only user tabs can be identified, and nothing else is listed.
    The first line is `[server <version>]`, identifying which server.py this process
    loaded."""
    tag = _sanitize_session_tag(session_tag)
    stamp = _server_stamp() + "\n"
    async with Page() as p:
        ss = await p.call("sessions")
        warn = _window_warning(p)
        partial = p.windows > 1
    if tag:
        _sweep_markers(ss, partial=partial, tag=tag)
    visible = [s for s in ss
               if (_is_user_tab(s) if not tag else
                   (_is_user_tab(s) or _owns_tab(s, tag)))]
    if not visible:
        if not tag:
            return stamp + ("(no user-opened sessions visible; 未传 session_tag，无法识别 "
                            "agent tab。 请传 session_tag 查看本 tag 的 tab。)"
                            + (f"\n{warn}" if warn else ""))
        return stamp + f"(no sessions visible for session_tag {tag!r})" + (
            f"\n{warn}" if warn else "")
    rows = []
    for s in visible:
        cols = [s["id"][:8], s["name"], s["protocol"] or "-", s["address"] or "-",
                "connected" if s["connected"] else "DISCONNECTED"]
        if s["active"]:
            cols.append("active")
        if not s["rendered"]:
            cols.append("(terminal unreachable)")
        elif not s.get("mounted", True):
            cols.append("background")
        with _claims_mutex():
            c = _read_claim(s["id"])
        if _is_user_tab(s):
            cols.append("user tab")
        else:
            cols.append(f"opened by agent: THIS session (session_tag={tag})")
        if c:
            cols.append("claimed by THIS session" if _mine(c, tag)
                        else f"claimed by {_describe(c)}")
        shared = _read_shared(s["id"])
        if shared:
            title = shared.get("title") or _shared_scope_title(shared)
            cols.append(f"[shared {title} members={len(_shared_members(shared))}]")
        rows.append("\t".join(cols))
    if not tag:
        rows.append("未传 session_tag，无法识别 agent tab；这里只列出用户手动打开的 tab。")
    if warn:
        rows.append(warn)
    return stamp + "\n".join(rows)


@mcp.tool(annotations=CLAIM)
async def claim_terminal(session: str, session_tag: str | None = None) -> str:
    """Claim a Termius tab for this session_tag. run_command / send_key / send_text
    refuse any tab this tag has not claimed, so another agent cannot slip commands in
    between yours. Refused while another live tag holds it. A claim ends with
    release_terminal, when this tag releases it, or after 15 min with no input call.
    `session_tag` is required: without it there is no identity to hold the claim under.
    Prefer a tab of your own over one a human or another tag is using."""
    tag = _require_tag(_sanitize_session_tag(session_tag), "claim_terminal")
    async with _tag_lock(tag):
        async with Page() as p:
            s = await _resolve(p, session, strict=True, tag=tag)
        with _claims_mutex():
            c = _read_claim(s["id"])
            if c and not _mine(c, tag):
                raise RuntimeError(f"session {s['name']} is already claimed by "
                                   f"{_describe(c)}")
            _write_claim(s["id"], c["since"] if c else None, tag)
    return (f"[{s['name']}] claimed by session_tag {tag!r} "
            f"({OWNER['session']}, pid {OWNER['pid']})")


@mcp.tool(annotations=CLAIM)
async def release_terminal(session: str, session_tag: str | None = None) -> str:
    """Release a tab this session_tag claimed. Release when your work on the tab is
    done. `session_tag` is required."""
    tag = _require_tag(_sanitize_session_tag(session_tag), "release_terminal")
    async with _tag_lock(tag):
        async with Page() as p:
            s = await _resolve(p, session, strict=True, tag=tag)
        with _claims_mutex():
            c = _read_claim(s["id"])
            if c and not _mine(c, tag):
                raise RuntimeError(f"session {s['name']} is claimed by {_describe(c)}, not "
                                   f"by session_tag {tag!r}; only its owner can release it")
            _claim_path(s["id"]).unlink(missing_ok=True)
    return f"[{s['name']}] released" if c else f"[{s['name']}] was not claimed"


@mcp.tool(annotations=EXEC)
async def rename_tab(session: str, name: str,
                     session_tag: str | None = None) -> str:
    """Rename one terminal tab that this session_tag opened. The user's tab, another
    tag's tab, and an own tab another live tag has claimed are refused. The new title is
    also remembered in the ownership record, so later auto-numbering does not reuse it.
    `session_tag` is required."""
    tag = _require_tag(_sanitize_session_tag(session_tag), "rename_tab")
    _one_line(name, "name")
    title = name.strip()
    if not title:
        raise ValueError("name is empty")
    async with _tag_lock(tag):
        async with Page() as p:
            s = await _resolve(p, session, strict=True, tag=tag)
            if not _owns_tab(s, tag):
                raise RuntimeError(f"tab {s['name']} ({s['id'][:8]}) was not opened by this session "
                                   f"(session_tag {tag!r}); refusing to rename it")
            claim = _read_claim(s["id"])
            if claim and not _mine(claim, tag):
                raise RuntimeError(f"tab {s['name']} is claimed by {_describe(claim)}; "
                                   "refusing to rename it")
            await _rename_tab(p, s, title)
    return f"[{s['name']}] renamed to {title}"


@mcp.tool(annotations=EXEC)
async def close_tab(session: str, session_tag: str | None = None) -> str:
    """Close one terminal tab that this session_tag opened. Tabs opened by the user or by
    another tag are refused with an explicit error; so is a tab another live tag has
    claimed. Closing also forgets this tag's ownership/claim/shell state for the tab.
    Closing the primary tab promotes the earliest remaining tab as the new primary (the
    next open_local_tab reports it as such). `session_tag` is required."""
    tag = _require_tag(_sanitize_session_tag(session_tag), "close_tab")
    async with _tag_lock(tag):
        async with Page() as p:
            s = await _resolve(p, session, strict=True, tag=tag)
            if not _owns_tab(s, tag):
                raise RuntimeError(f"tab {s['name']} ({s['id'][:8]}) was not opened by this session "
                                   f"(session_tag {tag!r}); refusing to close it")
            shared = _read_shared(s["id"])
            if shared:
                # 成员表是「谁可以复用这个 tab」的凭据，不是「谁此刻在用」的信号：身份
                # 加入一次就永远留着，所以拿它当关闭闸门会让 tab 永久关不掉。真正表示
                # 「有人正在打字」的是 claim，而 claim 自己会按 pid 与空闲超时失效。
                claim = _read_claim(s["id"])
                if claim and not _mine(claim, tag):
                    raise RuntimeError(
                        f"tab {s['name']} ({s['id'][:8]}) 是共享 tmux tab，"
                        f"此刻由 {_describe(claim)} 占用；拒绝关闭。"
                        "等这次执行结束后再关。")
            await _close_tab_now(p, s, tag)
            # 顺手退掉共享成员身份：tab 已经没了，留着记录只会让 sweep 多做一次清理。
            _shared_leave(s["id"], tag)
            # Re-derive even when this was not the primary: the primary may have been
            # closed by hand and a legacy state may never have carried the flag at all.
            _sync_primary(await p.call("sessions"), tag)
    return f"[{s['name']}] closed tab {s['id'][:8]}"


@mcp.tool(annotations=EXEC)
async def close_all(session_tag: str | None = None) -> str:
    """Close every terminal tab this session_tag opened, and return how many were closed.
    Tabs the user opened, tabs another tag opened, and own tabs another live tag has
    claimed are never touched; the latter are reported as not closed. `session_tag` is
    required: without it there is no way to know which tabs are yours.
    `close_all` also closes the primary tab; use close_extra_tabs to keep it."""
    tag = _sanitize_session_tag(session_tag)
    if not tag:
        raise RuntimeError(
            "未传 session_tag 时无法确定哪些 tab 属于你，close_all 需要 session_tag；"
            "请传 session_tag 后重试。")
    async with _tag_lock(tag):
        async with Page() as p:
            if p.windows > 1:
                raise RuntimeError(_window_warning(p) + " Nothing was closed.")
            sessions = await p.call("sessions")
            if _adopt_titled_tabs(sessions, tag):
                sessions = await p.call("sessions")
            owned = [s for s in sessions if _owns_tab(s, tag)]
            if not owned:
                return (f"closed 0 tab(s): session_tag {tag!r} has no open tabs")
            closed, errors = await _close_tabs(owned, p, tag)
    out = f"closed {closed} tab(s)"
    if errors:
        out += f"; {len(errors)} not closed: " + " / ".join(errors)
    return out


@mcp.tool(annotations=EXEC)
async def close_extra_tabs(session_tag: str | None = None) -> str:
    """Close this session_tag's NON-primary tabs and keep its primary tab: the cleanup
    call for the end of a task. Only a tab that is connected, sitting at a shell prompt
    and not blocked is closed; a busy, blocked or disconnected tab, and one another live
    tag has claimed, is left open and reported with the reason. Tabs a human opened and
    tabs of another session_tag are never touched.

    Use `close_extra_tabs` to leave one work tab behind; `close_all` closes the primary
    too. If the tag's primary tab was closed by hand, the earliest remaining tab becomes
    primary and is the one kept. `session_tag` is required."""
    tag = _require_tag(_sanitize_session_tag(session_tag), "close_extra_tabs")
    async with _tag_lock(tag):
        async with Page() as p:
            if p.windows > 1:
                raise RuntimeError(_window_warning(p) + " Nothing was closed.")
            sessions = await p.call("sessions")
            adopted = _adopt_titled_tabs(sessions, tag)
            _sweep_markers(sessions, tag=tag)
            if adopted:
                sessions = await p.call("sessions")
            primary = _sync_primary(sessions, tag)
            if primary is None:
                return f"closed 0 tab(s): session_tag {tag!r} has no open tabs"
            closed, kept = await _converge_extra_tabs(p, sessions, tag, {primary["id"]})
    out = (f"closed {len(closed)} extra tab(s); primary tab "
           f"{primary['name']} ({primary['id'][:8]}) kept")
    if adopted:
        out += f"; re-adopted {len(adopted)} tab(s) after Termius changed their id"
    if kept:
        out += "; not closed: " + "; ".join(kept)
    return out


# Where this session's last read of each tab ended: the row, and the text that was on
# it. The row alone is not enough -- reading again FROM that row re-returns the line the
# cursor was sitting on, so the text is kept to tell "the same line again" (drop it)
# from "that line has grown since" (return it whole). Swept with the tab's markers.
_LAST_ROW: dict[str, tuple[int, str]] = {}
# Out-of-band reads are per (tab, pane): the human may be looking at a task pane, and
# its history is what read_terminal should return. `new_only` diffs against this.
_LAST_OOB: dict[tuple[str, str], list[str]] = {}


async def _read_terminal_tmux(p: Page, s: dict, tm: dict, lines: int,
                              scrollback: bool, new_only: bool) -> str:
    """Read the pane the client is showing through capture-pane, never the xterm.

    One control command prints a KCHEAD marker (window|pane), then captures that pane.
    This is the same pane a human sees, without the status bar, borders or a neighbour
    pane's output, and the control pane being flooded cannot affect it."""
    q = shlex.quote(tm["session"])
    span = "-S -" if (scrollback or new_only) else ""
    script = ("h=$(tmux display-message -p -t " + q
              + " '#{pane_id}|#{window_name}'); "
              "printf 'KCHEAD|%s\\n' \"$h\"; "
              "p=${h%%|*}; tmux capture-pane -p -t \"$p\" " + span)
    out = await _tmux_control(p, s, tm, script, readonly=True)
    body = list(out["body"])
    idx = next((i for i, ln in enumerate(body) if ln.startswith("KCHEAD|")), None)
    if idx is None:
        raise RuntimeError("tmux 没有给出活动 pane（带外 capture-pane 失败）")
    pane, _, win = body[idx][len("KCHEAD|"):].partition("|")
    content = _tmux_strip(_clean(body[idx + 1:]))
    if not pane:
        raise RuntimeError("tmux 活动 pane 为空")
    limit = MAX_LINES if scrollback else max(1, min(lines, MAX_LINES))
    key = (s["id"], pane)
    if new_only:
        prev = _LAST_OOB.get(key, [])
        common = 0
        while (common < len(prev) and common < len(content)
               and prev[common] == content[common]):
            common += 1
        _LAST_OOB[key] = content
        content = content[common:]
        if not content:
            return f"[{s['name']}] (nothing new since the last read)"
    elif not scrollback:
        content = content[-limit:]
    head = f"[{s['name']}]"
    if win:
        head += f" (tmux window: {win}" + (f", pane: {pane})" if pane else ")")
    note = _tmux_degraded_note(tm) if out.get("degraded") else ""
    return head + "\n" + _cap(content, limit) + (f"\n{note}" if note else "")


async def _read_terminal_screen(p: Page, s: dict, lines: int, scrollback: bool,
                                new_only: bool, warn: str,
                                tm: dict | None = None) -> str:
    """The original screen read, kept as the fallback when no out-of-band channel can
    be established. Unchanged for plain tabs."""
    seen = _LAST_ROW.get(s["id"]) if new_only else None
    if scrollback:
        data = await p.call("scrollback", s["id"])
    elif seen:
        data = await p.call("read", s["id"], seen[0])
    else:
        data = await p.call("read", s["id"])
    text = _clean(data["lines"])
    active = _tmux_active_window(data) if tm else None
    active_pane = _tmux_active_pane(data) if tm else None
    if tm:
        text = _tmux_strip(text)
    limit = MAX_LINES if scrollback else max(1, min(lines, MAX_LINES))
    if not scrollback:
        cursor_line = text[-1] if text else ""
        if seen and text and text[0] == seen[1]:
            text = text[1:]                 # the cursor line, unchanged since last time
        elif not new_only:
            text = text[-limit:]
        _LAST_ROW[s["id"]] = (data.get("cursor_row", 0), cursor_line)
    if new_only and not text:
        return f"[{s['name']}] (nothing new since the last read)"
    head = f"[{s['name']}]"
    if active:
        head += f" (tmux window: {active}" + (f", pane: {active_pane})" if active_pane
                 else ")")
    return head + "\n" + _cap(text, limit) + (f"\n{warn}" if warn else "")


@mcp.tool(annotations=READ)
async def read_terminal(session: str | None = None, lines: int = 40,
                        scrollback: bool = False, new_only: bool = False,
                        session_tag: str | None = None) -> str:
    """Read terminal text (ANSI stripped, blank runs collapsed). Default: last `lines`
    lines of the screen. `scrollback=true` reads the whole history (capped).
    `new_only=true` returns only what appeared since this tag's previous read of
    this tab -- use it when polling a long-running command, so each poll costs the new
    output instead of the whole screen again. `session_tag` is required so another
    tag's tabs cannot be read.

    In tmux mode the text comes from the pane the client is showing, through
    capture-pane over the out-of-band channel. The terminal screen is read only when
    that channel cannot be established; the result then says it was degraded."""
    tag = _require_tag(_sanitize_session_tag(session_tag), "read_terminal")
    async with Page() as p:
        s = await _resolve(p, session, tag=tag)
        warn = _window_warning(p)
        tm = _read_tmux(s["id"], tag)
        if tm is not None:
            try:
                # A read must never re-attach (that types). capture-pane works even
                # when the display side is detached; the screen is only a fallback.
                return await _read_terminal_tmux(p, s, tm, lines, scrollback,
                                                 new_only)
            except (TmuxOobUnavailable, TmuxOobUnknown, RuntimeError) as e:
                # Read-only: the raw screen is a safe answer even when the control
                # pane is unusable. The note makes the degradation explicit.
                note = _tmux_degraded_note(tm) or (
                    f"(tmux 带外读屏失败，已降级为终端画面：{e})")
                out = await _read_terminal_screen(p, s, lines, scrollback,
                                                  new_only, warn, tm=tm)
                return out + f"\n{note}"
        return await _read_terminal_screen(p, s, lines, scrollback, new_only, warn)


async def _control_pane_shell(p: Page, s: dict, tm: dict,
                              pane: str | None = None) -> tuple[bool, str, dict]:
    """Is the target pane's foreground process a shell (not a running program)?

    This is the out-of-band substitute for the pixel prompt check: it cannot tell a
    half-typed line from an empty one, but it can tell a shell from vim/yes/sudo, which
    is what must be refused before any text is typed. `pane` defaults to the control
    pane; without one (normal path) callers pass the agent pane they resolved."""
    ctrl = pane or tm.get("control_pane")
    if not ctrl:
        return False, "tmux 记录里没有控制 pane，也没有指定目标 pane", {}
    q = shlex.quote(ctrl)
    out = await _tmux_control(
        p, s, tm,
        f"tmux display-message -p -t {q} '#{{pane_current_command}}|#{{pane_in_mode}}'",
        readonly=True)
    line = (out["body"][-1] if out["body"] else "").strip()
    cmd, _, mode = line.partition("|")
    return (cmd in TMUX_SHELLS and mode.strip() == "0"), line, out


async def _tmux_interactive_target(p: Page, s: dict, tm: dict) -> str:
    """send_text / send_key 该落进哪个 pane。

    有控制 pane（降级路径）就是它，保持原来的行为。正常路径没有控制 pane，就取
    client 正在看的 pane——但只接受带 @agent_state 的 agent pane；焦点在用户自己的
    pane 上时明确拒绝，绝不把文本误投进人的窗口。"""
    ctrl = tm.get("control_pane")
    if ctrl:
        return ctrl
    session = shlex.quote(tm["session"])
    out = await _tmux_control(
        p, s, tm,
        f"tmux display-message -p -t {session} '#{{pane_id}}'", readonly=True)
    active = (out["body"][-1] if out["body"] else "").strip()
    if not active:
        raise RuntimeError("tmux 没有给出活动 pane；文本没有键入。")
    _windows, panes = await _tmux_live(p, s, tm)
    owner = tm.get("owner") or _tmux_owner(tm.get("tag"), bool(tm.get("temp")))
    hit = next((x for x in panes if x["id"] == active), None)
    if hit is None:
        raise RuntimeError(f"tmux 活动 pane {active} 不在 pane 表里；文本没有键入。")
    if hit["state"] == TMUX_DASHBOARD_STATE:
        raise RuntimeError("当前焦点在 dashboard 面板上；文本没有键入。"
                           "请把焦点切到本会话的任务 pane。")
    if hit["state"] == "" or hit.get("owner") != owner:
        raise RuntimeError("当前焦点在用户自己的 pane（或另一个客户端的 pane）上，"
                           "不属于本 session_tag；为避免误投，文本没有键入。"
                           "请把焦点切到本会话的任务 pane。")
    return active


async def _send_text_tmux_oob(p: Page, s: dict, tm: dict, text: str) -> str:
    pane = await _tmux_interactive_target(p, s, tm)
    ok, evidence, first = await _control_pane_shell(p, s, tm, pane)
    if not ok:
        raise RuntimeError(f"pane {pane} 当前不在 shell 提示符上（"
                           + (evidence or "有程序在里面运行")
                           + "）；文本没有键入。")
    q = shlex.quote(pane)
    await _tmux_control(p, s, tm,
                        f"tmux send-keys -t {q} -l -- {shlex.quote(text)}")
    await asyncio.sleep(0.1)
    cap = await _tmux_control(p, s, tm,
                              f"tmux capture-pane -p -t {q}", readonly=True)
    lines = _tmux_strip(_clean(cap["body"]))[-3:]
    note = (_tmux_degraded_note(tm)
            if first.get("degraded") or cap.get("degraded") else "")
    return (f"[{s['name']}]\n" + "\n".join(lines)
            + (f"\n{note}" if note else ""))


@mcp.tool(annotations=TYPE)
async def send_text(text: str, session: str | None = None,
                    session_tag: str | None = None) -> str:
    """Type literal text at the cursor WITHOUT pressing Enter (nothing runs).
    Use send_key('enter') to submit, or run_command to execute and collect output.
    `session_tag` is required and the tab must be claimed by that tag.

    In tmux mode the text is sent with tmux send-keys over the out-of-band channel (no
    screen read), and only when the target pane's foreground process is a shell. The
    target is the control pane when the degraded screen path created one, otherwise the
    agent pane the client is showing; a pane a human opened is refused. To write into a
    specific task pane, use run_command with pane targeting. If the channel is
    unavailable, the old switch-and-confirm screen path is used and the result says it
    was degraded."""
    tag = _require_tag(_sanitize_session_tag(session_tag), "send_text")
    if "\r" in text or "\n" in text:
        raise ValueError("send_text must not contain newlines; use run_command to execute.")
    async with _tag_lock(tag):
        async with Page() as p:
            s = await _resolve(p, session, strict=True, tag=tag)
            tm = _read_tmux(s["id"], tag)
            if tm:
                tm = await _tmux_ensure_attached(p, s, tm)
                kind, _why = await _tmux_oob_ready(p, s, tm)
                if kind:
                    _require_claim(s, tag)
                    return await _send_text_tmux_oob(p, s, tm, text)
                async with _tab_lock(s):
                    _require_claim(s, tag)
                    await _tmux_enter_control(p, s, tm)
                    data = await p.call("read", s["id"])
                    _tmux_read_geometry(data, tm)
                    view = _tmux_control_view(data, tm)
                    if not _tmux_on_control(data, tm):
                        raise RuntimeError("无法确认已切回控制 pane；文本没有键入。")
                    if not _tmux_rect_fits_screen(data, tm):
                        raise RuntimeError("控制 pane 几何与画面不一致；文本没有键入。")
                    if not _at_prompt(view):
                        raise RuntimeError("控制 pane 当前不在 shell 提示符上；文本没有键入。")
                    await p.call("input", s["id"], text)
                    await asyncio.sleep(0.3)
                    data = await p.call("read", s["id"])
                    _tmux_read_geometry(data, tm)
                    view = _tmux_control_view(data, tm)
                note = _tmux_degraded_note(tm)
                return (f"[{s['name']}]\n"
                        + "\n".join(_tmux_strip(_clean(view["lines"]))[-3:])
                        + (f"\n{note}" if note else ""))
            async with _tab_lock(s):
                _require_claim(s, tag)
                _raise_if_dirty(s)
                await p.call("input", s["id"], text)
                await asyncio.sleep(0.3)
                data = await p.call("read", s["id"])
    return f"[{s['name']}]\n" + "\n".join(_clean(data["lines"])[-3:])


async def _send_key_tmux_oob(p: Page, s: dict, tm: dict, key: str,
                             pane: str | None) -> str:
    """tmux send-keys over the out-of-band channel. The client is not switched and no
    screen is read: the target is found from tmux's pane table, and text keys are only
    sent when the target pane's foreground process is a shell. Without a control pane
    (the normal path) the target is the agent pane the client is showing."""
    target = None
    if pane:
        _windows, panes = await _tmux_live(p, s, tm)
        hit = next((x for x in panes if x["id"] == pane), None)
        if hit is None:
            raise RuntimeError(f"tmux pane {pane} 不存在；按键没有发送。")
        if hit.get("state") == TMUX_DASHBOARD_STATE:
            raise RuntimeError(f"tmux pane {pane} 是 dashboard 面板；按键没有发送。")
        owner = tm.get("owner") or _tmux_owner(tm.get("tag"), bool(tm.get("temp")))
        if hit.get("owner") not in ("", owner):
            raise RuntimeError(f"tmux pane {pane} 属于另一个客户端；按键没有发送。")
        target = pane
    elif key in ("ctrl-c", "q", "esc"):
        busy = await _tmux_busy_panes(p, s, tm)
        if len(busy) > 1:
            ids = ", ".join(x["id"] for x in busy)
            raise RuntimeError(
                f"{len(busy)} 个任务 pane 正在运行（{ids}）；请用 "
                "send_key(..., pane='%N') 指定要中断的那个。按键没有发送。")
        target = busy[0]["id"] if busy else None
    if target:
        await _tmux_send_key(p, s, tm, target, key)
        await asyncio.sleep(PAGER_WAIT)
        out = await _tmux_control(
            p, s, tm,
            f"tmux display-message -p -t {shlex.quote(target)} "
            "'#{pane_current_command}|#{pane_in_mode}'", readonly=True)
        state = (out["body"][-1] if out["body"] else "").strip()
        cmd, _, mode = state.partition("|")
        note = f"\n(sent {key} to tmux pane {target})"
        if cmd in TMUX_SHELLS and mode.strip() == "0":
            await _tmux_mark_idle(p, s, tm, target)
            note += " (pane is idle again)"
        else:
            note += " (pane is still running)"
        lines = await _tmux_capture(p, s, tm, target)
        deg = _tmux_degraded_note(tm)
        return (f"[{s['name']}]\n"
                + "\n".join(_tmux_strip(_clean(lines))[-5:]) + note
                + (f"\n{deg}" if deg else ""))
    ctrl = tm.get("control_pane")
    if not ctrl:
        # 没有控制 pane（正常路径）：按键落到 client 正在看的 agent pane；焦点在
        # 用户自己的 pane 上时 _tmux_interactive_target 会拒绝。
        ctrl = await _tmux_interactive_target(p, s, tm)
    if key not in ("ctrl-c", "q", "esc"):
        ok, evidence, _first = await _control_pane_shell(p, s, tm, ctrl)
        if not ok:
            raise RuntimeError(f"pane {ctrl} 当前不在 shell 提示符上（"
                               + (evidence or "有程序在里面运行")
                               + "）；按键没有发送。")
    await _tmux_send_key(p, s, tm, ctrl, key)
    await asyncio.sleep(PAGER_WAIT)
    lines = await _tmux_capture(p, s, tm, ctrl)
    deg = _tmux_degraded_note(tm)
    return (f"[{s['name']}]\n"
            + "\n".join(_tmux_strip(_clean(lines))[-5:])
            + (f"\n{deg}" if deg else ""))


@mcp.tool(annotations=TYPE)
async def send_key(key: str, session: str | None = None,
                   session_tag: str | None = None,
                   pane: str | None = None) -> str:
    """Send one control key: enter, tab, esc, backspace, ctrl-c, ctrl-d, ctrl-u, ctrl-l,
    ctrl-z, ctrl-r, up, down, left, right, q, y, n. Note 'enter' submits whatever is typed.
    `session_tag` is required and the tab must be claimed by that tag.

    In tmux mode keys go through tmux send-keys over the out-of-band channel: no screen
    read and no client switch. ctrl-c / q / esc go to the TASK pane that is running (or
    to `pane='%N'` when given), not to whichever pane the human is looking at; other
    keys go to the control pane when the degraded path created one, otherwise to the
    agent pane the client is showing, and only when its foreground process is a shell.
    A pane a human opened is refused. If the channel is unavailable, the client is
    switched back and confirmed on screen first, and the result says it was degraded.
    A tmux tab is never closed because a prompt could not be matched.

    In plain mode a blocked tab accepts ctrl-c, q and esc: q/esc leave a pager or a dialog
    and ctrl-c interrupts a program. If the key does not bring back a clean prompt, q and
    ctrl-c are tried automatically, and a tab this session_tag opened is closed if neither
    works. The result always says what actually happened."""
    tag = _require_tag(_sanitize_session_tag(session_tag), "send_key")
    key = key.lower()
    seq = KEYS.get(key)
    if seq is None:
        raise ValueError(f"unknown key {key!r}; one of: {', '.join(KEYS)}")
    async with _tag_lock(tag):
        async with Page() as p:
            s = await _resolve(p, session, strict=True, tag=tag)
            tm = _read_tmux(s["id"], tag)
            if tm:
                tm = await _tmux_ensure_attached(p, s, tm)
                _require_claim(s, tag)
                kind, _why = await _tmux_oob_ready(p, s, tm)
                if kind:
                    return await _send_key_tmux_oob(p, s, tm, key, pane)
                # 屏幕通道兜底：先无条件回控制 pane 并确认，之后才决定按键投给谁。
                await _tmux_enter_control(p, s, tm)
                if pane:
                    windows, panes = await _tmux_live(p, s, tm)
                    hit = next((x for x in panes if x["id"] == pane), None)
                    if hit is None:
                        raise RuntimeError(f"tmux pane {pane} 不存在；按键没有发送。")
                    target = pane
                elif key in ("ctrl-c", "q", "esc"):
                    busy = await _tmux_busy_panes(p, s, tm)
                    if len(busy) > 1:
                        ids = ", ".join(x["id"] for x in busy)
                        raise RuntimeError(
                            f"{len(busy)} 个任务 pane 正在运行（{ids}）；请用 "
                            "send_key(..., pane='%N') 指定要中断的那个。按键没有发送。")
                    target = busy[0]["id"] if busy else None
                else:
                    target = None
                if target:
                    await _tmux_send_key(p, s, tm, target, key)
                    await asyncio.sleep(PAGER_WAIT)
                    out = await _tmux_control(
                        p, s, tm,
                        f"tmux display-message -p -t {shlex.quote(target)} "
                        "'#{pane_current_command}|#{pane_in_mode}'", readonly=True)
                    state = (out["body"][-1] if out["body"] else "").strip()
                    cmd, _, mode = state.partition("|")
                    note = f"\n(sent {key} to tmux pane {target})"
                    if cmd in TMUX_SHELLS and mode.strip() == "0":
                        await _tmux_mark_idle(p, s, tm, target)
                        note += " (pane is idle again)"
                    else:
                        note += " (pane is still running)"
                    lines = await _tmux_capture(p, s, tm, target)
                    deg = _tmux_degraded_note(tm)
                    return (f"[{s['name']}]\n"
                            + "\n".join(_tmux_strip(_clean(lines))[-5:]) + note
                            + (f"\n{deg}" if deg else ""))
                async with _tab_lock(s):
                    await _tmux_enter_control(p, s, tm)
                    data = await p.call("read", s["id"])
                    _tmux_read_geometry(data, tm)
                    view = _tmux_control_view(data, tm)
                    if not _tmux_on_control(data, tm):
                        raise RuntimeError("无法确认已在控制 pane；按键没有发送。")
                    if not _tmux_rect_fits_screen(data, tm):
                        raise RuntimeError("控制 pane 几何与画面不一致；按键没有发送。")
                    if key not in ("ctrl-c", "q", "esc") and not _at_prompt(view):
                        raise RuntimeError("控制 pane 当前不在 shell 提示符上；按键没有发送。")
                    await p.call("input", s["id"], seq)
                    await asyncio.sleep(PAGER_WAIT)
                    data = await p.call("read", s["id"])
                    _tmux_read_geometry(data, tm)
                    view = _tmux_control_view(data, tm)
                return (f"[{s['name']}]\n"
                        + "\n".join(_tmux_strip(_clean(view["lines"]))[-5:])
                        + (f"\n{_tmux_degraded_note(tm)}"
                           if _tmux_degraded_note(tm) else ""))
            async with _tab_lock(s):
                _require_claim(s, tag)
                info = _dirty_info(s["id"])
                if info and key not in ("ctrl-c", "q", "esc"):
                    raise RuntimeError(_dirty_message(
                        s, info.get("reason") or "the last command did not finish",
                        bool(info.get("pager"))))
                await p.call("input", s["id"], seq)
                await asyncio.sleep(PAGER_WAIT)
                data = await p.call("read", s["id"])
                note = ""
                if info:
                    await asyncio.sleep(SETTLE)
                    again = await p.call("read", s["id"])
                    if _at_prompt(again) and again["lines"] == data["lines"] \
                            and again["cursor_row"] == data["cursor_row"]:
                        _clear_dirty(s["id"])
                        data = again
                        note = "\n(tab unblocked: back at a clean prompt)"
                    else:
                        rec = await _escape_stuck(p, s, tag, tried={key})
                        if rec["ok"]:
                            note = (f"\n(tab unblocked after send_key({key!r}) did not "
                                    f"help: the automatic {rec['key']} brought back a "
                                    "clean prompt)")
                        else:
                            tail = "\n".join(rec["last"]) or "(no screen content)"
                            if rec["closed"]:
                                note = (f"\n(the tab did not recover after send_key({key!r}) "
                                        "and neither q nor ctrl-c worked, so tab "
                                        f"{s['id'][:8]} was CLOSED. Its content is not "
                                        "recoverable; the next open_local_tab will reuse "
                                        "this session_tag's primary tab or open a new "
                                        "one. The last screen content:\n" + tail + ")")
                            else:
                                note = ("\n(tab still blocked: not back at a clean prompt; "
                                        "it was NOT closed because it was opened by the "
                                        "user, not by this session_tag. Press q in "
                                        "Termius yourself. The last screen content:\n"
                                        + tail + ")")
    return f"[{s['name']}]\n" + "\n".join(_clean(data["lines"])[-5:]) + note


# ---------- exit codes and sudo --------------------------------------------
# A terminal hands back text, not a process result, so the exit code has to be asked
# for: every command gets `; printf '\nkcrc=%s\n' $?` appended and that line is taken
# back out of the output. Without it the caller can only guess success from wording.
RC_MARK = "kcrc"
def _rc_mark() -> str:
    """A fresh marker per call. A fixed one can be printed by the command's own output,
    and then a timed-out command reports the exit code of nothing at all."""
    return f"{RC_MARK}-{uuid.uuid4().hex[:8]}"


def _rc_suffix(mark: str) -> str:
    return f"; printf '\\n{mark}=%s\\n' $?"


def _ps_rc_suffix(mark: str) -> str:
    # $LASTEXITCODE is the exact code of a native command and is $null after a cmdlet.
    # A terminating error (throw / -ErrorAction Stop) would otherwise skip the marker;
    # catch it, print it, and let finally print the marker last. $? is the success flag of
    # the last command when no native code exists.
    return (f'Write-Output ([string][char]10 + "{mark}=" + '
            '$(if (-not $__kcrcOK) { 1 } elseif ($null -ne $LASTEXITCODE) '
            '{ $LASTEXITCODE } else { [int](-not $?) })); '
            'Remove-Variable __kcrcOK -ErrorAction SilentlyContinue }')


PS_PREFIX = "$global:LASTEXITCODE = $null; $__kcrcOK = $true; try { "
PS_MIDDLE = (" } catch { $__kcrcOK = $false; "
             "Write-Output (($_ | Out-String).TrimEnd()) } finally { ")


def _cmd_rc_suffix(mark: str) -> str:
    # %ERRORLEVEL% would be expanded when the whole line is parsed, i.e. BEFORE the
    # command runs. `call` forces a second expansion, after it has run.
    return f" & echo.& call echo {mark}=%^ERRORLEVEL%"


def _fish_rc_suffix(mark: str) -> str:
    return f"; printf '\\n{mark}=%s\\n' $status"


def _rc_re(mark: str) -> re.Pattern:
    return re.compile(rf"^{re.escape(mark)}=(-?\d+)$")


# A trailing backslash is not here: shlex already rejects a dangling escape, and it can
# tell `echo foo\\` (complete, prints a backslash) from `echo foo\` (a continuation).
# Tails that leave the shell waiting for more input, or that would make the exit-code
# suffix part of a pipeline instead of the command which reports it. Everything else is
# left to the shell on purpose: a command that cannot finish on its own (an unclosed
# `if`, a heredoc) never prints the marker, so it times out, and a tab that did not
# finish is blocked until ctrl-c (see _mark_dirty). Trying to recognise every piece of
# shell grammar here only produced false refusals of valid commands.
OPEN_TAIL = ("|", "||", "&&", "|&", "<&", ">>&", ">&", "&>", "&>>")


def _has_comment(command: str) -> bool:
    """True when an unquoted, unescaped `#` starts a shell comment. Such a comment would
    swallow the exit-code marker, and then a command that ran cannot be told from one
    that never finished. Quotes and escapes are tracked only so a `#` inside them is
    text: `echo "a # b"`, `echo a#b` and `echo foo\\;#bar` are not comments."""
    quote, escaped, in_word = None, False, False
    for ch in command:
        if escaped:
            escaped, in_word = False, True
        elif ch == "\\" and quote != "'":
            escaped, in_word = True, True
        elif quote:
            if ch == quote:
                quote = None
            in_word = True
        elif ch in "'\"":
            quote, in_word = ch, True
        elif ch == "#" and not in_word:
            return True
        elif ch.isspace() or ch in ";|&()<>":
            in_word = False
        else:
            in_word = True
    return False


def _with_rc_posix(command: str, mark: str) -> str:
    """What to type so a POSIX shell reports the exit code. Only the checks that are exact
    are made here; the rest is handled by requiring the marker before a call counts as
    done, and by blocking the tab when it does not come back."""
    base = command.rstrip()
    try:
        shlex.split(command)
    except ValueError as e:                     # unbalanced quote, dangling backslash
        raise ValueError(f"this command is not complete ({e}), so the shell would wait for "
                         "the rest of it. Quote it fully, or use run_script.") from None
    if base.endswith(OPEN_TAIL):
        raise ValueError(f"this command ends in {base[-3:].strip()!r}, so the shell would "
                         "wait for the rest of it, or the exit-code marker would become "
                         "part of a pipeline. Send one complete command, or put the whole "
                         "thing in run_script.")
    if _has_comment(command):
        raise ValueError("a comment would swallow the exit-code marker, and then there is "
                         "no way to tell this command apart from one that never finished. "
                         "Drop the comment.")
    if base.endswith("&"):                      # background: no `;` after `&`
        return base + f" printf '\\n{mark}=%s\\n' $?"
    base = base[:-1].rstrip() if base.endswith(";") else base
    if not base:
        raise ValueError("empty command")
    return base + _rc_suffix(mark)


# PowerShell's line continuation and the tails that leave it waiting for an expression.
PS_OPEN_TAIL = ("|", "||", "&&", "{", "(", "`", ">", ">>", "2>", "*>")
# cmd.exe's own line continuation, plus a pipeline/AND tail that is not finished.
CMD_OPEN_TAIL = ("|", "||", "&&", "^")
# `rem ...` and the `::` label trick consume the rest of the line, marker included.
CMD_COMMENT = re.compile(r"^\s*@?\s*(?:rem(?:\s|$)|::)", re.IGNORECASE)


def _with_rc_powershell(command: str, mark: str) -> str:
    base = command.rstrip()
    if base.endswith(";"):
        base = base[:-1].rstrip()
    if not base:
        raise ValueError("empty command")
    if base.endswith(PS_OPEN_TAIL):
        raise ValueError(f"this command ends in {base[-3:].strip()!r}, so PowerShell would "
                         "wait for the rest of it, or the exit-code marker would become "
                         "part of a pipeline/expression. Send one complete command.")
    if _has_comment(command):
        raise ValueError("a PowerShell comment would swallow the exit-code marker, and "
                         "then there is no way to tell this command apart from one that "
                         "never finished. Drop the comment.")
    return PS_PREFIX + base + PS_MIDDLE + _ps_rc_suffix(mark)


def _with_rc_cmd(command: str, mark: str) -> str:
    base = command.rstrip()
    if base.endswith(CMD_OPEN_TAIL):
        raise ValueError(f"this command ends in {base[-3:].strip()!r}, so cmd would wait "
                         "for the rest of it. Send one complete command.")
    if base.endswith("&"):                      # `cmd &` is complete; the suffix adds its own
        base = base[:-1].rstrip()
    if not base:
        raise ValueError("empty command")
    if CMD_COMMENT.match(base):
        raise ValueError("a rem/:: comment would swallow the exit-code marker, and then "
                         "there is no way to tell this command apart from one that never "
                         "finished. Drop the comment.")
    return base + _cmd_rc_suffix(mark)


def _with_rc_fish(command: str, mark: str) -> str:
    base = command.rstrip()
    if base.endswith(";"):
        base = base[:-1].rstrip()
    if not base:
        raise ValueError("empty command")
    if base.endswith(("|", "||", "&&")):
        raise ValueError(f"this command ends in {base[-3:].strip()!r}, so fish would "
                         "wait for the rest of it. Send one complete command.")
    if _has_comment(command):
        raise ValueError("a fish comment would swallow the exit-code marker, and then "
                         "there is no way to tell this command apart from one that never "
                         "finished. Drop the comment.")
    return base + _fish_rc_suffix(mark)


def _with_rc(command: str, mark: str, kind: str = "posix") -> str:
    """What to type so the identified shell reports the exit code."""
    if kind == "powershell":
        return _with_rc_powershell(command, mark)
    if kind == "cmd":
        return _with_rc_cmd(command, mark)
    if kind == "fish":
        return _with_rc_fish(command, mark)
    return _with_rc_posix(command, mark)


def _take_rc(body: list[str], mark: str) -> tuple[list[str], int | None]:
    """The output up to the marker line, and the code it carried. Everything after the
    marker is the shell drawing its next prompt -- one line of it for most shells, two
    for the framed ones (powerlevel10k, starship, Kali), and a stray prompt line read
    back as data made put_file compare a prompt against an md5."""
    rc_re = _rc_re(mark)
    for i in range(len(body) - 1, -1, -1):
        m = rc_re.match(body[i].strip())
        if m:
            rest = body[:i]
            # the marker's own leading \n (there so it lands on its own line even when
            # the output had no trailing newline) must not show up as a blank line
            while rest and not rest[-1].strip():
                rest.pop()
            return rest, int(m.group(1))
    return body, None


def _sudo_wrap(command: str) -> str:
    """`sudo -n -- sh -c '<command>'`: the whole command line runs as root (pipes and
    redirections included, which `sudo cmd | other` would not do). `-n` never prompts --
    the password was dealt with by _sudo_preauth before this command existed, so nothing
    running here can be asked for it."""
    return f"sudo -n -- sh -c {shlex.quote(command)}"


def _sudo_preauth_cmd(mark: str) -> str:
    """`sudo -v` on its own, with the prompt marker passed in the ENVIRONMENT.

    `sudo -p <mark>` puts the marker in argv, where any local user can read it off `ps`
    or /proc/<pid>/cmdline; a program running under that sudo could then print the marker
    itself and be handed the vault password. sudo reads SUDO_PROMPT from its own
    environment instead, and a setuid binary's environ is not readable by other users.
    Validating first also means the caller's command has not started yet, so there is
    nothing on the host that could forge the prompt at the moment we answer it."""
    return f"SUDO_PROMPT={shlex.quote(mark)} sudo -v"


async def _answer_sudo(p: Page, s: dict) -> None:
    """Have the Termius renderer type its own saved password for this host into the tab.
    The bridge reads it and types it INSIDE the renderer and returns nothing, so the
    password never crosses the CDP wire, never enters this process, and cannot reach
    the model. It is still a secret being typed into a shell: only ever for a prompt
    this server put there itself (the per-call marker)."""
    await p.call("typeHostPassword", s["id"])


async def _run_locked(p: Page, s: dict, command: str, timeout: int,
                      sudo_mark: str | None = None, rc_re: re.Pattern | None = None,
                      prompt_only: bool = False, marker_only: bool = False,
                      job_capture: bool = False):
    if not s["connected"]:
        raise RuntimeError(f"session {s['name']} is disconnected")
    before = await p.call("read", s["id"])
    prompt = ANSI.sub("", before["prompt_line"]).rstrip()
    # The cursor line must BE an idle shell prompt, or typing now would queue keystrokes
    # into a running program's stdin for the shell to execute later. Two layers, since the
    # line alone cannot tell a prompt from program output that happens to end in "%":
    #   1. the cursor sits right after "<prompt symbol> " with nothing to its right;
    #   2. the screen does not change over SETTLE seconds (a live progress bar does).
    if not _at_prompt(before):
        raise RuntimeError("cursor is not at a shell prompt (a command is still running "
                           "in this tab, or text is already typed); nothing was sent. "
                           "This tab is not usable right now: read_terminal to see what "
                           "is running, or use another tab. This server will not "
                           "interrupt a program it did not start.")
    await asyncio.sleep(SETTLE)
    again = await p.call("read", s["id"])
    if again["lines"] != before["lines"] or again["cursor_row"] != before["cursor_row"] \
            or not _at_prompt(again):
        raise RuntimeError("the screen is still changing, so something is still running "
                           "in this tab; nothing was sent. Check with read_terminal.")
    start = again["prompt_row"]
    # Type first, Enter later. The echo's last row is wherever the cursor sits
    # once typing settles; output starts on the row after it. Counting rows from
    # the command length is wrong: zsh's line editor wraps by itself (rows are
    # not flagged as soft-wrapped) and CJK / emoji take two cells each.
    await p.call("input", s["id"], command)
    echo_end, prev = None, None
    for _ in range(20):
        await asyncio.sleep(0.1)
        cur = await p.call("read", s["id"], start)
        if prev is not None and cur["lines"] == prev["lines"] \
                and cur["cursor_row"] == prev["cursor_row"]:
            echo_end = cur["cursor_row"]
            break
        prev = cur
    if echo_end is None:
        await p.call("input", s["id"], "\x15")      # ctrl-u: leave the line empty
        raise RuntimeError("typed command never settled on screen; line cleared, nothing ran")
    await p.call("input", s["id"], "\r")
    start = echo_end + 1
    if job_capture:
        _job_source(kind="screen", tab=s["id"], start=start, label=s.get("name"))
    status, last, stable = "timeout", None, 0
    answered = 0                        # how many sudo prompts have been answered
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        await asyncio.sleep(0.25)
        data = await p.call("read", s["id"], start)
        cur = _clean(data["lines"])
        if job_capture:
            _job_feed(cur, rc_re=rc_re, prompt=prompt)
        tail = cur[-1] if cur else ""
        stable = stable + 1 if cur == last else 0
        last = cur
        # sudo is asking, with the marker THIS call put in SUDO_PROMPT. The whole line
        # must BE the marker: `endswith` would hand the password to anything that prints
        # a line ending in it, and the marker is not a secret. Read from after the echo,
        # so the marker in the typed command line cannot trigger it either.
        #
        # Counted, not flagged: typing the password leaves sudo's prompt on screen (the
        # password is not echoed, and the blank line the Enter makes is trimmed away), so
        # "the marker is the last line" stays true while PAM is still checking. A flag
        # read that as a second prompt and refused a CORRECT password on any host that
        # took longer than one poll. A real re-prompt prints the marker AGAIN, on its own
        # new line, after "Sorry, try again."
        prompts = sum(1 for ln in cur if ln.strip() == sudo_mark) if sudo_mark else 0
        if prompts > answered:
            if answered:
                await p.call("input", s["id"], "\x03")      # ctrl-c: never type it twice
                raise SudoRefused("sudo asked again, so the password Termius has saved for "
                                  "this host was rejected; the command was interrupted and "
                                  "nothing further was typed")
            try:
                await _answer_sudo(p, s)
            except Exception as e:
                await p.call("input", s["id"], "\x03")
                raise RuntimeError(f"sudo needs a password and none could be typed: {e}. "
                                   "The command was interrupted; answer it in Termius, or "
                                   "run a command that does not need sudo.") from None
            answered, stable, last = prompts, 0, None
            continue
        # A prompt-looking last line only counts when the cursor really sits after a
        # prompt: "Downloading... 45%" stays on screen unchanged for seconds while the
        # program is still running, and used to be reported as done. The marker has to
        # be there too: a continuation prompt is a prompt by every other test, and
        # calling that done gets the NEXT command typed into the continuation.
        # Finished means the marker came back. A prompt on screen is not enough by
        # itself: a continuation prompt is a prompt by every other test, and a command
        # that prints the current PS1 and keeps running (`printf "$PS1"; sleep 3`) looks
        # exactly like one that returned -- and then the next command is typed into a
        # program that is still in the foreground. Nothing legitimate loses its marker
        # now that a swallowing comment is refused up front.
        if marker_only:
            # tmux 控制 pane：提示符匹配会被状态栏/边框干扰（坑 B），完成判据只认 marker。
            if cur and rc_re is not None and any(rc_re.match(ln.strip()) for ln in cur):
                status = "done"
                break
        elif cur and (rc_re is None or any(rc_re.match(ln.strip()) for ln in cur)) \
                and (tail == prompt or (_at_prompt(data) and stable >= 4)):
            status = "done"
            break
        # The shell-identification probe asks for no exit code: a shell that rejected the
        # command (fish reports a syntax error) is back at a prompt with no marker. A
        # stable, genuine prompt is then a finished probe, not a reason to wait out the
        # timeout. Only detection/cleanup pass this; ordinary commands never do.
        if prompt_only and _at_prompt(data) and stable >= 4:
            status = "returned"
            break
        if stable >= 8 and tail.endswith((":", "?", "]")):
            status = "waiting-for-input"
            break

    return status, last, prompt


# ---------- shell identification --------------------------------------------
# One line that means different things on purpose:
#   POSIX      ${VAR:-default} expands (to the value, or "none")
#   PowerShell ${...} is one variable name, ":" and "-" included -> empty
#   cmd        no expansion at all -> the source text comes back literally
# The nonce makes the line unforgeable by whatever was on screen before, and `echo` is
# available (as an alias) in all of them. Fish rejects the syntax, so it gets a second,
# fish-only probe before the answer is called unknown.
def _shell_probe_cmd(nonce: str) -> str:
    return ('echo "@@B=${BASH_VERSION:-none}@@P=${PSVersionTable:-none}'
            '@@Z=${ZSH_VERSION:-none}@@N=' + nonce + '@@C=%OS%@@' '"')


def _shell_probe_re(nonce: str) -> re.Pattern:
    return re.compile(r'^"?@@B=(.*?)@@P=(.*?)@@Z=(.*?)@@N='
                      + re.escape(nonce) + r'@@C=(.*?)@@"?$')


def _fish_probe_cmd(nonce: str) -> str:
    return ('set -q version; and echo "@@FISH=' + nonce + '=$version@@"')


def _fish_probe_re(nonce: str) -> re.Pattern:
    return re.compile(r'^"?@@FISH=' + re.escape(nonce) + r'=(.*?)@@"?$')


def _classify_shell_probe(b: str, p: str, z: str, c: str) -> dict:
    """What the four fields say. Only the shell itself produced these; protocol,
    terminal path and OS name are deliberately not consulted."""
    if c == "Windows_NT" or b.startswith("${BASH_VERSION"):
        return {"kind": "cmd", "family": "cmd", "version": ""}
    if "none" in (b, p, z):
        family = "bash" if b not in ("", "none") else ("zsh" if z not in ("", "none")
                                                        else "sh")
        version = b if family == "bash" else (z if family == "zsh" else "")
        return {"kind": "posix", "family": family, "version": version}
    if not b and not p and not z and c == "%OS%":
        return {"kind": "powershell", "family": "powershell", "version": ""}
    return {"kind": "unknown", "family": "", "version": "",
            "reason": "the probe line did not match a known shell"}


def _parse_shell_probe(lines: list[str], nonce: str) -> dict | None:
    rx = _shell_probe_re(nonce)
    for line in reversed(lines or []):
        m = rx.match(line.strip())
        if not m:
            continue
        info = _classify_shell_probe(*(x.strip() for x in m.groups()))
        info["evidence"] = line.strip()[:200]
        return info
    return None


def _parse_fish_probe(lines: list[str], nonce: str) -> dict | None:
    rx = _fish_probe_re(nonce)
    for line in reversed(lines or []):
        m = rx.match(line.strip())
        if m:
            return {"kind": "fish", "family": "fish", "version": m.group(1).strip(),
                    "evidence": line.strip()[:200]}
    return None


def _cleanup_shell_cmd(kind: str, ups: int) -> str:
    """A command that erases the probe's echo and output from the visible screen and
    leaves the cursor where the probe started (so the fresh prompt redraws there)."""
    if kind == "powershell":
        return ('[Console]::Write(([char]13)+([char]27)+"[2K"+'
                '(([char]27)+"[1A"+([char]13)+([char]27)+"[2K")*%d)' % ups)
    if kind == "cmd":
        # cmd writes its next prompt after a newline, so erase the residue and then move
        # one row above where the prompt should land; the newline puts it back there.
        return ('powershell -NoProfile -Command "[Console]::Write(([char]13)+([char]27)'
                "+'[2K'+(([char]27)+'[1A'+([char]13)+([char]27)+'[2K')*%d+"
                "([char]27)+'[1A')\"" % ups)
    seq = "\\r\\033[2K" + "\\033[1A\\r\\033[2K" * ups
    return f"printf '{seq}'"


async def _cleanup_shell_probe(p: Page, s: dict, kind: str, p0: int) -> None:
    """Best effort: a failed cleanup must not fail the command that needs the shell. The
    tab's prompt check is the real guard against typing into a half-cleaned screen."""
    try:
        d = await p.call("read", s["id"])
        p1 = int(d.get("prompt_row") or 0)
        cols = max(20, int(d.get("cols") or 80))
        prompt = ANSI.sub("", d.get("prompt_line") or "").rstrip()
        rows = p1 - p0
        if rows <= 0:
            return
        rows = min(rows, SHELL_CLEAN_MAX_ROWS)
        sep = 0 if kind == "cmd" else 1
        width = 1
        cmd = ""
        for _ in range(6):
            ups = rows + width
            cmd = _cleanup_shell_cmd(kind, ups)
            wrapped = max(1, math.ceil((len(prompt) + sep + len(cmd)) / cols))
            if wrapped == width:
                break
            width = wrapped
        await _run_locked(p, s, cmd, SHELL_CLEAN_TIMEOUT, prompt_only=True)
    except Exception:
        return


async def _run_probe_locked(p: Page, s: dict, command: str, timeout: int,
                            rc_re: re.Pattern, tries: int = 3):
    """Run a probe, retrying only failures that happened BEFORE anything ran: a newly
    connected tab can still be drawing its banner/prompt when run_on_host reaches it, and
    treating that as "a command is running" made the first run_on_host fail at random.
    A user's command is never retried this way."""
    for attempt in range(tries):
        try:
            return await _run_locked(p, s, command, timeout,
                                     rc_re=rc_re, prompt_only=True)
        except RuntimeError as e:
            transient = any(text in str(e) for text in (
                "screen is still changing", "not at a shell prompt",
                "typed command never settled"))
            if not transient or attempt + 1 >= tries:
                raise
            await asyncio.sleep(0.6)


async def _detect_shell(p: Page, s: dict) -> dict:
    """Probe once, classify, and remove the probe from the user's screen. NEVER consults
    `protocol`: a local tab can be PowerShell, bash (via wsl.exe) or cmd, and an SSH host
    can be any of them too."""
    before = await p.call("read", s["id"])
    p0 = int(before.get("prompt_row") or 0)
    nonce = uuid.uuid4().hex[:8]
    status, last, _ = await _run_probe_locked(
        p, s, _shell_probe_cmd(nonce), SHELL_PROBE_TIMEOUT, _shell_probe_re(nonce))
    lines = _clean(last or [])
    info = _parse_shell_probe(lines, nonce)
    if info is None and status == "returned":
        # Fish rejects ${var:-default}; ask it in a syntax only fish accepts.
        fnonce = uuid.uuid4().hex[:8]
        fstatus, flast, _ = await _run_probe_locked(
            p, s, _fish_probe_cmd(fnonce), SHELL_FISH_TIMEOUT, _fish_probe_re(fnonce))
        info = _parse_fish_probe(_clean(flast or []), fnonce)
        if info is not None:
            status, lines = fstatus, _clean(flast or [])
        else:
            status = fstatus        # a fish probe that timed out is still a bad state
    if info is None:
        evidence = " / ".join(lines[-2:])[:300] if lines else ""
        bad_state = status in ("timeout", "waiting-for-input")
        if bad_state:
            _mark_dirty(s["id"], f"the shell-identification probe did not finish "
                                 f"(status={status})")
            reason = f"the probe did not come back within {SHELL_PROBE_TIMEOUT:g}s"
        else:
            reason = ("the probe came back but matched no supported shell (POSIX, "
                      "PowerShell, cmd or fish)")
            await _cleanup_shell_probe(p, s, "posix", p0)
        return {"kind": "unknown", "reason": reason, "evidence": evidence,
                "at": time.time()}
    await _cleanup_shell_probe(p, s, info["kind"], p0)
    info["at"] = time.time()
    return info


async def _ensure_shell(p: Page, s: dict) -> dict:
    """The tab's identified shell, probing once if needed. The answer is cached on disk:
    another MCP process may work the same tab after this one exits, and it must not add
    a second probe to the user's screen."""
    info = _read_shell(s["id"])
    if info is None:
        info = await _detect_shell(p, s)
        _write_shell(s["id"], info)
    if info.get("kind") == "unknown":
        raise RuntimeError(_unknown_shell_message(
            s, info.get("reason") or "unknown shell", info.get("evidence") or ""))
    return info


async def _run_one(p: Page, s: dict, typed: str, timeout: int,
                   sudo_mark: str | None = None, shell: dict | None = None,
                   job_capture: bool = False) -> dict:
    """Type one prepared line and return {status, rc, body}: the OUTPUT only, with the
    echo, the prompt, the exit-code marker and any sudo prompt taken out."""
    mark = _rc_mark()
    kind = (shell or {}).get("kind", "posix")
    status, last, _ = await _run_locked(p, s, _with_rc(typed, mark, kind), timeout,
                                        sudo_mark=sudo_mark, rc_re=_rc_re(mark),
                                        job_capture=job_capture)
    body = list(last or [])
    if status == "done" and body:
        body = body[:-1]                        # drop the fresh prompt
    body, rc = _take_rc(body, mark)
    if sudo_mark:                               # the prompt sudo printed for us
        body = [ln for ln in body if ln.strip() != sudo_mark]
    return {"status": status, "rc": rc, "body": body}


class SudoRefused(RuntimeError):
    """The host would not authorise sudo. Separate from every other failure because it
    must not be retried: each attempt spends one of the account's login attempts, and
    pam_faillock locks it at three by default."""


async def _sudo_preauth(p: Page, s: dict, timeout: int) -> None:
    """Validate sudo once, in a command of its own, before the caller's command exists.
    Raises when the password was refused or none is saved; the caller must not retry,
    because the next attempt spends another of the host's login attempts on a password
    already known to be wrong (pam_faillock locks the account at three)."""
    mark = f"kcsudo-{uuid.uuid4().hex[:8]}"
    out = await _run_one(p, s, _sudo_preauth_cmd(mark), max(5, min(timeout, 60)),
                         sudo_mark=mark)
    if out["status"] != "done" or out["rc"] != 0:
        # Interrupt whatever it is sitting on. `sudoers` can keep PAM's own prompt
        # instead of SUDO_PROMPT (passprompt_override off), and a PAM module can ask for
        # something else entirely (an OTP). The password is correctly not typed at a
        # prompt we did not create -- but leaving that prompt on screen means the next
        # run_command types a shell command into it, which is both a wasted login
        # attempt and a command going somewhere nobody meant it to go.
        if out["status"] != "done":
            _mark_dirty(s["id"], f"sudo authorisation did not finish "
                                 f"(status={out['status']})")
        with contextlib.suppress(Exception):
            await p.call("input", s["id"], "\x03")
        tail = " / ".join(out["body"][-2:]) or "(no output)"
        raise SudoRefused(f"sudo could not be authorised on {s['name']} "
                          f"(exit={out['rc']}, status={out['status']}): {tail}. The line "
                          "was interrupted, nothing was run as root, and the password will "
                          "not be typed again. If the host asks for something other than a "
                          "password (an OTP), answer it in Termius yourself.")


# ---------- stuck tabs: escape a pager, or close what cannot be recovered -----
# less ignores ctrl-c and leaves on q. Blocking the tab and telling the caller to send
# ctrl-c was a deadlock: the guidance named the one key a pager ignores, and send_key
# refused every other key. Detect the pager, try the keys it actually understands, and
# close an own tab rather than leave a dead one behind.
PAGER_LINES_RE = re.compile(r"^lines \S*/\S+")
# A prefix assignment is only valid before a SIMPLE command. `PAGER=cat ( ... )`,
# `PAGER=cat { ...; }`, `PAGER=cat if ...` and `PAGER=cat foo() {...}` are syntax
# errors, so compound and function-definition commands are left exactly as typed.
PAGER_UNSAFE_START = re.compile(
    r"^\s*(?:[({!]|if\b|for\b|while\b|until\b|case\b|select\b|function\b|"
    r"do\b|then\b|else\b|elif\b|fi\b|done\b|esac\b)")
PAGER_FUNC_DEF = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\s*\(\s*\)")
# Assignments in front of a POSIX SPECIAL builtin persist in the shell, so prefixing
# `set -e` or `export X=1` would leave PAGER=cat behind. Those commands never page.
PAGER_SPECIAL = {"break", "continue", ".", ":", "eval", "exec", "exit", "export",
                 "readonly", "return", "set", "shift", "times", "trap", "unset"}


def _looks_like_pager(read: dict, weak: bool = True) -> bool:
    """True for the screen less/more leave behind: the ':' cursor, "(END)", a
    "lines a-b/N" status, "--More--", or (only when `weak`) the '~' filler rows at
    the bottom. A TIMEOUT must pass weak=False: ordinary build output can contain two
    '~' lines, and acting on that would interrupt or close a running command."""
    lines = [ANSI.sub("", ln or "") for ln in (read.get("lines") or [])]
    if not lines:
        return False
    prompt = ANSI.sub("", read.get("prompt_line") or "").strip()
    if prompt == ":":
        return True
    row = read.get("cursor_row")
    if isinstance(row, int) and 0 <= row < len(lines) and lines[row].strip() == ":":
        return True
    tail = lines[-8:]
    if any("(END)" in ln for ln in tail):
        return True
    if any(PAGER_LINES_RE.match(ln.strip()) for ln in lines):
        return True
    if any("--More--" in ln for ln in tail):
        return True
    if not weak:
        return False
    run = 0
    for ln in [x.strip() for x in lines[-10:]]:
        run = run + 1 if ln == "~" else 0
        if run >= 2:
            return True
    return False


async def _send_escape_key(p: Page, s: dict, key: str) -> bool:
    await p.call("input", s["id"], KEYS[key])
    await asyncio.sleep(PAGER_WAIT)
    return _at_prompt(await p.call("read", s["id"]))


async def _close_if_ours(p: Page, s: dict, tag: str | None) -> bool:
    """Close a stuck tab this identity opened. A user's tab is never closed. The tab
    lock is already held by the caller, so this closes without taking a second one.

    A shared tab is never closed here either: other identities may be using the same
    screen, so a pager escape that fails leaves it blocked instead."""
    if _read_shared(s["id"]) is not None:
        return False
    opened = _read_opened(s["id"])
    if opened is None:
        return False                       # a human opened it: never close it
    if not opened.get("temp"):
        claim = _read_claim(s["id"])
        if not tag or not _owns_tab(s, tag) or (claim and not _mine(claim, tag)):
            return False
    await p.call("closeTab", s["id"])
    _forget_tab(s["id"])
    s["_closed"] = True
    if tag and not opened.get("temp"):
        with contextlib.suppress(Exception):
            _sync_primary(await p.call("sessions"), tag)
    return True


async def _escape_stuck(p: Page, s: dict, tag: str | None,
                        tried: set[str] | None = None) -> dict:
    """Try q, then ctrl-c, then close an own tab. Returns ok / key / closed / last."""
    tried = set(tried or ())
    last = _clean((await p.call("read", s["id"])).get("lines") or [])
    for key in ("q", "ctrl-c"):
        if key in tried:
            continue
        if await _send_escape_key(p, s, key):
            _clear_dirty(s["id"])
            return {"ok": True, "key": key, "closed": False,
                    "last": _clean((await p.call("read", s["id"])).get("lines") or [])}
        last = _clean((await p.call("read", s["id"])).get("lines") or [])
    last = last[-PAGER_SCREEN_TAIL:]
    if await _close_if_ours(p, s, tag):
        return {"ok": False, "key": None, "closed": True, "last": last}
    reason = ("共享 tmux tab 仍可能被其它身份使用，卡死自救不会自动关闭它；"
              "请在 Termius 里手动退出或处理"
              if _read_shared(s["id"]) is not None
              else "the tab did not come back to a prompt after q and ctrl-c")
    _mark_dirty(s["id"], reason, pager=True)
    return {"ok": False, "key": None, "closed": False, "last": last}


async def _escape_timeout(p: Page, s: dict) -> dict:
    """The only attempt a TIMEOUT gets: one q.

    A timed-out command may still be running (a build, an install, `tail -f`), so
    ctrl-c could kill work the caller wanted and closing the tab would destroy it.
    q is harmless to a program reading ordinary stdin, and a real pager leaves on it."""
    if await _send_escape_key(p, s, "q"):
        _clear_dirty(s["id"])
        return {"ok": True, "key": "q", "closed": False,
                "last": _clean((await p.call("read", s["id"])).get("lines") or [])}
    last = _clean((await p.call("read", s["id"])).get("lines") or [])
    _mark_dirty(s["id"], "the command timed out and q did not bring back a prompt",
                pager=True)
    return {"ok": False, "key": None, "closed": False, "last": last}


def _pager_guard(command: str, shell: dict | None, sudo: bool) -> str:
    """Disable pagers for this ONE command, in a POSIX shell only.

    The assignments are shell syntax in front of the command, so `cd` and `export` keep
    acting on the tab's own shell instead of a subshell. cmd and PowerShell reject
    `VAR=value command`, so their tabs are left alone. sudo -n rebuilds the environment,
    so prefixing the sudo line would be dead text; the sudo path deliberately skips it.
    """
    if sudo or (shell or {}).get("kind") != "posix" or not command.strip():
        return command
    if PAGER_UNSAFE_START.match(command) or PAGER_FUNC_DEF.match(command):
        return command
    try:
        words = shlex.split(command)
    except ValueError:
        return f"{PAGER_ENV} {command}"
    # A bare assignment (`FOO=bar`) would otherwise make PAGER=cat persist in the tab:
    # with no command word, the shell sets every assignment in its own environment.
    if words and (words[0] in PAGER_SPECIAL
                  or all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", w) for w in words)):
        return command
    return f"{PAGER_ENV} {command}"


def _pager_setup_cmd(kind: str) -> str:
    """The one line that sets PAGER_ENV in a PowerShell or cmd tab. Unlike a prefix
    assignment, `$env:` / `set` lasts for the rest of that shell session, so this is
    typed once per tab instead of decorating every caller command."""
    pairs = [word.split("=", 1) for word in PAGER_ENV.split()]
    if kind == "cmd":
        return " & ".join(f'set "{name}={value}"' for name, value in pairs)
    return "; ".join(f"$env:{name}='{value}'" for name, value in pairs)


async def _ensure_pager_env(p: Page, s: dict, shell: dict, tag: str | None,
                            timeout: int) -> dict | None:
    """Set the pager variables once in a PowerShell/cmd tab this identity opened.

    Only an own `.opened` tab is touched. A user's tab, a temporary tab, a tab whose
    ownership record was lost (a Termius reconnect can do that) and a tab whose shell
    is not known are left exactly as they are: typing an environment change there
    would alter a shell this server does not own. Success is cached in the `.shell`
    record, so later calls type nothing. Returns a result dict only when the setup
    itself did not finish, so _exec can stop before running the caller's command."""
    if not tag or shell.get("pager_env") or not _owns_tab(s, tag):
        return None
    out = await _run_one(p, s, _pager_setup_cmd(shell["kind"]),
                         max(5, min(timeout, 15)), shell=shell)
    if out["status"] != "done":
        _mark_dirty(s["id"], "setting the pager environment did not finish "
                             f"(status={out['status']})")
        return out
    if out["rc"] == 0:
        shell["pager_env"] = True
        shell["pager_env_at"] = time.time()
        _write_shell(s["id"], shell)
    return None


async def _exec(p: Page, s: dict, command: str, timeout: int, sudo: bool = False,
                tag: str | None = None, setup_pager_env: bool = False) -> dict:
    """One command line, as the caller or (sudo=True) as root.

    A command that does not come back to its exit-code marker leaves the tab in an
    unknown state. If the screen is a pager, q (then ctrl-c) is tried and a successful
    escape returns status "returned"; if neither works, a tab this identity opened is
    closed, and a user's tab is only blocked. Anything else is blocked as before."""
    _raise_if_dirty(s)
    shell = await _ensure_shell(p, s)
    if sudo and shell.get("kind") != "posix":
        raise ValueError(f"sudo=true is only supported on a POSIX shell; this tab is "
                         f"{_shell_name(shell)}")
    if not sudo:
        if setup_pager_env and shell.get("kind") in ("powershell", "cmd"):
            failed = await _ensure_pager_env(p, s, shell, tag, timeout)
            if failed is not None:
                return failed
        out = await _run_one(p, s, _pager_guard(command, shell, sudo), timeout,
                             shell=shell, job_capture=True)
    else:
        await _sudo_preauth(p, s, timeout)
        out = await _run_one(p, s, _sudo_wrap(command), timeout, shell=shell,
                             job_capture=True)
    if out["status"] != "done":
        read = await p.call("read", s["id"])
        # waiting-for-input means the screen froze with a prompt-ish last line: a
        # command is waiting for a key, so the full q -> ctrl-c -> close ladder is safe.
        # timeout means it may still be running: only the strong pager markers count,
        # and only one harmless q is sent (never ctrl-c, never a close).
        waiting = out["status"] == "waiting-for-input"
        if _looks_like_pager(read, weak=waiting):
            if waiting:
                rec = await _escape_stuck(p, s, tag)
                if rec["ok"]:
                    out["status"] = "returned"
                    out["note"] = (f"(the command went into a pager; the tab was left "
                                   f"with send_key({rec['key']!r}), so it is usable "
                                   "again. Its output may be incomplete: no exit code "
                                   "came back.)")
                else:
                    tail = "\n".join(rec["last"]) or "(no screen content)"
                    if rec["closed"]:
                        out["status"] = "closed"
                        out["note"] = (f"(the command went into a pager and neither q "
                                       f"nor ctrl-c brought the shell back, so tab "
                                       f"{s['id'][:8]} was CLOSED. Its content is not "
                                       "recoverable; the next open_local_tab will reuse "
                                       "this session_tag's primary tab or open a new "
                                       "one. The last screen content:\n" + tail + ")")
                    else:
                        out["note"] = ("(the command went into a pager and neither q "
                                       "nor ctrl-c brought the shell back. The tab was "
                                       "NOT closed: it was opened by the user, not by "
                                       "this session_tag. Press q in Termius to leave "
                                       "the pager; the tab stays blocked here. The last "
                                       "screen content:\n" + tail + ")")
            else:
                rec = await _escape_timeout(p, s)
                if rec["ok"]:
                    out["status"] = "returned"
                    out["note"] = ("(the command timed out with a pager-like screen; a "
                                   "single q left it, so the tab is usable again. Its "
                                   "output may be incomplete: no exit code came back.)")
                else:
                    out["note"] = ("(the command timed out and the screen had pager "
                                   "markers, so q was tried once; it did not bring back "
                                   "a prompt. ctrl-c was NOT sent and the tab was NOT "
                                   "closed: the command may still be running.)")
        else:
            _mark_dirty(s["id"],
                        f"the last command did not finish (status={out['status']})")
    return out


# ---------- tmux hosting ------------------------------------------------------
# 一个主机一个 tab：tab 常驻 attach 到 tmux 会话，人随时能看见 agent 在干什么。
# 会话名恒为 agent，所有客户端共用。工作窗口按 <client-prefix>-<tag> 命名，窗口和
# pane 都带 @agent_owner；分配、回收、焦点跟随、控制窗认领一律按它筛选，一个客户端
# 绝不碰另一个客户端的窗口/pane。每个 pane 都是可分配的任务 pane（@agent_state=idle
# / busy）。带外通道可用时编排命令全走 exec，不需要任何控制 pane；只有带外不可用、
# 必须退回“敲键盘 + 读屏”时才临时建立一个独立窗口里的控制 pane（@agent_state=
# control），agent 的键入只落在它上面，命令一律通过 `tmux send-keys -t <pane>` 定向
# 投递。带外恢复并稳定一个宽限期后，_tmux_maybe_retire_control 会把它收掉。
#
# 两个必须绕开的坑：
#   A. 用户把焦点切到任务 pane 时，直接 input() 会静默落进那个 pane。所以降级路径
#      每次键入前无条件切到控制 pane（没有就懒建立），并读屏确认；确认不了就报错，
#      绝不盲打。
#   B. tmux 的窗格边框 / 状态栏让 _at_prompt() 认不出提示符。所以 tmux 模式下完成判据
#      只认结束标记（_run_locked(marker_only=True) / capture-pane 里的 kcrc 行），
#      关 tab 前的空闲判断也不看提示符。
TMUX_SESSION_DEFAULT = "agent"
TMUX_STATUS_SENTINEL = "[[KCTMUX]]"
# 当前窗口的可解析标记。活跃窗口名会出现在状态栏，读屏即可知道 client 停在哪个窗口。
TMUX_CURRENT_FORMAT = ">>KC:#{window_name}<<"
TMUX_INACTIVE_FORMAT = "KC:#{window_name}"
# 当前活动 pane 的标记。只靠窗口名不够：同一个窗口里既有控制 pane 又有任务 pane，
# 必须把 #{pane_id} 放进状态栏才能判断焦点在哪一格；取不到时退回 cursor 矩形判断。
TMUX_PANE_MARK = ">>KCP:#{pane_id}<<"
TMUX_PANE_MARK_RE = re.compile(r">>KCP:(%\d+)<<")
# 控制命令结束时把控制 pane 的最新几何打印成一行。同窗结构下控制 pane 只占窗口
# 一角，整屏读到的行右侧还拼着 `│` 边框和相邻任务 pane 的内容；marker 行会变成
# `kcrc-...=0    │ task output`，按整行匹配永远读不到。轮询先用这一行校准裁剪范围
# （布局可能在同一条命令里被 split/new-window 改掉），再只按控制 pane 的列裁剪。
TMUX_GEOM_RE = re.compile(r"KCG\|(-?\d+)\|(-?\d+)\|(-?\d+)\|(-?\d+)")
TMUX_GEOM_CMD = ("printf 'KCG|'; tmux display-message -p -t \"$TMUX_PANE\" "
                 "'#{pane_left}|#{pane_top}|#{pane_width}|#{pane_height}'")
# 窗口级标记：工作窗口写 work；带外不可用时临时建立的控制窗写 control。
# 控制窗独立于工作窗口，正常路径（带外通道可用）下根本不存在。
TMUX_WORK_KIND = "work"
TMUX_CONTROL_KIND = "control"
# pane 级标记：任务 pane 只写 idle / busy；降级路径临时建立的控制 pane 写 control；
# 工作窗口固定保留的第一个 pane 写 dashboard（跑渲染循环，永不参与任务分配）。
TMUX_CONTROL_STATE = "control"
TMUX_DASHBOARD_STATE = "dashboard"
# dashboard 渲染循环的版本。v4 起只在状态文件变化时重绘，v5 起用亚秒轮询，v6 起
# 解析器能正确读到 @agent_dash_paused，v7 起复活时回填版本/暂停/时间标记，v8 起
# paused 只在 shell 前台时才可信（活循环的 paused 可能是过期脏标记），v9 起面板有
# 预备期形态（阶段/动作流水）并在 attach 时就创建；v10 起闲置超过
# TERMIUS_TMUX_DASH_IDLE 没有 progress 更新就自己退出并交还 shell，且认识
# stop_dashboards 写的 @@STOP@@；v11 起状态文件按 owner+工作窗口命名（与 tab id
# 无关），并带 `-v2-` 格式标记。旧循环靠版本戳在下次 live 快照时被重启。
TMUX_DASH_VER = "11"
# _tmux_dash_resume 的返回值：循环还活着但版本落后。调用方必须走 live 修复路径
# （_tmux_dash_repairs → _tmux_dash_start(restart=True)）先 C-c 再重发，不能往一个
# 正在跑的循环里再键一整套循环。
TMUX_DASH_RESTART_NEEDED = "needs-restart"
# 渲染循环的轮询间隔（秒）。亚秒级让 progress 写完文件后的下一次 stat 就能重绘，
# 焦点切换与新内容几乎同时出现。POSIX 没有强制 sleep 支持小数，循环启动时探测
# 一次，失败退回整数秒。
TMUX_DASH_POLL = "0.25"
TMUX_BORROWED_OPT = "@agent_ctrl_borrowed"
TMUX_DASH_BEAT_WAIT = 1.2
TMUX_DASH_HEARTBEAT_RE = re.compile(r"刷新:\s*(\d{2}:\d{2}:\d{2})")
# 每个工作窗口 = 1 个 dashboard pane + 最多 3 个任务 pane。
TMUX_TASK_PANES = 3
# 共享 poller 的一条脚本最多同时查几个 pane。与任务槽数量无关，沿用旧的 2×2 批量。
TMUX_POLL_BATCH = 4
# dashboard 焦点策略：client 最近这么多秒内有过键盘输入就不抢焦点。
TMUX_DASHBOARD_QUIET = float(os.environ.get("TERMIUS_TMUX_DASH_QUIET", "3"))
# 长命令（几千行输出）必须保住开始标记，否则拿不到正文；用户的 tmux 默认值通常是
# 2000，太小。只增不减，且只作用于本工具自己的会话。
TMUX_HISTORY_LIMIT = 50000
TMUX_PROBE_TIMEOUT = 12
# 承载最低版本门控：低于 3.0 的 tmux 不进入 tmux 模式，按 plain 回退。
# install_tmux 的默认安装器也以这个值为唯一验收标准；源码编译的 tmux 版本另见
# TMUX_SRC_VERSION（只影响「编译哪一个版本」，不改变门控）。
TMUX_HOST_MIN_VERSION = (3, 0)
TMUX_HOST_MIN_VERSION_TEXT = "3.0"
# 源码编译安装 tmux 的固定版本与下载地址：升级时只改这一段，不要散进命令字符串。
# tmux 3.8a 的发布包自带 configure，不需要 autoconf/bison（它们在依赖里只为兼容
# 其他发行版，缺了也能编译）。
TMUX_SRC_VERSION = "3.8a"
TMUX_SRC_URL = ("https://github.com/tmux/tmux/releases/download/"
                + TMUX_SRC_VERSION + "/tmux-" + TMUX_SRC_VERSION + ".tar.gz")
# libevent 是 tmux 的硬依赖。发行版没有开发包（或版本过老、configure 不认）时
# 自己编译；2.1.13-stable 同时满足 tmux 3.x 各版本的下限。
LIBEVENT_SRC_VERSION = "2.1.13-stable"
LIBEVENT_SRC_URL = ("https://github.com/libevent/libevent/releases/download/"
                    "release-" + LIBEVENT_SRC_VERSION + "/libevent-"
                    + LIBEVENT_SRC_VERSION + ".tar.gz")
TMUX_LIBEVENT_MIN_TEXT = "2.0.10"
# ncurses 同理：没有 curses.h / -lncurses 时自己编译（关掉 widec，产出 tmux 认的
# libncurses.so；--with-termlib 顺带产出 libtinfo）。
NCURSES_SRC_VERSION = "6.5"
NCURSES_SRC_URL = ("https://ftp.gnu.org/gnu/ncurses/ncurses-"
                   + NCURSES_SRC_VERSION + ".tar.gz")
TMUX_SRC_PREFIX = "/usr/local"
TMUX_SRC_BUILD_DIR = "/tmp/kc-tmux-build"
# 三个源码包的官方 SHA256。源码编译会把内容直接跑成 root 权限的构建脚本，必须
# 校验；镜像 / 预置目录里的文件同样按它核对。
LIBEVENT_SRC_SHA256 = "f7e9383b8c0baa81b687e5b5eecc01beefaf1b19b64151d95ed61647fe7a315c"
TMUX_SRC_SHA256 = "fabf29af2d69e2760f3d07aed912f281907290a25ec4459e31e4b8cff154d0c9"
NCURSES_SRC_SHA256 = "136d91bc269a9a5785e5f9e980bc76ab57428f604ce3e5a5a90cebc767971cc6"
# 本机（MCP server 所在机器）的源码包缓存。装离线目标机时先缓存、再经 SFTP
# 投递；KC_TMUX_CACHE_DIR 可整体重定向，删掉该目录即可清理缓存。
TMUX_SRC_CACHE_ENV = "KC_TMUX_CACHE_DIR"
# 直连 GitHub 资产在部分网络（含本机实测的 Kylin 主机）会被截断；只在直连失败后
# 才用镜像前缀 + 完整 URL 重试一次，并且同样做 SHA256 校验。KC_TMUX_MIRROR 可覆盖，
# 设为空串即禁用。内网/离线环境也可以把三个 tar.gz 预置到 KC_TMUX_SRC_DIR 指向的
# 目录（文件名固定为 tmux.tar.gz / libevent.tar.gz / ncurses.tar.gz）。
TMUX_SRC_MIRROR = "https://ghproxy.net/"
# 源码编译比包管理器安装慢得多：整条安装脚本给足时间，单次下载/包管理器操作
# 在脚本内部各自带 timeout，避免一个挂死的 dnf/curl 占住 tab。
TMUX_SRC_BUILD_TIMEOUT = 900
TMUX_SHELL_TIMEOUT = 8
TMUX_SWITCH_WAIT = 2.5
TMUX_ATTACH_WAIT = 12.0
# 轮询从 TMUX_POLL_FAST 起指数退避，封顶 TMUX_POLL（tests/tmux_live.py 会把它调小）。
# 短命令第一次判定只需一个很短的 sleep；长命令到封顶后也不再频繁占用控制 pane。
TMUX_POLL = float(os.environ.get("TERMIUS_TMUX_POLL", "0.5"))
TMUX_POLL_FAST = float(os.environ.get("TERMIUS_TMUX_POLL_FAST", "0.04"))
# 初始化 / attach 时把一行命令键入 tab 自己的 shell，正文与回车之间的最小间隔。
# 控制 pane 命令不再用它：正文与回车必须同一次送达（见 _tmux_control_locked）。
TMUX_TYPE_GAP = float(os.environ.get("TERMIUS_TMUX_TYPE_GAP", "0.02"))
# 控制 pane 输入行上可能残留“已键入但没执行”的半条命令（用户手敲了一半，或正文与
# 回车之间被外部切窗撞开）。Ctrl-U + Ctrl-K 清空整行；它们不发回车，不会执行
# 任何残留内容。
TMUX_CLEAR_INPUT = "\x15\x0b"
# 控制命令的结束标记会先于提示符重绘出现；等一瞬间提示符，不算放松安全判据。
TMUX_PROMPT_WAIT = 0.5
# 初始化命令（probe / configure / pick-session）之间只隔一次读屏：上一条命令的结束
# 标记同样会先于提示符重绘出现，紧接着的读屏可能落在重绘中间态。最多等这么久再判
# 失败；判据本身一点不放松（只有提示符 + SETTLE 后画面稳定才允许键入）。
TMUX_READY_WAIT = 1.0
# 空闲 pane 保留多久再回收；默认 10 分钟。
TMUX_IDLE_TTL = float(os.environ.get("TERMIUS_TMUX_IDLE_TTL", "600"))
TMUX_RECLAIM_EVERY = 30.0
# 带外通道恢复后要连续可用这么久，才回收降级时临时建的控制窗。带外 exec 会偶发
# 失败，刚恢复就删、删完又降级会让人看到窗口反复闪烁；60 秒足够滤掉一次抖动，
# 又不至于让人长期盯着一个用不到的控制窗。
TMUX_CONTROL_RETIRE_GRACE = float(
    os.environ.get("TERMIUS_TMUX_CONTROL_GRACE", "60"))
# pane 前台是这些命令时，才算“空闲、可以接新任务”。
TMUX_SHELLS = {"bash", "zsh", "sh", "fish", "dash", "ksh", "mksh", "ash", "busybox"}
# Foreground commands of the dashboard render loop itself (`sleep $TMUX_DASH_POLL`
# between checks, `grep`/`cat`/`date`/`printf` inside one). A dashboard pane whose
# foreground is one of these still has a live loop; its foreground being a shell instead
# means the loop has exited and handed the pane back to the human.
TMUX_LOOP_CMDS = ("sleep", "cat", "date", "printf", "grep")


def _tmux_next_poll(delay: float) -> float:
    return min(TMUX_POLL, max(TMUX_POLL_FAST, delay * 2))


def _tmux_enabled() -> bool:
    """TERMIUS_TMUX=off disables automatic probing/attaching (plain mode everywhere).
    The install tool and an existing tmux state stay usable; only auto-entry is off."""
    return os.environ.get("TERMIUS_TMUX", "auto").strip().lower() not in (
        "off", "0", "no", "false", "disable", "disabled")


def _tmux_early_dashboard() -> bool:
    """Create the work window + dashboard as soon as a tab enters tmux (default on).

    TERMIUS_TMUX_EARLY_DASH=off restores the old behaviour: the first `progress`
    creates them on demand."""
    return os.environ.get("TERMIUS_TMUX_EARLY_DASH", "1").strip().lower() not in (
        "off", "0", "no", "false", "disable", "disabled")


def _tmux_dash_idle_seconds() -> float | None:
    """How long a dashboard may go without a `progress` update before its own render
    loop stops and hands the pane back to the shell. Default 30 minutes.

    TERMIUS_TMUX_DASH_IDLE is in seconds; `m` / `h` suffixes are accepted for
    convenience. 0/off/no/false/disable/disabled turns the self-stop off (same
    spellings as TERMIUS_TMUX). An unparsable value keeps the default rather than
    silently disabling the safety net."""
    raw = os.environ.get("TERMIUS_TMUX_DASH_IDLE", "1800").strip().lower()
    if raw == "":
        raw = "1800"
    if raw in ("off", "0", "no", "false", "disable", "disabled"):
        return None
    mult = 1.0
    if raw.endswith("m"):
        mult, raw = 60.0, raw[:-1]
    elif raw.endswith("h"):
        mult, raw = 3600.0, raw[:-1]
    try:
        value = float(raw) * mult
    except ValueError:
        value = 1800.0
    return value if value > 0 else None


def _tmux_dash_idle_text(seconds: float) -> str:
    """`30 分钟` / `45 秒` — used verbatim in the loop's stop notice."""
    mins = seconds / 60.0
    if seconds >= 60 and abs(mins - round(mins)) < 1e-9:
        return f"{int(round(mins))} 分钟"
    return f"{seconds:g} 秒"


# ---------- out-of-band tmux channel -----------------------------------------
# Once the tab is attached to tmux, orchestration does not need the terminal screen
# at all:
#   local tab -> a subprocess on this machine (wsl.exe inside WSL on Windows)
#   ssh tab   -> Termius' own SSH connection, via an exec channel it already owns
# The remote helper is injected from here instead of bridge.js so the packaged
# bridge stays untouched. It returns only {ok, rc, out}; credentials never move.
# A user's command still goes into a tmux pane through send-keys and stays visible;
# only the tmux primitives that drive the pane pool use this channel.
OOB_BRIDGE = r"""
(() => {
  if (window.__kcOobExec) return true;
  let cached = null;
  const findServices = () => {
    if (cached && cached.connectionMap instanceof Map && cached.mediatorPool) return cached;
    const root = document.getElementById('root');
    const key = root && Object.keys(root).find(k => k.startsWith('__reactContainer'));
    if (!key) return null;
    const queue = [root[key]];
    const seen = new WeakSet();
    for (let visited = 0; queue.length && visited < 40000; visited++) {
      const f = queue.shift();
      if (!f || typeof f !== 'object' || seen.has(f)) continue;
      seen.add(f);
      try {
        const p = f.memoizedProps;
        const v = (p && p.value && p.value.connectionMap instanceof Map
                   && p.value.mediatorPool) ? p.value
          : (p && p.singletons && p.singletons.connectionMap instanceof Map
             && p.singletons.mediatorPool) ? p.singletons : null;
        if (v) return (cached = v);
      } catch (e) {}
      if (f.child) queue.push(f.child);
      if (f.sibling) queue.push(f.sibling);
    }
    return null;
  };
  const quote = s => "'" + String(s).replace(/'/g, "'\\''") + "'";
  window.__kcOobExec = async (tabId, script, timeoutMs) => {
    try {
      const svc = findServices();
      if (!svc) return {ok:false, unavailable:true, error:'Termius services not found'};
      const conn = svc.connectionMap.get(tabId);
      if (!conn) return {ok:false, unavailable:true, error:'tab has no live connection'};
      if (conn.protocol !== 'ssh')
        return {ok:false, unavailable:true, error:'tab is not an SSH tab'};
      let m = null;
      try { m = svc.mediatorPool.mediatorMap.get(tabId); } catch (e) {}
      if (!m && svc.mediatorPool && typeof svc.mediatorPool.getOrCreateInstance === 'function') {
        try { m = svc.mediatorPool.getOrCreateInstance(tabId); } catch (e) {}
      }
      if (!m) return {ok:false, unavailable:true, error:'tab has no live terminal mediator'};
      const prov = m._resolveShellProvider(
        {connection: conn, multiplayerApi: m.multiplayerApi});
      if (!prov || typeof prov.exec !== 'function')
        return {ok:false, unavailable:true, error:'this Termius build exposes no SSH exec'};
      const body = '{ ' + String(script)
        + '\n} 2>&1; __kcoob_rc=$?; printf "\\nKCOOBRC=%s\\n" "$__kcoob_rc"';
      const cmd = 'sh -c ' + quote(body);
      let timer = null;
      let res;
      try {
        res = await Promise.race([
          prov.exec(conn, cmd),
          new Promise((_, reject) => {
            timer = setTimeout(() => {
              const e = new Error('KCOOBRC timeout');
              e.kcTimeout = true;
              reject(e);
            }, Math.max(1000, timeoutMs));
          }),
        ]);
      } catch (e) {
        const msg = String((e && e.message) || e);
        if (e && e.kcTimeout)
          return {ok:false, sent:true, timeout:true, error:msg};
        if (/Disabled exec call/.test(msg))
          return {ok:false, unavailable:true, error:msg};
        return {ok:false, sent:true, error:msg};
      } finally {
        if (timer) clearTimeout(timer);
      }
      if (!res || typeof res.exitCode !== 'number')
        return {ok:false, sent:true, error:'exec returned no exit code'};
      return {ok:true, rc:res.exitCode,
              out:String(res.data == null ? '' : res.data)};
    } catch (e) {
      return {ok:false, unavailable:true,
              error:String((e && e.message) || e)};
    }
  };
  return true;
})()
"""

OOB_RETRY = 15.0

# 带外命令的硬边界：客户端到点只是“不再等”，主机上必须由主机自己的看门狗把整棵
# 进程树收掉，否则一次失去响应的 tmux server 会在主机上留一整套 sh + tmux 进程。
# 宽限 0.5s 让恰好在边界上收尾的命令不被误杀；真正的清理由 _tmux_oob_wrap 完成。
OOB_KILL_GRACE = 0.5
# 与 coreutils timeout 同一约定：124 = 被看门狗终止。带外通道据此把“已发送、
# 结果未知”报成 TmuxOobUnknown，而不是把它当成命令自己的退出码。
OOB_TIMEOUT_RC = 124
# 看门狗终止时打印的标记行。只有它和 124 同时出现才算超时，命令自己退 124 不受影响。
OOB_TIMEOUT_MARK = "KCOOBTIMEOUT"

# 主机端包裹器。看门狗在主机自己的 shell 里跑：到点先把标记文件落下，再结束整棵
# 进程树。标记文件（而不是退出码）是“看门狗终止”的唯一判据——命令自己退出 124
# 时不会被误判，忽略 TERM 的命令也不会漏报。
#
# 不依赖 coreutils `timeout`：它的退出码 124 与“命令自己退出 124”无法区分，换用
# `--preserve-status` 又会在命令自己捕获 TERM 并正常退出时漏报；busybox 的选项集
# 还各不相同。这里的 `sleep` + `ps` 路径在 Linux / macOS / busybox / MSYS 上都是
# POSIX 保证可用的，`ps -A -o` 不可用时退回 `ps -e -f` 的头解析（MSYS 实测走这条）。
OOB_WRAP = r"""(
__kcoob_t=@@T@@
__kcoob_ti=@@TI@@
__kcoob_flag=${TMPDIR:-/tmp}/.kcoob-tmo.$$
rm -f "$__kcoob_flag" 2>/dev/null
__kcoob_ps() {
  if ps -A -o pid= -o ppid= >/dev/null 2>&1; then
    ps -A -o pid= -o ppid= 2>/dev/null
  elif ps -e -f >/dev/null 2>&1; then
    ps -e -f 2>/dev/null
  else
    ps -a -f 2>/dev/null
  fi
}
__kcoob_kids() {
  __kcoob_out=$(__kcoob_ps)
  case $__kcoob_out in
    *PPID*)
      printf '%s\n' "$__kcoob_out" | awk -v r="$1" 'NR == 1 { for (i = 1; i <= NF; i++) { if ($i == "PID") c = i; if ($i == "PPID") q = i } next } q && $q == r { print $c }'
      ;;
    *)
      printf '%s\n' "$__kcoob_out" | awk -v r="$1" '$2 == r { print $1 }'
      ;;
  esac
}
__kcoob_leader() {
  __kcoob_pg=$(ps -o pgid= -p "$1" 2>/dev/null | awk 'NR == 1 { print $1 }')
  [ -n "$__kcoob_pg" ] && [ "$__kcoob_pg" = "$1" ]
}
__kcoob_kill_tree() {
  __kcoob_k=
  for __kcoob_k in $(__kcoob_kids "$1"); do
    __kcoob_kill_tree "$__kcoob_k"
  done
  # 负 pid 只发给确认过的组长：进程组号可以和“当前不是组长”的 pid 相同（前任组长
  # 拉起的成员还活着、组还在，pid 又被回收给了我们的后代），那一发会打到无关进程
  # 组上。查不到 pgid（ps 不支持、进程已消失、权限不足）就只按 pid 发。
  if __kcoob_leader "$1"; then
    kill -TERM "-$1" 2>/dev/null
  fi
  kill -TERM "$1" 2>/dev/null
}
sh -c @@BODY@@ &
__kcoob_body=$!
(
  sleep "$__kcoob_t" 2>/dev/null || sleep "$__kcoob_ti"
  : > "$__kcoob_flag" 2>/dev/null
  __kcoob_kill_tree "$__kcoob_body"
  sleep 0.2 2>/dev/null
  for __kcoob_k in $(__kcoob_kids "$__kcoob_body"); do
    kill -KILL "$__kcoob_k" 2>/dev/null
  done
  if __kcoob_leader "$__kcoob_body"; then
    kill -KILL "-$__kcoob_body" 2>/dev/null
  fi
  kill -KILL "$__kcoob_body" 2>/dev/null
# 看门狗必须脱离 stdout：它继承的是 Python communicate() 的管道写端，只要它还活着，
# 管道就不 EOF，一条 10ms 的 tmux 命令要等满整个 deadline 才返回，于是每条命令都被
# 判超时并降级到屏幕通道。`||` 兜底在 sleep 被 TERM 时也会拉起第二个 sleep，同样持
# 着管道——所以这里连同 stderr 一起丢掉，看门狗本身不需要任何输出。
) >/dev/null 2>&1 &
__kcoob_wd=$!
wait "$__kcoob_body" 2>/dev/null
__kcoob_rc=$?
__kcoob_kill_tree "$__kcoob_wd"
wait "$__kcoob_wd" 2>/dev/null
if [ -e "$__kcoob_flag" ]; then
  rm -f "$__kcoob_flag"
  printf '\n@@MARK@@\n'
  exit 124
fi
exit "$__kcoob_rc"
)"""


# 带外失败的诊断分类。每一类都用不同的措辞，不能再统一写成“不可用”：
#   no-channel   这个目标根本没有带外能力（非 local/ssh、Page 没有 exec）
#   no-tool      本机找不到 tmux/sh（含 Windows 上 tmux 只装在 WSL 里的情形）
#   timeout      命令发出去了，但等不到完成
#   remote-error 通道回了话，但对端报错（原始错误文本必须带上）
#   unparsable   回了话，但结果解析不出来（带收到的原文片段）
#   unknown      兜底：调用方只给了自由文本，没有可归类的信息
OOB_CAT_NO_CHANNEL = "no-channel"
OOB_CAT_NO_TOOL = "no-tool"
OOB_CAT_TIMEOUT = "timeout"
OOB_CAT_REMOTE = "remote-error"
OOB_CAT_UNPARSABLE = "unparsable"
OOB_CAT_UNKNOWN = "unknown"

_OOB_CAT_LABEL = {
    OOB_CAT_NO_CHANNEL: "目标没有带外能力",
    OOB_CAT_NO_TOOL: "本机没有可用的 tmux/sh",
    OOB_CAT_TIMEOUT: "命令超时",
    OOB_CAT_REMOTE: "对端报错",
    OOB_CAT_UNPARSABLE: "结果无法解析",
    OOB_CAT_UNKNOWN: "带外失败（未分类）",
}

# 一句话提示里原因部分的上限。状态文件仍按 300 截断，但这里保证写进去的就已经是
# 完整可读的一句话，结构化结果里的 degraded_reason 与文本提示逐字一致。
OOB_DIAG_LIMIT = 200
# 原始输出先粗剪到这个量级，再按剩余预算细剪；多行错误合成一行，避免提示变日志。
OOB_RAW_LIMIT = 120

_OOB_TMUX_CMD = re.compile(r"\btmux\s+([a-z][a-z0-9-]*)")


def _tmux_oob_raw_text(text, limit: int = OOB_RAW_LIMIT) -> str:
    """把主机返回的多行错误压成一行短文本；绝不让原始输出无限膨胀。"""
    if text is None:
        return ""
    lines = [ln.strip() for ln in str(text).splitlines()]
    one = re.sub(r"\s+", " ", " / ".join(ln for ln in lines if ln)).strip()
    return one if len(one) <= limit else one[:limit - 1] + "…"


def _tmux_oob_command(script: str) -> str:
    """从脚本里认出这条命令想做什么（tmux 子命令），最多三个，供提示分辨意图。

    不还原完整 shell 脚本：提示要的是 list-clients / list-panes / display-message
    这类意图，而不是一份可复制的命令。"""
    names: list[str] = []
    for m in _OOB_TMUX_CMD.finditer(script or ""):
        name = m.group(1)
        if name not in names:
            names.append(name)
        if len(names) >= 3:
            break
    return ("tmux " + "/".join(names)) if names else ""


def _tmux_oob_target(s: dict, tm: dict) -> str:
    """目标身份：本机还是 SSH、走不走 WSL、哪个会话、哪个 socket。

    拿不到的不写，绝不猜。socket 只有默认值一种：所有带外命令都不带 -S/-L，
    且本机路径会清掉 TMUX/TMUX_PANE，用的就是该身份的默认 socket。"""
    proto = (s.get("protocol") or "").strip().lower()
    where = {"local": "本机", "ssh": "SSH"}.get(
        proto, f"协议 {proto or '未知'}")
    if tm.get("wsl"):
        where += " WSL"
    bits = [where]
    if proto == "ssh":
        name = (s.get("name") or "").strip()
        if name:
            bits.append(f"tab {name}")
    if proto in ("local", "ssh"):
        bits.append("socket 默认")
        if tm.get("session"):
            bits.append(f"会话 {tm['session']}")
    return " ".join(bits)


def _tmux_oob_render(category: str, command: str = "", note: str = "",
                     raw: str = "", target: str = "",
                     limit: int = OOB_DIAG_LIMIT) -> str:
    """按“命令与原因优先、原始输出其次、目标身份最后”的优先级拼一句话。

    装得下就四样都写；装不下先丢目标身份，再截原始输出；类别与命令始终保留。"""
    label = _OOB_CAT_LABEL.get(category, _OOB_CAT_LABEL[OOB_CAT_UNKNOWN])
    head = label
    if command:
        head += f"：{command}"
    if note:
        head += f"，{note}"
    tail_raw = f"；原始输出「{raw}」" if raw else ""
    tail_target = f"；目标 {target}" if target else ""
    full = head + tail_raw + tail_target
    if len(full) <= limit:
        return full
    if len(head + tail_raw) <= limit:
        return head + tail_raw                     # 先舍目标身份
    room = limit - len(head) - len("；原始输出「」")
    if raw and room >= 24:
        return head + f"；原始输出「{raw[:room - 1]}…」"
    if len(head) <= limit:
        return head                                # 原始输出也放不下
    return head[:limit - 1] + "…"


class TmuxOobError(RuntimeError):
    """带外通道失败的统一诊断：原因类别、当时那条命令、原始输出、目标身份。

    `str()` 在取用时才渲染，所以通道层可以用 `fill()` 补上它当时才知道的命令与
    目标；记录层用同一份文本写进状态，文本提示与结构化 degraded_reason 逐字一致。"""

    default_category = OOB_CAT_UNKNOWN

    def __init__(self, message: str = "", *, category: str | None = None,
                 command: str = "", raw: str = "", target: str = "",
                 note: str = "") -> None:
        self.category = category or self.default_category
        self.command = command
        # 旧的调用点只给一句自由文本（例如 TmuxOobUnavailable("no channel")）：
        # 没有分类时它就是原始文本，提示里照原样带上，绝不被写死的中文覆盖。
        self.raw = _tmux_oob_raw_text(raw or message)
        self.target = target
        self.note = note
        super().__init__()

    def fill(self, command: str = "", target: str = "") -> "TmuxOobError":
        if command and not self.command:
            self.command = command
        if target and not self.target:
            self.target = target
        return self

    def as_dict(self) -> dict:
        return {"category": self.category, "command": self.command,
                "note": self.note, "raw": self.raw, "target": self.target}

    def __str__(self) -> str:
        return _tmux_oob_render(self.category, self.command, self.note,
                                self.raw, self.target)


class TmuxOobUnavailable(TmuxOobError):
    """The out-of-band channel could not be established; nothing was sent."""


class TmuxOobUnknown(TmuxOobError):
    """The channel broke after sending; whether the command ran is unknown."""


def _tmux_oob_kind(s: dict) -> str | None:
    """Protocol decides the channel, never the other way round.

    local -> this machine only; ssh -> Termius' SSH connection only. A wrong answer
    here would run a remote host's tmux commands on this machine (or vice versa), so
    anything other than these two exact protocols gets no out-of-band channel."""
    proto = (s.get("protocol") or "").strip().lower()
    if proto == "local":
        return "local"
    if proto == "ssh":
        return "ssh"
    return None


def _tmux_write_state(s: dict, tm: dict) -> None:
    """状态写失败不能影响命令结果，所有 tmux 状态写都走这里。"""
    if s.get("id"):
        with contextlib.suppress(Exception):
            _write_tmux(s["id"], tm)


def _tmux_oob_ok_reset(s: dict, tm: dict) -> None:
    """带外通道一断开就清掉“恢复计时”。宽限期必须从最近一次恢复重新算，否则
    时好时坏的通道会让一个早已过期的计时继续生效，控制窗刚建好就被回收。"""
    if tm.pop("oob_ok_since", None) is None:
        return
    _tmux_write_state(s, tm)


def _tmux_oob_diagnose(err, s: dict, tm: dict) -> tuple[str, dict]:
    """把一次失败统一成 (提示文本, 结构化诊断)。两者出自同一份内容，不会一个详尽
    一个敷衍。异常对象会在这一步补上目标身份；纯字符串只能按“未分类”记。"""
    target = _tmux_oob_target(s, tm)
    if isinstance(err, TmuxOobError):
        err.fill(target=target)
        return str(err), err.as_dict()
    raw = _tmux_oob_raw_text(err)
    diag = {"category": OOB_CAT_UNKNOWN, "command": "", "note": "",
            "raw": raw, "target": target}
    return _tmux_oob_render(**diag), diag


def _tmux_oob_mark(s: dict, tm: dict, ok: bool, err="",
                   kind: str | None = None, retry: bool = True) -> None:
    now = time.time()
    prev = tm.get("oob") if isinstance(tm.get("oob"), dict) else {}
    known = kind or prev.get("kind") or _tmux_oob_kind(s)
    if not known:
        return                      # a plain/foreign tab has no channel to record
    if ok:
        # 只在第一次成功时记起点；连续成功不刷新，否则宽限期永远走不完。
        tm.setdefault("oob_ok_since", now)
    else:
        tm.pop("oob_ok_since", None)
    if ok:
        tm["oob"] = {"kind": known, "ok": True, "error": "", "at": now,
                     "retry_at": 0.0}
    else:
        text, diag = _tmux_oob_diagnose(err, s, tm)
        tm["oob"] = {"kind": known, "ok": False, "error": text[:300],
                     "diag": diag, "at": now,
                     "retry_at": now + OOB_RETRY if retry else 0.0}
    if s.get("id"):
        with contextlib.suppress(Exception):
            _write_tmux(s["id"], tm)


# Windows 进程的 PATH 里没有 WSL 的 tmux：Local Terminal 的 shell 本身就是 WSL bash
# 时，探测脚本（在 tab 里跑）看到的是 Linux + tmux，而执行端（本进程）看到的
# `shutil.which("tmux")` 是 None。两边都没错，但带外通道永远建不起来。这里在
# Windows 侧做一次能力探测：wsl.exe 里真的有 tmux 才把命令交给它。结果缓存，避免
# 每次都付子进程开销；成功缓存久一点，失败短一点（用户可能刚在 WSL 里装好 tmux）。
WSL_TMUX_CACHE_OK = 600.0
WSL_TMUX_CACHE_FAIL = 30.0
_WSL_TMUX: dict[str, float | bool | None] = {"at": 0.0, "ok": None}


def _wsl_tmux_available() -> bool:
    """Windows 侧的 `wsl.exe` 里有没有可用的 tmux？绝不抛异常。

    一次很短的子进程探测，答案缓存。wsl.exe 不存在、超时或命令失败都只返回
    False，让调用方干净地退回 plain / 降级路径，不炸掉连接。"""
    now = time.time()
    ok = _WSL_TMUX["ok"]
    if ok is not None:
        ttl = WSL_TMUX_CACHE_OK if ok else WSL_TMUX_CACHE_FAIL
        if now - float(_WSL_TMUX["at"] or 0.0) < ttl:
            return bool(ok)
    try:
        r = subprocess.run(
            ["wsl.exe", "-e", "sh", "-c", "command -v tmux >/dev/null 2>&1"],
            capture_output=True, timeout=5)
        ok = r.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        ok = False
    _WSL_TMUX.update(at=now, ok=ok)
    return bool(ok)


def _tmux_host_wsl(s: dict, shell: dict, info: dict) -> bool:
    """这台 tab 的 tmux 主机是不是 WSL，即使探测脚本说它是"原生 Linux"。

    探测在 tab 里跑：Windows 上 shell 本身就是 WSL bash 的 Local Terminal 会报
    Linux + 有 tmux，于是 info["wsl"] 为假；而 MCP server 是 Windows 进程，PATH
    里没有 tmux。执行端的能力探测能纠正这一点。只有 local tab 能走这个兜底：SSH
    tab 的 tmux 在远端主机上，用 wsl.exe 会跑到错误的机器。"""
    if info.get("wsl"):
        return True
    if sys.platform != "win32":
        return False
    if (s.get("protocol") or "").strip().lower() != "local":
        return False
    kind = shell.get("kind") or "posix"
    if kind in ("powershell", "cmd"):
        return True                     # 这两种 shell 的 tmux 只可能在 WSL 里
    if shutil.which("tmux") is not None:
        return False                    # 本进程自己就能跑原生 tmux
    return _wsl_tmux_available()


def _tmux_oob_argv(tm: dict, script: str) -> list[str] | None:
    if tm.get("wsl") or (sys.platform == "win32"
                         and (tm.get("shell_kind") or "") in ("powershell", "cmd")):
        return ["wsl.exe", "-e", "sh", "-c", script]
    if shutil.which("tmux") is not None:
        sh = shutil.which("sh") or ("/bin/sh" if Path("/bin/sh").exists() else None)
        if sh is None:
            return None
        return [sh, "-c", script]
    if sys.platform == "win32" and _wsl_tmux_available():
        # tab 的 shell 是 WSL bash，而本进程在 Windows 上：同一个 tmux 只能经
        # wsl.exe 到达。把这个判断记到状态里，状态文件路径 / run_script 的落盘
        # 坐标也会跟着切到 WSL（下一次状态写入会持久化）。
        tm["wsl"] = True
        return ["wsl.exe", "-e", "sh", "-c", script]
    return None


def _tmux_oob_wrap(script: str, timeout: float) -> str:
    """把脚本包进主机端看门狗：到点由主机自己结束整棵进程树。

    客户端（JS 的 Promise.race）到点只是不再等待，主机侧的命令照旧跑到底；本机路径
    原先的 `proc.kill()` 也只杀 `sh` 包裹层，`tmux` 子进程会变孤儿。所以超时边界必须
    落在主机自己的 shell 里：一个后台看门狗在 deadline 后先落下标记文件，再遍历
    `ps` 找到本次调用的后台子进程及其全部后代，逐个 TERM（随后补 KILL）。

    判据只看标记文件，不看退出码：命令自己退出 124 不会被误判；命令捕获 TERM 后正常
    退出也不会漏报。没有 coreutils `timeout` 的环境（macOS、精简容器、busybox）行为
    完全一致——这里从来不依赖它，`ps -A -o` 不可用时退回 `ps -e -f` 的头解析。

    进程安全：只对本次调用自己 fork 出来的 pid 动手——`$!` 拿到的那个后台子进程及其
    后代；`kill -TERM -$pid` 只在 $pid 恰好是进程组长时命中的是它自己的进程组，绝不
    对 `$$`（包裹器自己所在的组）发信号。本地子进程另由 `_tmux_oob_end_local` 按
    独立进程组收拾。"""
    deadline = max(1.0, float(timeout)) + OOB_KILL_GRACE
    body = shlex.quote(script)
    return (OOB_WRAP
            .replace("@@T@@", f"{deadline:g}")
            .replace("@@TI@@", str(int(math.ceil(deadline))))
            .replace("@@MARK@@", OOB_TIMEOUT_MARK)
            .replace("@@BODY@@", body))


def _tmux_oob_result(rc: int, lines: list[str], timeout: float) -> dict:
    """把“看门狗终止”还原成 TmuxOobUnknown，而不是一个普通的退出码。

    命令已经发出去了，它的副作用是否发生只有主机知道；把它当普通 rc 返回会让上层
    把一次超时误当成命令自己的失败。标记行由 `_tmux_oob_wrap` 与 124 一起产出，
    所以命令自己退出 124 时仍原样返回。"""
    if rc == OOB_TIMEOUT_RC and lines and lines[-1].strip() == OOB_TIMEOUT_MARK:
        lines.pop()
        raw = _tmux_oob_raw_text(" / ".join(ln for ln in lines[-2:] if ln.strip()))
        raise TmuxOobUnknown(
            category=OOB_CAT_TIMEOUT,
            note=(f"等 {max(1.0, float(timeout)):g}s 未完成，"
                  "主机端看门狗已终止命令树"),
            raw=raw)
    return {"rc": rc, "lines": lines}


async def _tmux_oob_end_local(proc: asyncio.subprocess.Process) -> None:
    """结束本机带外子进程，连它派生的整棵进程树一起收掉。

    子进程以 `start_new_session=True` 启动，是独立会话/进程组的组长，所以 POSIX 上
    一次 `killpg` 就能把包裹 shell、它的看门狗和 tmux 命令一起收掉。Windows 没有
    进程组语义（而且这里是 wsl.exe 中继）：只能杀掉直接子进程，WSL 里的进程树由
    脚本自身的看门狗负责。

    管道不能等 EOF：逃出进程组的孙进程会一直占着写端，主机侧看门狗还要过一会儿
    才杀掉它们。等异常上抛前只收尸直接子进程，然后直接关掉 transport，不把一句
    “已超时”拖到看门狗收尾之后。"""
    if os.name == "posix":
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(ProcessLookupError, OSError):
        proc.kill()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(proc.wait(), 1.0)
    with contextlib.suppress(Exception):
        proc._transport.close()


async def _tmux_oob_local(tm: dict, script: str, timeout: float) -> dict:
    argv = _tmux_oob_argv(tm, _tmux_oob_wrap(script, timeout))
    if argv is None:
        raw = f"which(tmux)={shutil.which('tmux') or '无'}"
        if sys.platform == "win32":
            raw += f"；wsl.exe tmux={_wsl_tmux_available()}"
        raise TmuxOobUnavailable(
            category=OOB_CAT_NO_TOOL,
            note="本机 PATH 里没有 tmux/sh；Windows 上 tmux 只装在 WSL 里也算这一类",
            raw=raw)
    env = dict(os.environ)
    # An agent started inside some other tmux must still address the tab's own
    # default server, not the one that happens to own this process.
    env.pop("TMUX", None)
    env.pop("TMUX_PANE", None)
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT, env=env,
            start_new_session=True)
    except (OSError, NotImplementedError) as e:
        raise TmuxOobUnavailable(
            category=OOB_CAT_NO_TOOL, note="本机 tmux 子进程启动失败",
            raw=f"{type(e).__name__}: {e}" if str(e) else type(e).__name__)
    try:
        raw, _ = await asyncio.wait_for(proc.communicate(),
                                        timeout=max(1.0, float(timeout)))
    except asyncio.TimeoutError:
        await _tmux_oob_end_local(proc)
        raise TmuxOobUnknown(
            category=OOB_CAT_TIMEOUT,
            note=(f"等 {max(1.0, float(timeout)):g}s 未完成，"
                  "已终止本机进程树"))
    except asyncio.CancelledError:
        await _tmux_oob_end_local(proc)
        raise
    return {"rc": proc.returncode, "out": raw.decode("utf-8", "replace")}


async def _tmux_oob_remote(p: Page, s: dict, tm: dict, script: str,
                           timeout: float) -> dict:
    if not hasattr(p, "oob_exec"):
        raise TmuxOobUnavailable(
            category=OOB_CAT_NO_CHANNEL, note="当前 Page 没有 SSH exec 带外能力")
    try:
        res = await p.oob_exec(s["id"], script, timeout)
    except Exception as e:
        raise TmuxOobUnknown(
            category=OOB_CAT_REMOTE, note="SSH exec 调用抛出异常",
            raw=f"{type(e).__name__}: {e}" if str(e) else type(e).__name__)
    if not isinstance(res, dict):
        raise TmuxOobUnknown(
            category=OOB_CAT_UNPARSABLE, note="SSH exec 没有返回结果字典",
            raw=repr(res))
    if res.get("ok"):
        return {"rc": int(res.get("rc") or 0), "out": str(res.get("out") or "")}
    if res.get("unavailable"):
        raise TmuxOobUnavailable(
            category=OOB_CAT_NO_CHANNEL, note="SSH exec 报告通道不可用",
            raw=str(res.get("error") or ""))
    if res.get("timeout"):
        raise TmuxOobUnknown(
            category=OOB_CAT_TIMEOUT,
            note=(f"等 {max(1.0, float(timeout)):g}s 未完成；"
                  "主机端看门狗已到点，收尾未确认"),
            raw=str(res.get("error") or ""))
    raise TmuxOobUnknown(
        category=OOB_CAT_REMOTE, note="SSH exec 返回失败",
        raw=str(res.get("error") or ""))


def _tmux_oob_rc_split(text: str, fallback: int) -> tuple[int, list[str]]:
    """Remote exec loses stdout on a non-zero exit, so the helper runs the script with
    stderr merged and prints KCOOBRC=<real rc> last, leaving the exec itself at 0."""
    lines = text.splitlines()
    for i in range(len(lines) - 1, -1, -1):
        m = re.fullmatch(r"KCOOBRC=(-?\d+)", lines[i].strip())
        if m:
            body = lines[:i]
            while body and not body[-1].strip():
                body.pop()
            return int(m.group(1)), body
    return fallback, lines


async def _tmux_oob_run_raw(p: Page, s: dict, tm: dict, script: str,
                            timeout: float, host_side: bool = False) -> dict:
    """`host_side` 说的是「这段脚本要由主机自己的 shell 跑，不要进 WSL」。只有少数
    需要问 Windows 自己问题的地方用它（比如临时目录在哪），因为 wsl 模式下带外通道
    平时一律进 WSL。"""
    kind = _tmux_oob_kind(s)
    command = _tmux_oob_command(script)
    try:
        if kind == "local":
            # A local Windows tab already runs the script through wsl.exe inside
            # _tmux_oob_argv; wrapping again here would ask WSL to run wsl.exe.
            res = await _tmux_oob_local(tm, script, timeout)
            return _tmux_oob_result(res["rc"], res["out"].splitlines(), timeout)
        if kind == "ssh":
            # The host-side watchdog runs inside the script so it lands on whichever
            # shell actually runs the command (the WSL side when tmux lives there).
            wrapped = _tmux_oob_wrap(script, timeout)
            # An SSH tab whose tmux lives in WSL (a Windows host: the default SSH shell
            # is often GitHub Bash, which has no tmux) runs remote-side, so the wrap
            # has to be inside the script that remote shell executes.
            if tm.get("wsl") and not host_side:
                wrapped = f"wsl.exe -e sh -c {shlex.quote(wrapped)}"
            res = await _tmux_oob_remote(p, s, tm, wrapped, timeout)
            rc, lines = _tmux_oob_rc_split(res["out"], res["rc"])
            return _tmux_oob_result(rc, lines, timeout)
        raise TmuxOobUnavailable(
            category=OOB_CAT_NO_CHANNEL, note="该 tab 协议不是 local/ssh")
    except TmuxOobError as e:
        # 通道层不知道这条命令想干什么、发给谁；在这里一次补齐，之后无论被
        # _tmux_oob_ready 记录还是被 _tmux_control_locked 播报，诊断都完整。
        e.fill(command=command, target=_tmux_oob_target(s, tm))
        raise


async def _tmux_oob_run(p: Page, s: dict, tm: dict, script: str,
                        timeout: float) -> dict:
    res = await _tmux_oob_run_raw(p, s, tm, script, timeout)
    return {"status": "done", "rc": res["rc"],
            "body": _tmux_strip(_clean(res["lines"])), "oob": True}


async def _tmux_oob_probe(p: Page, s: dict, tm: dict) -> None:
    q = shlex.quote(tm["session"])
    # 只验证会话还在：正常路径没有控制 pane，旧的 control_pane 记录还可能指向一个
    # 已被用户 kill 的 pane；拿它当探测目标会把可用的带外通道误判成不可用。
    # 控制 pane 的存活由 _tmux_apply_control 在每次 live 查询时校准。
    # The history bump is best effort: a session created before this server set the
    # option still needs room for a long output, or the start marker is scrolled away.
    script = (f"tmux has-session -t {q} && {{ "
              + _tmux_history_ensure(q) + "; "
              + f"tmux display-message -p -t {q} '#{{session_id}}'; }}")
    try:
        res = await _tmux_oob_run_raw(p, s, tm, script,
                                      min(float(TMUX_SHELL_TIMEOUT), 8.0))
    except TmuxOobUnavailable:
        raise
    except TmuxOobUnknown as e:
        # 探测还没发出任何用户命令，对调用方来说等同于“通道没建起来”；但原始诊断
        # （类别、命令、原文、目标）原样保留，不能在这里丢掉。
        raise TmuxOobUnavailable(
            category=e.category, command=e.command, note=e.note,
            raw=e.raw, target=e.target) from e
    detail = _tmux_oob_raw_text(" / ".join(
        ln for ln in res["lines"][-2:] if ln.strip()))
    if res["rc"] != 0:
        raise TmuxOobUnavailable(
            category=OOB_CAT_REMOTE, command="tmux has-session/display-message",
            note=f"tmux 返回 rc={res['rc']}", raw=detail)
    if not [ln for ln in res["lines"] if ln.strip()]:
        raise TmuxOobUnavailable(
            category=OOB_CAT_UNPARSABLE,
            command="tmux has-session/display-message",
            note="探测命令没有给出会话 id", raw=detail)


async def _tmux_oob_ready(p: Page, s: dict, tm: dict) -> tuple[str | None, str]:
    """(kind, reason). A failed probe is recorded on the tm state so the next calls do
    not pay the same timeout again; after OOB_RETRY seconds it is tried once more."""
    kind = _tmux_oob_kind(s)
    if kind is None:
        _tmux_oob_ok_reset(s, tm)
        e = TmuxOobUnavailable(
            category=OOB_CAT_NO_CHANNEL,
            note=f"该 tab 协议是 {(s.get('protocol') or '未知')}，不是 local/ssh")
        e.fill(target=_tmux_oob_target(s, tm))
        # 没有 kind 也要留下记录：否则 read_terminal 这类只读提示会静默降级。
        _tmux_oob_mark(s, tm, False, e, "none")
        return None, str(e)
    now = time.time()
    o = tm.get("oob")
    if isinstance(o, dict) and o.get("kind") == kind:
        if o.get("ok"):
            return kind, ""
        if now < float(o.get("retry_at") or 0):
            _tmux_oob_ok_reset(s, tm)
            why = str(o.get("error") or "")
            if not why:
                # 升级前写下的旧记录只有 ok=False、没有原因。就地补一句可读诊断，
                # 否则文本提示与结构化结果都会是一条没有信息量的“不可用”。
                e = TmuxOobError(
                    category=OOB_CAT_UNKNOWN,
                    note="旧状态记录没有保存原因（来自升级前的失败）")
                e.fill(target=_tmux_oob_target(s, tm))
                why = str(e)
                o["error"] = why[:300]
                o["diag"] = e.as_dict()
                _tmux_write_state(s, tm)
            return None, why
    try:
        await _tmux_oob_probe(p, s, tm)
    except TmuxOobUnavailable as e:
        _tmux_oob_mark(s, tm, False, e, kind)
        _tmux_oob_ok_reset(s, tm)
        return None, str(e)
    _tmux_oob_mark(s, tm, True, "", kind)
    return kind, ""


async def _tmux_tab_attached_oob(p: Page, s: dict, tm: dict) -> bool | None:
    """True/False from tmux itself; None means the channel is unusable and the caller
    must fall back to the screen. Never reads or types into the tab."""
    kind, _why = await _tmux_oob_ready(p, s, tm)
    if not kind:
        return None
    q = shlex.quote(tm["session"])
    # 只问会话本身：控制 pane 可能不存在（正常路径）或已过期，不能拿它当探针。
    script = ("if [ -n \"$(tmux list-clients -t " + q
              + " -F '#{client_pid}')\" ]; then echo KCATTACHED; fi; "
              + "tmux display-message -p -t " + q + " '#{session_id}'")
    try:
        out = await _tmux_oob_run(p, s, tm, script, TMUX_SHELL_TIMEOUT)
    except (TmuxOobUnavailable, TmuxOobUnknown):
        return None
    if out["rc"] != 0:
        # The channel answered but tmux could not (wrong server, session gone, ...).
        # The screen check can still tell whether this tab is usable, so fall back to
        # it instead of declaring the tab unusable and opening a needless new one.
        return None
    return any(ln.strip() == "KCATTACHED" for ln in out["body"])


def _tmux_oob_degraded(tm: dict) -> tuple[bool, str]:
    o = tm.get("oob")
    if isinstance(o, dict) and o.get("kind") and not o.get("ok"):
        return True, str(o.get("error") or "")
    return False, ""


def _tmux_degraded_note(tm: dict) -> str:
    bad, why = _tmux_oob_degraded(tm)
    if not bad:
        return ""
    return ("(tmux 带外通道已降级为屏幕通道"
            + (f"：{why[:OOB_DIAG_LIMIT]}" if why else "") + ")")


def _tmux_stamp(out: dict, tm: dict) -> dict:
    """Carry a degraded channel into the tool result. Tool output must say when the
    reliable path was not available; a silent fallback looks like a normal answer."""
    bad, why = _tmux_oob_degraded(tm)
    if bad:
        out["degraded"] = True
        out["degraded_reason"] = why
    return out


def _tmux_path(tab_id: str) -> Path:
    return LOCK_DIR / (re.sub(r"[^A-Za-z0-9_-]", "_", tab_id) + ".tmux")


def _tmux_gate_path(tab_id: str) -> Path:
    """这个 tab 上一次已播报过的版本门控判定。与 `.tmux` 分开：`.tmux` 只在真正
    承载后才写，门控失败时没有任何会话状态可记，判定却仍然需要去重。"""
    return LOCK_DIR / (re.sub(r"[^A-Za-z0-9_-]", "_", tab_id) + ".tmuxgate")


# 复用 plain tab 时补做的 tmux 门控探测，结论按 tab 缓存。复用的快路径不能每次都
# 探测（一次探测要读屏 + 等标记），但也不能永远不测：主机可能刚被人装上了 tmux。
# 有效期短于门控询问的 24 小时记忆，因为这里回答的是“现在装没装”，不是“问过没有”。
TMUX_PLAIN_PROBE_TTL = float(os.environ.get("TERMIUS_TMUX_PLAIN_TTL", "600"))


def _tmux_plain_path(tab_id: str) -> Path:
    return LOCK_DIR / (re.sub(r"[^A-Za-z0-9_-]", "_", tab_id) + ".tmuxplain")


def _tmux_plain_read(tab_id: str) -> dict | None:
    """This tab's still-valid plain-tmux probe conclusion, or None when absent/expired."""
    try:
        rec = json.loads(_tmux_plain_path(tab_id).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(rec, dict):
        return None
    at = rec.get("at")
    if not isinstance(at, (int, float)) or not 0 <= time.time() - at < TMUX_PLAIN_PROBE_TTL:
        return None
    if not isinstance(rec.get("gate"), dict):
        return None
    return rec


def _tmux_plain_write(tab_id: str, gate: dict, note: str) -> None:
    """记住这次探测的结论。写入失败只放弃缓存，绝不影响 open_local_tab 本身。"""
    key = {k: gate.get(k) for k in ("ok", "kind", "version", "note")}
    try:
        LOCK_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        _write_json(_tmux_plain_path(tab_id),
                    {"gate": key, "note": note, "at": time.time()}, ".ptmp")
    except OSError:
        pass


def _tmux_gate_broadcast(tab_id: str, info: dict | None) -> str:
    """把一次探测得到的版本门控提示交给调用方；同一 tab 同一判定只给一次。

    只有 `_tmux_enter_mode` 在门控失败时写下的 `gate` 才算判定：复用 tab 的
    “不重复探测” 之类提示没有探测过版本，不能拿去和门控文案混为一谈。判定按
    tab 记录，不按 session_tag 记录——共享 tab 上的多个身份看到的是同一份版本。
    去重记录带 stage：纯版本判定与“因记忆未询问”的抑制说明是两件事，先播过前者
    不能把后者吞掉。
    写入失败只放弃去重，绝不吞掉这次提示。"""
    gate = info.get("gate") if isinstance(info, dict) else None
    if not isinstance(gate, dict):
        # 也认旧形状：探测到了版本、没有承载状态、也没有错误，只可能是门控失败
        # （复用 tab 的提示没有版本；已在 tmux 模式一定带 state；异常一定带 error）。
        version = info.get("version") if isinstance(info, dict) else None
        gate = (_tmux_host_gate(version)
                if version is not None and not info.get("state")
                and not info.get("error") else None)
    if not isinstance(gate, dict) or gate.get("kind") not in ("old", "unknown", "missing"):
        return ""
    stage = "suppress" if isinstance(gate.get("suppress"), dict) else "verdict"
    record = {"kind": gate["kind"], "version": gate.get("version"),
              "stage": stage, "at": time.time()}
    path = _tmux_gate_path(tab_id)
    try:
        last = json.loads(path.read_text())
    except (FileNotFoundError, ValueError):
        last = None
    if isinstance(last, dict) and last.get("kind") == record["kind"] \
            and last.get("version") == record["version"] \
            and (last.get("stage") or "verdict") == record["stage"]:
        return ""
    try:
        LOCK_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        _write_json(path, record, ".gtmp")
    except OSError:
        pass
    return str(gate.get("note") or "").strip()


# ---------- tmux version gate: ask in the tab, remember per host -----------------
# 旧版/未安装 tmux 时在 tab 里问一次：60 秒倒计时，只有按 y 才安装。决策按主机记
# 在 `.tmuxdecision`，换 tab、换 session_tag、临时连接都不会重复询问。
# 抑制窗口按结局分档：明确拒绝（以及装好）记 24 小时；无人应答、安装失败只记
# 30 分钟——用户没看到询问或升级没成功，不该和明确拒绝享受同样的静默。
# 询问只发生在 POSIX bash/zsh、plain、干净提示符上；其余情形保持原来的文本提示。
TMUX_GATE_ASK_TTL = 24 * 3600
TMUX_GATE_RETRY_TTL = 30 * 60
# 测试把它改成 1 秒；环境变量给真机留一个不用改代码的出口。必须 >= 1。
TMUX_GATE_ASK_SECONDS = float(os.environ.get("TERMIUS_TMUX_ASK_SECONDS", "60"))


def _tmux_env_seconds(name: str, default: int) -> int:
    """TTL 环境变量：0、负数、非数字一律回落默认值，既不崩溃也不变成 0。"""
    try:
        value = int(float(os.environ.get(name, str(default))))
    except (TypeError, ValueError, OverflowError):
        return default
    return value if value >= 1 else default


def _tmux_gate_ask_ttl() -> int:
    return _tmux_env_seconds("TERMIUS_TMUX_ASK_TTL", TMUX_GATE_ASK_TTL)


def _tmux_gate_retry_ttl() -> int:
    return _tmux_env_seconds("TERMIUS_TMUX_RETRY_TTL", TMUX_GATE_RETRY_TTL)


def _tmux_ask_window(rec: dict) -> int:
    """按记录内容选抑制窗口：无人应答/安装失败重试快，其余（含旧记录）按 24h。

    旧版本把「拒绝」和「超时」都写成 result=cancelled，无法再区分；表外未知值
    也一律按 24h 处理——宁可少问，不可变成刷屏。"""
    return (_tmux_gate_retry_ttl()
            if rec.get("result") in ("timeout", "failed")
            else _tmux_gate_ask_ttl())


def _tmux_ttl_text(seconds: int) -> str:
    """窗口文案：整小时写「24 小时」，整分写「30 分钟」，其余写秒。"""
    if seconds % 3600 == 0:
        return f"{seconds // 3600} 小时"
    if seconds % 60 == 0:
        return f"{seconds // 60} 分钟"
    return f"{seconds} 秒"


def _tmux_remaining_text(seconds: float) -> str:
    """剩余抑制时间：分钟/小时粒度，向上取整到分钟。"""
    left = max(60, math.ceil(seconds))
    if left >= 3600:
        hours, rest = divmod(left, 3600)
        minutes = rest // 60
        return f"{hours} 小时" + (f" {minutes} 分钟" if minutes else "")
    return f"{left // 60} 分钟"


def _tmux_gate_ask_mode() -> str:
    """auto（默认，按 24h 记忆决定）/ always（跳过记忆立即重问）/ off（永不询问）。

    `always` 就是“用户想立即重问”的开关；不需要默认开启。"""
    raw = os.environ.get("TERMIUS_TMUX_ASK", "auto").strip().lower()
    if raw in ("off", "never", "0", "no", "false", "disable", "disabled"):
        return "off"
    if raw in ("always", "force"):
        return "always"
    return "auto"


def _tmux_gate_host_key(scope: dict | None, s: dict) -> str:
    """一台主机一个键，与 tab / session_tag 无关。地址最稳定；本地 tab 只有 local。"""
    if scope:
        address = str(scope.get("address") or "").strip()
        if address:
            return address
        if scope.get("scope") == "local":
            return "local"
        label = str(scope.get("label") or "").strip()
        if label:
            return label
    address = str(s.get("address") or "").strip()
    return address or str(s.get("name") or s["id"][:8])


def _tmux_gate_host_label(scope: dict | None, s: dict) -> str:
    key = _tmux_gate_host_key(scope, s)
    return "本地" if key == "local" else key


def _tmux_ask_path(host_key: str) -> Path:
    """按主机记录的门控决策；规范化方式与 `.tmuxgate` 一致（只保留 [A-Za-z0-9_-]）。"""
    return LOCK_DIR / (re.sub(r"[^A-Za-z0-9_-]", "_", str(host_key)) + ".tmuxdecision")


def _tmux_ask_read(host_key: str) -> dict | None:
    try:
        rec = json.loads(_tmux_ask_path(host_key).read_text())
    except (OSError, ValueError):
        return None
    return rec if isinstance(rec, dict) else None


def _tmux_ask_write(host_key: str, decision: str, result: str,
                    version: str | None) -> dict:
    """写入失败只放弃记忆：决策文件不是主流程的前置条件。"""
    rec = {"host": host_key, "decision": decision, "result": result,
           "version": version, "at": time.time()}
    try:
        LOCK_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        _write_json(_tmux_ask_path(host_key), rec, ".gtmp")
    except OSError:
        pass
    return rec


def _tmux_ask_recent(host_key: str) -> dict | None:
    rec = _tmux_ask_read(host_key)
    at = rec.get("at") if isinstance(rec, dict) else None
    if not isinstance(at, (int, float)):
        return None
    age = time.time() - at
    return rec if 0 <= age < _tmux_ask_window(rec) else None


def _tmux_ask_suppress_note(host_key: str, rec: dict) -> str:
    """因记忆跳过询问时必须说清四件事：为什么没问、记了什么、还剩多久、怎么解除。"""
    ttl = _tmux_ask_window(rec)
    at = rec.get("at")
    age = (time.time() - at) if isinstance(at, (int, float)) else 0.0
    left = _tmux_remaining_text(max(0.0, ttl - age))
    path = _tmux_ask_path(host_key).resolve()
    return (f"该主机已有一次决策记录（decision={rec.get('decision') or '?'}, "
            f"result={rec.get('result') or '?'}），本次未询问；剩余抑制时间约 "
            f"{left}，删除 {path} 可立即解除抑制"
            "（修改环境变量需要重启 server）。")


def _tmux_ask_result(info: dict | None) -> dict | None:
    """`_tmux_enter_mode` 带出的询问结果（若这次确实询问并得到了结局）。"""
    ask = info.get("ask") if isinstance(info, dict) else None
    return ask if isinstance(ask, dict) and ask.get("text") else None


def _tmux_version_display(version: str | None) -> str:
    """'tmux 3.5' / '3.5' → '3.5'，避免拼出「tmux tmux 3.5」。"""
    text = str(version or "").strip()
    if text.lower().startswith("tmux"):
        text = text[4:].lstrip(" _").strip()
    return text


def _tmux_ask_status_line(s: dict) -> str:
    key = _tmux_gate_host_key(_scope_for_session(s), s)
    rec = _tmux_ask_read(key)
    if rec is None:
        return f"  gate-decision: none (host={key})"
    at = rec.get("at")
    when = (time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(at))
            if isinstance(at, (int, float)) else "?")
    ttl = _tmux_ask_window(rec)
    if _tmux_ask_recent(key):
        # 拒绝类沿用「24h」口径；未应答/失败类按重试窗口显示成分钟。
        window = (f"{ttl // 3600}h 内不再询问" if ttl % 3600 == 0
                  else f"{max(1, ttl // 60)} 分钟内不再询问")
    else:
        window = "已过期，下次会重新询问"
    return (f"  gate-decision: {when} decision={rec.get('decision') or '?'} "
            f"result={rec.get('result') or '?'} "
            f"version={rec.get('version') or '?'} (host={key}; {window})")


def _tmux_gate_ask_lines(label: str, gate: dict, seconds: int) -> list[str]:
    version = str(gate.get("version") or "").strip()
    detected = f"tmux {_tmux_version_display(version)}" if version else "未安装 tmux"
    return [
        f"[termius-mcp] 主机 {label}：检测到 {detected}；承载要求 tmux >= "
        f"{TMUX_HOST_MIN_VERSION_TEXT}。",
        "[termius-mcp] 按 y（可带回车）立即升级/安装 tmux；输入其他内容或直接回车"
        "视为取消。",
        f"[termius-mcp] {seconds} 秒内没有确认将自动取消；"
        f"明确拒绝记 {_tmux_ttl_text(_tmux_gate_ask_ttl())}，"
        f"无人应答或失败只记 {_tmux_ttl_text(_tmux_gate_retry_ttl())}",
    ]


def _tmux_gate_ask_cmd(label: str, gate: dict, seconds: int, nonce: str) -> str:
    """一条可整行键入的 POSIX 命令：说明 + 原地刷新的倒计时 + y 判定。

    结尾的 `KCTMUXASK-<nonce>=...` 是完成标记；`_run_locked` 只认它，不靠提示符
    判断交互是否结束。整段放在 `( ... )` 子 shell 里，变量不会污染用户的 shell。

    倒计时行必须在给结论之前清掉：用户按 y 的回显会拼在那一行末尾，确认后若直接
    换行打印，屏幕上会留下「... 52 秒后自动取消 y」。`read` 正常返回说明用户按了
    回车、光标已经落到下一行，先上移一行再清；超时（只读到半个键）时光标还在
    倒计时行上，只清当前行。"""
    lines = _tmux_gate_ask_lines(label, gate, seconds)
    shown = " ".join(shlex.quote(x) for x in lines)
    bar = ("printf '\\r[termius-mcp] 按 y 确认升级 tmux，%s 秒后自动取消 "
           "\\033[K' \"$i\"")
    clear_bar = ("if [ \"$f\" = 1 ]; then printf '\\r\\033[K\\033[1A\\r\\033[K'; "
                 "else printf '\\r\\033[K'; fi")
    confirm = (f"{clear_bar}; printf '已确认，正在安装 tmux。\\n'; "
               f"printf 'KCTMUXASK-{nonce}=yes\\n'")
    cancel = (f"{clear_bar}; printf '已取消，继续使用 plain 模式。\\n'; "
              f"printf 'KCTMUXASK-{nonce}=no\\n'")
    timeout = (f"{clear_bar}; printf '已取消，继续使用 plain 模式。\\n'; "
               f"printf 'KCTMUXASK-{nonce}=timeout\\n'")
    return (
        f"printf '%s\\n' {shown}; "
        f"( i={seconds}; a=; r=; f=0; while [ \"$i\" -gt 0 ] && [ -z \"$r\" ]; do "
        f"{bar}; if read -t 1 a; then f=1; else f=0; fi; "
        "case \"$a\" in y|Y) r=yes;; *) [ \"$f\" = 1 ] && r=no;; esac; "
        "a=; i=$((i-1)); done; "
        f"if [ \"$r\" = yes ]; then {confirm}; "
        f"elif [ \"$r\" = no ]; then {cancel}; "
        f"else {timeout}; fi )"
    )


def _tmux_gate_reason(exc: BaseException) -> str:
    text = " ".join(str(exc).split())
    return (text[:160] + "…") if len(text) > 160 else (text or "未知原因")


async def _tmux_gate_tab_line(p: Page, s: dict, text: str) -> None:
    """把一句失败原因打到 tab 里。安装失败后屏幕可能不干净，尽力而为。"""
    with contextlib.suppress(Exception):
        await _tmux_plain_run(p, s, {"kind": "posix"},
                              "printf '%s\\n' " + shlex.quote(text),
                              TMUX_SHELL_TIMEOUT)


async def _tmux_focus_tab(p: Page, s: dict) -> str:
    """把 Termius 界面强行切到本次询问所在的 tab；失败时返回一句可播报的说明。

    用户可能正停在另一台主机的 tab 或别的 pane 上，询问打进他看不见的地方等于没问。
    所以只在询问开始时抢一次焦点，之后用户再切走就不管了。
    切不过去不是询问的前置条件：返回说明、照常询问，绝不因此让调用失败。
    跨多个 Termius 主窗口切不了（Page 只驱动其中一个 renderer），桥接层会如实报错。"""
    try:
        res = await p.call("activateTab", s["id"])
    except Exception as e:
        return f"未能把界面切到该 tab：{_tmux_gate_reason(e)}"
    if isinstance(res, dict) and isinstance(res.get("changed"), bool):
        return ""                       # True=已切过去；False=本来就在前台
    return "未能把界面切到该 tab：Termius 没有确认切换结果"


async def _tmux_gate_ask(p: Page, s: dict, shell: dict, info: dict | None,
                         gate: dict, scope: dict | None) -> dict | None:
    """在 tab 里询问一次要不要升级/安装 tmux。

    返回 None 表示“没有询问”（条件不满足或交互失败），调用方走原有文本提示。
    返回 dict：decision=yes 表示用户确认（安装由调用方执行）；decision=no 表示
    用户明确拒绝；decision=none 表示无人应答。后两种本函数已经写好决策记录，
    抑制窗口按结局分档（拒绝 24h，未应答 30 分钟）。另有一种 `{"decision": None,
    "suppressed": <记录>}`：环境本来允许询问，只是被未过期的决策记录挡住；调用方
    据此才能准确地说“因为记录而没有询问”。"""
    if _tmux_gate_ask_mode() == "off" or gate.get("kind") not in ("old", "missing"):
        return None
    if shell.get("kind") != "posix" or shell.get("family") not in ("bash", "zsh"):
        return None
    if (info or {}).get("inside"):
        return None
    # 已有 tmux 承载（哪怕是别的身份的记录）就绝不在它上面询问。
    if _read_tmux_any(s["id"]) is not None or _read_tmux(s["id"], None) is not None:
        return None
    key = _tmux_gate_host_key(scope, s)
    rec = (_tmux_ask_recent(key)
           if _tmux_gate_ask_mode() != "always" else None)
    if rec is not None and p is None:
        # 没有 Page（单测桩）就无法验证提示符；记忆仍是已知的唯一阻塞原因。
        return {"decision": None, "suppressed": rec}
    try:
        data = await p.call("read", s["id"])
    except Exception:
        return None
    if not _at_prompt(data) or _tmux_status_line(data):
        return None
    if rec is not None:
        # 走到这里说明环境本来允许询问：这次跳过确实是未过期的记录造成的。
        return {"decision": None, "suppressed": rec}
    # 询问只发一次，因此切 tab 也只抢一次；用户中途切走是他自己的选择。
    focus_note = await _tmux_focus_tab(p, s)
    seconds = int(max(1, round(TMUX_GATE_ASK_SECONDS)))
    nonce = uuid.uuid4().hex[:8]
    cmd = _tmux_gate_ask_cmd(_tmux_gate_host_label(scope, s), gate, seconds, nonce)
    status, last, _ = "timeout", [], ""
    try:
        status, last, _ = await _run_locked(
            p, s, cmd, seconds + 30,
            rc_re=re.compile(r"^KCTMUXASK-" + nonce + r"=(yes|no|timeout)$"))
    except Exception:
        return None
    finally:
        # 用户可能按了半个键：清掉输入行，别让它拼到下一条命令前面。
        with contextlib.suppress(Exception):
            await p.call("input", s["id"], "\x15")
    if status != "done":
        # 脚本没有正常收尾（极少数：屏幕被外部打断）。中断它，按“没问过”处理。
        with contextlib.suppress(Exception):
            await p.call("input", s["id"], "\x03")
        return None
    answer = ""
    for ln in reversed(_clean(last or [])):
        m = re.match(r"^KCTMUXASK-" + nonce + r"=(yes|no|timeout)$", ln.strip())
        if m:
            answer = m.group(1)
            break
    if answer == "yes":
        return {"decision": "yes", "result": "confirmed", "focus_note": focus_note}
    if answer == "timeout":
        _tmux_ask_write(key, "none", "timeout", gate.get("version"))
        text = (f"无人应答：{seconds} 秒倒计时结束仍未确认，本次按 plain 模式继续；"
                f"{_tmux_ttl_text(_tmux_gate_retry_ttl())}后才会再次询问")
        if focus_note:
            text = f"{text}；{focus_note}"
        return {"decision": "none", "result": "timeout",
                "version": gate.get("version"), "prefix": "⚠", "text": text}
    _tmux_ask_write(key, "no", "declined", gate.get("version"))
    text = ("已询问，用户选择暂不升级，"
            f"{_tmux_ttl_text(_tmux_gate_ask_ttl())}内不再询问（已拒绝）")
    if focus_note:
        text = f"{text}；{focus_note}"
    return {"decision": "no", "result": "declined",
            "version": gate.get("version"), "prefix": "⚠",
            "text": text}


async def _tmux_gate_install(p: Page, s: dict, shell: dict, gate: dict,
                             scope: dict | None, tag: str | None,
                             temp: bool) -> tuple[dict | None, dict]:
    """用户确认后执行安装/升级并重新探测。返回 (新 probe info, ask 结局)。

    失败时新 info 为 None，ask 结局带失败文案；无论成功失败都不抛异常。"""
    key = _tmux_gate_host_key(scope, s)
    result = "installed" if gate.get("kind") == "missing" else "upgraded"
    try:
        version = await _install_tmux_apply(p, s, shell, tag, temp, None, None, 300)
    except Exception as e:
        reason = _tmux_gate_reason(e)
        text = f"升级失败：{reason}；本次按 plain 模式继续"
        await _tmux_gate_tab_line(p, s, text)
        _tmux_ask_write(key, "yes", "failed", gate.get("version"))
        return None, {"decision": "yes", "result": "failed",
                      "version": gate.get("version"), "prefix": "⚠", "text": text}
    probe_shell = shell
    if await _tmux_needs_wsl(p, s, shell.get("kind") or "posix"):
        # Git Bash + WSL：安装落在 WSL 里，重新探测也必须经 wsl.exe。
        probe_shell = dict(shell, tmux_wsl=True)
    probe = await _tmux_plain_run(p, s, probe_shell, _tmux_probe_script(),
                                  TMUX_PROBE_TIMEOUT)
    info = _tmux_parse_probe(probe["body"])
    gate2 = _tmux_host_gate(info.get("version") if info else None)
    if not gate2["ok"]:
        reason = f"安装后重新探测仍为 {gate2.get('version') or '不可用'}"
        text = f"升级失败：{reason}；本次按 plain 模式继续"
        await _tmux_gate_tab_line(p, s, text)
        _tmux_ask_write(key, "yes", "failed",
                        gate2.get("version") or gate.get("version"))
        return None, {"decision": "yes", "result": "failed",
                      "version": gate.get("version"), "prefix": "⚠", "text": text}
    _tmux_ask_write(key, "yes", result, version)
    shown = _tmux_version_display(version)
    text = (f"已升级到 tmux {shown}，已进入 tmux 模式" if result == "upgraded"
            else f"已安装 tmux {shown}，已进入 tmux 模式")
    return info, {"decision": "yes", "result": result, "version": version,
                  "prefix": "✓", "text": text}


# 会话级字段跟着 tab 走；其余字段属于某个客户端身份，存在 `work` 分节里。多个客户端
# 共用同一个 tmux tab 时，各自的工作窗口名 / 控制 pane 记录因此不会互相覆盖。
TMUX_SESSION_KEYS = ("session", "prefix", "version", "wsl", "shell_kind", "oob", "at")


def _read_tmux_raw(tab_id: str) -> dict | None:
    """The raw state file, validated only by carrying a session name.

    Both layouts pass: the old flat file and the sectioned one. The caller decides
    which identity's fields it may see."""
    try:
        info = json.loads(_tmux_path(tab_id).read_text())
    except (FileNotFoundError, ValueError):
        return None
    if not isinstance(info, dict) or not info.get("session"):
        return None
    return info


def _tmux_merge(info: dict, section: dict) -> dict:
    """会话级字段 + 一个身份分节，形状与旧版扁平状态一致。"""
    out = {k: v for k, v in info.items() if k in TMUX_SESSION_KEYS}
    out.update(section)
    return out


def _read_tmux(tab_id: str, tag: str | None = None) -> dict | None:
    """One identity's view of a tab's tmux state, or None when there is no state.

    With `tag`: session-level fields plus that identity's `work` section. Without:
    this process's temporary section first, then the only section if there is just one.
    A multi-section state without a tag is ambiguous, so it answers None rather than
    letting an unrelated identity read (and later overwrite) someone else's record.
    A legacy flat file is returned as-is, and with a tag only when it names this exact
    identity. Callers that work on behalf of a tag must pass it; tagless reads remain
    for temporary tabs and old call sites.
    """
    info = _read_tmux_raw(tab_id)
    if info is None:
        return None
    work = info.get("work")
    if not isinstance(work, dict):
        # 老格式：没有 work 分节，整份就是一个身份的状态。
        if not tag:
            return info
        owner = _tmux_owner(tag, False)
        if info.get("owner") == owner and info.get("tag") == tag \
                and not info.get("temp"):
            return info
        return None
    if tag:
        section = work.get(_tmux_owner(tag, False))
        return _tmux_merge(info, section) if isinstance(section, dict) else None
    section = work.get(_tmux_owner(None, True))
    if isinstance(section, dict):
        return _tmux_merge(info, section)
    if len(work) == 1:
        only = next(iter(work.values()))
        if isinstance(only, dict):
            return _tmux_merge(info, only)
    return None


def _read_tmux_any(tab_id: str) -> dict | None:
    """Any one identity's view. Used when joining a shared tab: the session-level
    fields are common, and the section that happens to be there only supplies them."""
    info = _read_tmux_raw(tab_id)
    if info is None:
        return None
    work = info.get("work")
    if isinstance(work, dict) and work:
        section = next((x for x in work.values() if isinstance(x, dict)), None)
        return _tmux_merge(info, section) if section is not None else None
    return info


def _write_tmux(tab_id: str, info: dict) -> None:
    """Persist one identity's view without dropping the other sections.

    The read-modify-write runs under the claims mutex because every MCP process may
    join the same shared tab; a plain overwrite would silently erase the other
    identities' work-window and control-pane records. `info` without an owner keeps
    the old flat format, which old callers and old tests still produce.
    """
    LOCK_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    owner = info.get("owner")
    with _claims_mutex():
        if not owner:
            _write_json(_tmux_path(tab_id), info, ".ttmp")
            return
        raw = _read_tmux_raw(tab_id) or {}
        work = raw.get("work")
        if not isinstance(work, dict):
            # 老扁平文件里的身份字段属于它自己记录的 owner；迁移成一个分节，
            # 否则这次写入会把那份记录丢掉。
            work = {}
            old_owner = raw.get("owner")
            if old_owner:
                work[old_owner] = {
                    k: v for k, v in raw.items()
                    if k not in TMUX_SESSION_KEYS and k != "work"}
        session = {k: v for k, v in raw.items() if k in TMUX_SESSION_KEYS}
        session.update({k: info[k] for k in TMUX_SESSION_KEYS if k in info})
        work[owner] = {k: v for k, v in info.items()
                       if k not in TMUX_SESSION_KEYS and k != "work"}
        payload = dict(session)
        payload["work"] = work
        _write_json(_tmux_path(tab_id), payload, ".ttmp")


def _clear_tmux(tab_id: str) -> None:
    _tmux_path(tab_id).unlink(missing_ok=True)


# ---------- shared tmux tabs -------------------------------------------------
# 一个 tab 只能有一个可见标题，所以共享靠标题 + 记录：<tab_id>.shared 记着它属于
# 哪个 scope（本地 / 某台主机）以及哪些 (client, tag) 已经加入。记录与 .tmux 分开，
# 状态文件仍只有一个；members 是“谁可以复用这个 tab”的唯一凭据。

def _shared_path(tab_id: str) -> Path:
    """Path of the shared-record file for one tab id."""
    return LOCK_DIR / (re.sub(r"[^A-Za-z0-9_-]", "_", tab_id) + ".shared")


def _read_shared(tab_id: str) -> dict | None:
    """The tab's shared record, or None when it is not a shared tab."""
    try:
        rec = json.loads(_shared_path(tab_id).read_text())
    except (FileNotFoundError, ValueError):
        return None
    return rec if isinstance(rec, dict) else None


def _shared_members(rec: dict | None) -> list[dict]:
    """The record's member entries, ignoring malformed ones."""
    if not isinstance(rec, dict):
        return []
    return [m for m in rec.get("members") or [] if isinstance(m, dict)]


def _shared_member(rec: dict | None, client: str, tag: str) -> bool:
    """Whether this exact (client, tag) is on the member list."""
    return any(m.get("client") == client and m.get("tag") == tag
               for m in _shared_members(rec))


def _is_shared_tab(tab_id: str) -> bool:
    """Whether the tab carries a shared record (title plus member list)."""
    return _read_shared(tab_id) is not None


def _is_shared_member(s: dict, tag: str | None,
                      client: str | None = None) -> bool:
    """Whether this exact (client, tag) is on the tab's shared membership list."""
    if not tag:
        return False
    if client is None:
        client = _client_prefix()
    return _shared_member(_read_shared(s["id"]), client, tag)


def _scope_fields(scope) -> dict:
    """The four fields stored in .shared, from either internal or target shape."""
    local = _scope_is_local(scope)
    if not isinstance(scope, dict):
        return {"scope": "local" if local else "host",
                "host_local_id": None,
                "address": None if local else str(scope), "label": None}
    return {"scope": "local" if local else "host",
            "host_local_id": (scope.get("host_local_id")
                              if scope.get("host_local_id") is not None
                              else scope.get("local_id")),
            "address": scope.get("address"), "label": scope.get("label")}


def _shared_join(tab_id: str, tag: str, scope, title: str,
                 client: str | None = None) -> dict | None:
    """Add this identity to the shared record, creating it when the title was the only
    evidence (a Termius reconnect drops per-tab files). The read-modify-write is under
    the claims mutex so two identities joining at once cannot lose each other."""
    if client is None:
        client = _client_prefix()
    fields = _scope_fields(scope)
    now = time.time()
    with _claims_mutex():
        rec = _read_shared(tab_id)
        if rec is None:
            rec = {**fields, "title": title, "members": [], "created": now,
                   "token": OWNER["token"]}
        else:
            # 已有记录的标题是 renameTab 成功时写下的权威值；会话列表的标题可能
            # 比改名慢一拍，不能拿它把记录改回去。
            rec.setdefault("title", title)
        rec.update(fields)
        rec["members"] = [m for m in _shared_members(rec)
                          if not (m.get("client") == client and m.get("tag") == tag)]
        rec["members"].append({"client": client, "tag": tag, "at": now})
        _write_json(_shared_path(tab_id), rec, ".shtmp")
    return rec


def _shared_leave(tab_id: str, tag: str, client: str | None = None) -> None:
    """Drop this identity from the members; remove the file once nobody is left."""
    if client is None:
        client = _client_prefix()
    with _claims_mutex():
        rec = _read_shared(tab_id)
        if rec is None:
            return
        rest = [m for m in _shared_members(rec)
                if not (m.get("client") == client and m.get("tag") == tag)]
        if not rest:
            _shared_path(tab_id).unlink(missing_ok=True)
            return
        rec["members"] = rest
        _write_json(_shared_path(tab_id), rec, ".shtmp")


def _tmux_key_bytes(name: str) -> bytes | None:
    """tmux 的键名转成要发给终端的字节。prefix 必须从 show-options 读，不能假设 C-b。"""
    name = (name or "").strip()
    if name.lower() in ("c-space", "space"):
        return b"\x00"
    m = re.fullmatch(r"C-(.)", name, re.IGNORECASE)
    if m:
        ch = m.group(1)
        if ch.isalpha():
            return bytes([ord(ch.lower()) - 96])
        special = {"@": 0, "[": 27, "\\": 28, "]": 29, "^": 30, "_": 31, "?": 127}
        if ch in special:
            return bytes([special[ch]])
        return None
    if len(name) == 1:
        return name.encode()
    return None


def _tmux_key_text(data: bytes) -> str:
    """把 _tmux_key_bytes 的字节转成能过 json 的字符串。

    `Page.call` 用 json.dumps 拼 CDP 表达式，bytes 过不去（TypeError:
    Object of type bytes is not JSON serializable）。控制字符 \x00-\x1f 在
    latin-1 与 unicode 同码位，解码后原样到达 Termius 的 terminal.input，
    仍然是一个按键。绝不能用 utf-8 解：0x80 以上会抛 UnicodeDecodeError。"""
    return data.decode("latin-1")


def _tmux_parse_prefix(body: list[str]) -> str | None:
    """`tmux show-options -g prefix` 的输出里取键名（例如 C-b）。"""
    for ln in body or []:
        m = re.match(r"prefix\s+(\S+)", ANSI.sub("", ln).strip())
        if m:
            return m.group(1)
    return None


def _tmux_section(lines: list[str], start: str, end: str | None = None) -> list[str]:
    """取 printf 分隔的段落（KCPREFIX / KCWINDOWS 之间的内容）。"""
    out, on = [], False
    for ln in lines or []:
        text = ANSI.sub("", ln).strip()
        if text == start:
            on = True
            continue
        if end is not None and text == end:
            break
        if on and text:
            out.append(text)
    return out


def _tmux_version_tuple(version: str | None) -> tuple[int, int] | None:
    """tmux 版本的数字 (major, minor)；读不出可识别版本号时返回 None。

    数字语义，绝不按字符串比：1.8 < 3.0，而 3.0a / 3.0a-1 / next-3.6 分别归到
    (3,0) / (3,0) / (3,6)。版本行通常是 `tmux 3.3a` 或 `tmux next-3.6`，取整行里
    第一个不属于更长数字串的数字段即可。"""
    if version is None:
        return None
    text = str(version).strip()
    if not text:
        return None
    m = re.search(r"(?<![\d.])(\d+)(?:\.(\d+))?", text)
    if not m:
        return None
    return int(m.group(1)), int(m.group(2) or 0)


def _tmux_host_gate(version: str | None) -> dict:
    """把探测到的 tmux 版本分成「可承载 / 缺失 / 过低 / 无法识别」。

    `version is None` 是 `tmux -V` 不存在（探测脚本写 none）；空串是命令存在但
    没有输出。两者都不可用，但提示必须分开：版本过低要如实报出检测到的版本和
    最低要求，不能伪装成「该主机没有 tmux」。"""
    if version is None or str(version).strip().lower() == "none":
        return {"ok": False, "kind": "missing", "version": None, "parsed": None,
                "note": "该主机没有 tmux；plain 模式照常可用，需要时先征得用户同意再装。"}
    text = str(version).strip()
    if not text:
        return {"ok": False, "kind": "unknown", "version": "", "parsed": None,
                "note": ("tmux -V 没有输出，无法识别 tmux 版本；按不可用处理并回退 "
                         f"plain 模式。承载要求 tmux >= {TMUX_HOST_MIN_VERSION_TEXT}，"
                         "升级后即可使用。")}
    parsed = _tmux_version_tuple(text)
    if parsed is None:
        return {"ok": False, "kind": "unknown", "version": text, "parsed": None,
                "note": (f"检测到 tmux 版本 {text!r}，但无法识别 tmux 版本号；按不可用"
                         f"处理并回退 plain 模式。承载要求 tmux >= "
                         f"{TMUX_HOST_MIN_VERSION_TEXT}，升级后即可使用。")}
    if parsed < TMUX_HOST_MIN_VERSION:
        shown = text if text.lower().startswith("tmux") else f"tmux {text}"
        return {"ok": False, "kind": "old", "version": text, "parsed": parsed,
                "note": (f"检测到 {shown}，低于承载最低版本 "
                         f"{TMUX_HOST_MIN_VERSION_TEXT}；不进入 tmux 模式，按 plain "
                         f"模式回退。请升级到 tmux >= {TMUX_HOST_MIN_VERSION_TEXT}"
                         f"（install_tmux 可自动从源码编译 tmux {TMUX_SRC_VERSION}）；"
                         "升级后即可使用。")}
    return {"ok": True, "kind": "ok", "version": text, "parsed": parsed, "note": ""}


def _tmux_parse_probe(lines: list[str]) -> dict | None:
    for ln in reversed(lines or []):
        ln = ANSI.sub("", ln).strip()
        # 每段用 [^|\s] 而不是 \S：`|` 是非空白字符，贪婪的 \S* 会把后面的
        # `|w=1` 一起吃进 in= 里，wsl 标记于是永远解析成 False。
        m = re.match(r"KCTMUX v=([^|\s]*)\|in=([^|\s]*)(?:\|w=([^|\s]*))?$", ln)
        if not m:
            continue
        version = m.group(1).replace("_", " ").strip()
        if version == "none":
            version = None
        elif version == "empty":
            # 命令存在但 `tmux -V` 没有输出：不可用，但不说成「没有安装」。
            version = ""
        return {"version": version,
                "inside": m.group(2) == "1",
                # An older tab can still answer the two-field line; treat that as
                # "no WSL", which is what it meant when it was asked.
                "wsl": m.group(3) == "1"}
    return None


def _tmux_probe_script() -> str:
    """一行、无引号依赖的探测：tmux 版本、当前 shell 是否已在某个 tmux 里、以及
    tmux 是不是只在 WSL 里。版本里的空格换成下划线，避免命令替换按词拆分；
    `none` 表示没装，`empty` 表示命令在但没有输出。

    Windows 没有原生 tmux，它只在 WSL 里。这个脚本在 Windows 上是由 Git Bash 执行
    的（Termius 的 SSH 默认 shell 常常就是 Git Bash），那里 `tmux -V` 必然是 none；
    只有再问一次 `wsl.exe` 才能看出 tmux 其实可用。`uname -s` 用来确认自己真的在
    Windows 的 POSIX 层（MINGW/MSYS/CYGWIN）而不是 Linux —— 在 Linux 上探测 WSL 既
    没意义，也会在装了 wsl.exe 的机器上问错地方。

    全程不用双引号：这段脚本可能被 cmd 分支用双引号整段包住，里面的双引号会把命令
    截断。判断空值一律写 `x$var = x...`。"""
    return (
        # 先清掉命令 hash 表。同一个 tab shell 里刚跑过 `tmux -V` 时，bash 会把
        # PATH 解析结果缓存下来；安装器把新版装到 /usr/local/bin 之后，裸 `tmux`
        # 仍然命中缓存里的旧路径（/usr/bin/tmux），于是「编译安装成功」被误判成
        # 「安装后版本校验失败」。清缓存是幂等的，`hash` 不是内建时静默跳过。
        "hash -r 2>/dev/null; "
        "v=$( { tmux -V 2>/dev/null || echo none; } | tr ' ' '_' ); "
        "case x$v in x) v=empty ;; esac; w=0; "
        "if [ x$v = xnone ]; then "
        "case $( uname -s 2>/dev/null ) in "
        "MINGW*|MSYS*|CYGWIN*) "
        "v=$( { wsl.exe -e sh -c 'tmux -V 2>/dev/null || echo none' 2>/dev/null"
        " || echo none; } | tr -d '\\r' | tr ' ' '_' ); "
        "case x$v in x) v=empty ;; xnone) v=none ;; *) w=1 ;; esac ;; "
        "esac; fi; "
        # i 而不是 ${TMUX:+1} 直接当参数：不在 tmux 里时它展开为空，未加引号的空
        # 参数会被 shell 整个吞掉，后面的 %s 于是依次左移一格 —— 探测结果就成了
        # in=0|w=，in 读的是 w 的值，w 读空。${i:-0} 保证三段永远都有值。
        "i=${TMUX:+1}; "
        "printf 'KCTMUX v=%s|in=%s|w=%s\\n' ${v:-none} ${i:-0} $w")


def _tmux_host_cmd(shell_kind: str, script: str, wsl: bool = False,
                   script_path: str | None = None) -> str:
    """把一段 POSIX 脚本交给 tab 自己的 shell 执行。Windows 上进 WSL，不装原生 tmux。

    PowerShell 5.1 的原生参数传递会在第一个内嵌双引号处截断：内联的
    `wsl.exe -e sh -c 'case "$hl" in ...'` 到 WSL 手里只剩 `case "`。tmux 的配置脚本
    满是双引号，所以 PowerShell / cmd 下的脚本必须先落盘，命令行里只出现路径
    （`script_path`，WSL 形式的 `/mnt/c/...`）。缺了它内联必然静默丢内容，直接拒绝，
    不猜。

    `wsl` 说的是「tmux 只存在于 WSL 里」，与 shell 种类无关：Termius 用 SSH 连 Windows
    时，默认 shell 往往是 Git Bash —— 那本身是 POSIX，但 `tmux` 不在 Git Bash 里，只在
    WSL 里。Git Bash 的单引号能扛住双引号，所以 posix 分支的契约不变（内联，脚本只用
    单引号）；传了 script_path 时同样只跑路径。"""
    if shell_kind == "powershell":
        if script_path is None:
            raise ValueError(
                "PowerShell 下 tmux 脚本必须落盘后按路径执行；内联会在第一个双引号处"
                "被截断，没有 script_path 就不发命令。")
        return f"wsl.exe -e sh {_ps_quote(script_path)}"
    if shell_kind == "cmd":
        if script_path is None:
            raise ValueError(
                "cmd 下 tmux 脚本必须落盘后按路径执行；内联的双引号会破坏 cmd 的外层"
                "引号，没有 script_path 就不发命令。")
        return f'wsl.exe -e sh "{script_path}"'
    if wsl:
        if script_path is not None:
            return f"wsl.exe -e sh {shlex.quote(script_path)}"
        return f"wsl.exe -e sh -c {shlex.quote(script)}"
    if shell_kind == "fish":
        return f"sh -c {shlex.quote(script)}"
    return script


def _tmux_owner(tag: str | None, temp: bool) -> str:
    if temp or not tag:
        return f"tmp/{OWNER['token'][:8]}"
    return f"{_client_prefix()}/{tag}"


def _tmux_slug(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "-", str(value)).strip("-")[:24] or "x"


def _tmux_work_name(tag: str | None, temp: bool) -> str:
    """工作窗口名：<client-prefix>-<tag>；临时 tab / 无 tag 用 <prefix>-tmp-<token>。

    所有客户端共用同一个 tmux 会话，窗口名里的前缀（dsh / cc / agent）就是窗口的
    来源；tag 进名字后人一眼能看出它属于哪个 agent 会话。临时 tab 没有稳定 tag，
    用进程 token 前 8 位保证同一会话内不重名。"""
    prefix = _client_prefix()
    if temp or not tag:
        return f"{prefix}-tmp-{OWNER['token'][:8]}"
    return f"{prefix}-{_tmux_slug(tag)}"


def _tmux_parse_windows(lines: list[str]) -> list[dict]:
    out = []
    for ln in lines or []:
        parts = ANSI.sub("", ln).strip().split("|", 4)
        if len(parts) < 3:
            continue
        kind = parts[3].strip() if len(parts) >= 4 else ""
        owner = parts[4].strip() if len(parts) >= 5 else ""
        out.append({"id": parts[0].strip(), "index": parts[1].strip(),
                    "name": parts[2].strip(), "kind": kind, "owner": owner})
    return out


def _tmux_parse_panes(lines: list[str]) -> list[dict]:
    out = []
    for ln in lines or []:
        # TMUX_PANE_FMT 现在有 18 个字段（最后四个是 @agent_dash、@agent_dash_ver、
        # @agent_ctrl_borrowed、@agent_dash_paused）；maxsplit 必须等于字段数 - 1，
        # 否则最后一段会被并进前一个字段，paused 永远读不到。
        parts = ANSI.sub("", ln).strip().split("|", 17)
        if len(parts) < 13:
            continue
        try:
            since = float(parts[6] or 0)
        except ValueError:
            since = 0.0
        # @agent_done 一旦置上就说明那条命令的结束标记已经回来过。此时若 @agent_state
        # 还停在 busy，只可能是收尾的那次 set-option 没执行到（进程被重启、tab 掉线）。
        # 以 done 为准判空闲，否则这个 pane 会被永久当成忙，再也不被复用。
        state = parts[5].strip()
        if state == "busy" and parts[12].strip():
            state = "idle"
        out.append({
            "window": parts[0].strip(), "id": parts[1].strip(),
            "index": parts[2].strip(), "cmd": parts[3].strip(),
            "mode": parts[4].strip(), "state": state,
            "since": since, "task": parts[7].strip(),
            "left": int(parts[8] or 0), "top": int(parts[9] or 0),
            "width": int(parts[10] or 0), "height": int(parts[11] or 0),
            "owner": parts[13].strip() if len(parts) >= 14 else "",
            "dash": parts[14].strip() if len(parts) >= 15 else "",
            "dash_ver": parts[15].strip() if len(parts) >= 16 else "",
            "borrowed": parts[16].strip() if len(parts) >= 17 else "",
            # 渲染循环自己退出时置 1（全部子任务完成，pane 交还给 shell）。它是
            # 「循环已停」的权威信号：pane_current_command 在循环刚启动时也可能是
            # shell，靠它判断会重复启动循环。
            "paused": parts[17].strip() if len(parts) >= 18 else "",
        })
    return out


def _tmux_work_windows(windows: list[dict], owner: str) -> list[dict]:
    """本客户端管理的工作窗口：@agent_window=work 且窗口级 @agent_owner 是自己。

    会话是共享的，同一 session 里可能有别的客户端的工作窗口；只按窗口类型筛选会把
    别人的窗口当成自己的。用户手工开的窗口两个标记都没有，永远不碰。"""
    return [w for w in windows
            if w.get("kind") == TMUX_WORK_KIND and w.get("owner") == owner]


def _tmux_next_work_name(windows: list[dict], base: str) -> str:
    """新工作窗口的名字：第 1 个用 base，之后 -2 / -3 顺延。

    按现有窗口的真实名字（不只 work 窗口）避开重名，免得 select-window -t <name>
    一类按名字定位的命令撞到用户窗口。"""
    names = {w.get("name") for w in windows}
    if base not in names:
        return base
    n = 2
    while f"{base}-{n}" in names:
        n += 1
    return f"{base}-{n}"


def _tmux_work_name_matches(name: str, base: str) -> bool:
    """窗口名是否已经是本身份的新格式：base 或 base-<N>（N >= 2）。"""
    if name == base:
        return True
    if not name.startswith(base + "-"):
        return False
    suffix = name[len(base) + 1:]
    return suffix.isdigit() and int(suffix) >= 2


def _tmux_work_renames(windows: list[dict], owner: str, base: str,
                       claimed: str | None = None) -> list[tuple[str, str]]:
    """把本客户端名下、名字还不是新格式的 work 窗口改成新名字。

    新格式是 <client-prefix>-<session_tag> 或它的 -2/-3 顺延。认领到的窗口排在最前，
    优先拿 base；已经符合新格式的名字原样保留（幂等）。分配新名字时避开会话里所有
    其他窗口（包括别的客户端的窗口和用户窗口），所以不会制造重名。

    返回 [(window_id, new_name)]。别的 owner 的窗口、用户窗口只在 taken 里占位，
    永远不会出现在返回值里。"""
    owned = _tmux_work_windows(windows, owner)
    if not owned:
        return []
    owned_ids = {w["id"] for w in owned}
    taken = {w.get("name") for w in windows if w["id"] not in owned_ids}
    # 顺序：认领到的窗口 → 名字已经合法的窗口 → 旧名字的窗口。先让合法名字占位，
    # 旧窗口只能拿剩下的空位，不会把已经符合新格式的窗口挤到别的名字上。
    owned.sort(key=lambda w: (w["id"] != claimed,
                              not _tmux_work_name_matches(
                                  w.get("name") or "", base),
                              int(w.get("index") or 0), w.get("id") or ""))
    assigned: set[str] = set()
    renames: list[tuple[str, str]] = []
    for w in owned:
        name = w.get("name") or ""
        if _tmux_work_name_matches(name, base) \
                and name not in taken and name not in assigned:
            assigned.add(name)
            continue
        candidate, n = base, 2
        while candidate in taken or candidate in assigned:
            candidate = f"{base}-{n}"
            n += 1
        renames.append((w["id"], candidate))
        assigned.add(candidate)
    return renames


def _tmux_task_panes(mine: list[dict]) -> list[dict]:
    """窗口里的任务 pane：dashboard / 控制 pane / 用户 pane 都不算任务槽。

    dashboard 跑着渲染循环，控制 pane 属于降级路径，用户手开的 pane 没有 @agent_state
    —— 它们都不能被当成“空闲可派活”的任务格。"""
    return [p for p in mine
            if p["state"] not in ("", TMUX_DASHBOARD_STATE, TMUX_CONTROL_STATE)]


def _tmux_plan_pane(windows: list[dict], panes: list[dict], owner: str) -> dict:
    """pane 分配顺序：复用空闲 → 左右 → 右侧上下 → 左侧上下 → 满 3 格开新窗口。

    纯函数，便于单测。panes 里 state=idle、前台是 shell、不在 copy-mode 且
    pane 级 @agent_owner 是自己的才算空闲；state 为空的 pane 不是本服务器创建的，
    不碰。别的客户端在共享会话里的窗口和 pane 一律不进候选。控制 pane（降级路径
    才有）的 state 是 control，dashboard 的 state 是 dashboard，天然进不了复用列表。
    只有一个工作窗口持有 dashboard；其余窗口的 pane 全是任务 pane。每个窗口最多
    3 个任务 pane（TMUX_TASK_PANES），满了就开新窗口。新窗口的名字由调用方用
    _tmux_next_work_name 生成。"""
    work = _tmux_work_windows(windows, owner)
    work_ids = {w["id"] for w in work}
    idle = sorted((p for p in panes
                   if p["state"] == "idle" and p.get("owner") == owner
                   and p["cmd"] in TMUX_SHELLS and p["mode"] == "0"
                   and p["window"] in work_ids),
                  key=lambda p: (p["since"] or 0, p["id"]))
    if idle:
        p = idle[0]
        return {"action": "reuse", "pane": p["id"], "window": p["window"]}
    writable = []
    for w in work:
        mine = [p for p in panes if p["window"] == w["id"]]
        if any(p.get("owner") not in ("", owner) and p.get("state") for p in mine):
            continue                    # 别的客户端的 pane 混进来了：整窗不碰
        if not mine or any(p["state"] == "" for p in mine):
            continue                    # 用户手工开的 pane：不往里塞，也不拆它
        if len(_tmux_task_panes(mine)) < TMUX_TASK_PANES:
            writable.append((w, mine))
    if not writable:
        return {"action": "new-window"}
    # 优先把已有窗口填满（2×2 顺序），再考虑下一个窗口。
    w, mine = sorted(writable, key=lambda item: (-len(item[1]),
                                                 int(item[0].get("index") or 0)))[0]
    if len(mine) == 1:
        # 第一次拆：从唯一的 pane 往右分，原 pane 留在左上。
        target, direction = mine[0]["id"], "-h"
    elif len(mine) == 2:
        # 右侧那一格（left 最大 = 第一个任务 pane），上下拆
        target, direction = sorted(mine, key=lambda p: (p["left"], p["top"]))[-1]["id"], "-v"
    else:
        # 左侧那一格（left 最小），上下拆
        target, direction = sorted(mine, key=lambda p: (p["left"], p["top"]))[0]["id"], "-v"
    return {"action": "split", "window": w["id"], "target": target,
            "dir": direction}


def _tmux_reclaim_plan(windows: list[dict], panes: list[dict], now: float,
                       ttl: float, control_window: str | None = None,
                       *, owner: str) -> dict:
    """该销毁哪些 pane / 哪些工作窗口（只限本客户端 owner 的）。

    返回 {"panes": [...], "windows": [...]}。规则：
      - 空闲超过 TTL 的 pane 回收；busy、copy-mode、用户手工开的 pane 一律不碰。
      - 别的客户端 owner 的 pane / 窗口一律不在候选里 —— 会话是共享的。
      - 同窗口超过 3 个任务 pane 时多出来的空闲 pane 也回收；dashboard 与降级路径的
        control pane 不算任务 pane，永远不会被回收。
      - 第 2+ 工作窗里任务 pane 全被回收（或本来就没有任务 pane）时，只关窗口。
      - 第 1 工作窗是任务池的锚点，永不关闭；它的 pane 全在回收名单里时也留一格，
        否则清空窗口会让 tmux 关窗（唯一窗口时连会话一起消失）。dashboard 本身就让
        窗口非空，所以有 dashboard 时不需要保留空闲任务格。
    控制 pane 的 state 是 control，不是 idle，天然进不了回收列表；下面再显式断言一次，
    防止以后改过滤条件时误杀。控制窗是独立窗口（@agent_window=control），不参与
    这里的窗口回收。"""
    work = _tmux_work_windows(windows, owner)
    if not work:
        return {"panes": [], "windows": []}
    work_ids = {w["id"] for w in work}
    # control_window 只在老状态里可能指向工作窗口；新状态里它是独立控制窗，不在
    # work_ids 中，于是退回索引最小的工作窗口。
    primary = control_window if control_window in work_ids else None
    if primary is None:
        primary = min(work, key=lambda w: int(w.get("index") or 0))["id"]
    control_ids = {p["id"] for p in panes if p["state"] == TMUX_CONTROL_STATE}
    dash_ids = {p["id"] for p in panes if p["state"] == TMUX_DASHBOARD_STATE}
    idle = [p for p in panes
            if p["window"] in work_ids and p.get("owner") == owner
            and p["state"] == "idle"
            and p["cmd"] in TMUX_SHELLS and p["mode"] == "0"]
    assert not (control_ids & {p["id"] for p in idle})
    assert not (dash_ids & {p["id"] for p in idle})
    kill: list[str] = []
    for p in sorted(idle, key=lambda p: (p["since"] or 0, p["id"])):
        if now - (p["since"] or 0) > ttl:
            kill.append(p["id"])
    for w in work:
        mine = [p for p in panes if p["window"] == w["id"]]
        excess = len(_tmux_task_panes(mine)) - TMUX_TASK_PANES
        if excess <= 0:
            continue
        spare = sorted((p for p in mine
                        if p.get("owner") == owner
                        and p["state"] == "idle" and p["cmd"] in TMUX_SHELLS
                        and p["mode"] == "0"),
                       key=lambda p: (p["since"] or 0, p["id"]))
        for p in spare[:excess]:
            if p["id"] not in kill:
                kill.append(p["id"])
    # 非主工作窗：任务 pane 全部都在回收名单里（或根本没有任务 pane）就整窗关掉。
    # 用户手工开的 pane（state=""）和 busy pane 会让窗口保留，绝不误伤。
    kill_set = set(kill)
    # 主工作窗至少要留一格：把它清空会让 tmux 关掉这个窗口，若它是唯一窗口还会
    # 杀掉整个会话，tab 仍 attach 着就再也发不了编排命令。保留最近闲置的一格当锚点。
    primary_panes = [p for p in panes if p["window"] == primary]
    if primary_panes and all(p["id"] in kill_set for p in primary_panes):
        keep = max(primary_panes, key=lambda p: (p["since"] or 0, p["id"]))
        kill.remove(keep["id"])
        kill_set.discard(keep["id"])
    close = []
    for w in work:
        if w["id"] == primary:
            continue
        tasks = [p for p in panes
                 if p["window"] == w["id"] and p["id"] not in control_ids
                 and p["id"] not in dash_ids]
        if any(p.get("owner") != owner for p in tasks):
            continue                    # 用户 / 别的客户端的 pane：整窗保留
        if all(p["id"] in kill_set for p in tasks):
            close.append(w["id"])
    close_set = set(close)
    if close_set:
        window_of = {p["id"]: p["window"] for p in panes}
        kill = [pid for pid in kill if window_of.get(pid) not in close_set]
    return {"panes": kill, "windows": close}


# ---------- dashboard pane ----------------------------------------------------
# Each work window keeps its first pane as a dashboard: a long-lived shell loop that
# clears the pane and cats a state file once per second. `progress` only rewrites that
# file, so updating it never types into a pane and never disturbs a running task.
#
# The file lives next to the other per-tab state files on a local host. For a remote
# host (or tmux inside WSL) it has to live on the tmux host instead, so a fixed /tmp
# path is used there and written through the out-of-band channel. The tab id is part of
# the name: a Termius reconnect mints a new id, the expected path changes, and the live
# snapshot then restarts the loop against the new file (which is exactly the
# orphan-recovery behaviour the shared tab already has).

PROGRESS_ICONS = {"done": "✅", "doing": "▶", "todo": "⬜"}
PROGRESS_STATUSES = ("done", "doing", "todo")
PROGRESS_BY_ICON = {icon: status for status, icon in PROGRESS_ICONS.items()}
DOING_PREFIX = "正在做: "
DOING_STEP_RE = re.compile(r"^\s+\d+\.\s+([✅▶⬜])\s")
TASK_ROW_RE = re.compile(r"^(\s+)\d+\.\s+([✅▶⬜])\s")
FOLDED_TASKS_RE = re.compile(r"^  … 另有 (\d+) 个已完成子任务（见最近记录）$")

# A finished panel carries this marker on its own line. The render loop prints the file
# with that line filtered out and then *stops*, which hands the pane back to the shell:
# the human can type in it again, and nothing keeps redrawing. `progress` clears the
# marker by rewriting the file, and restarts the loop when the pane is back at a prompt.
DASH_END_MARK = "@@END@@"
# `stop_dashboards` writes this marker into the state file. The loop treats it like the
# end marker (prints the panel once without the marker, sets @agent_dash_paused, exits)
# but says the panel was stopped explicitly instead of "every subtask is done". The next
# `progress` overwrites the file without it and the loop resumes as usual.
DASH_STOP_MARK = "@@STOP@@"


# ---------- DSH todo 同源 ----------------------------------------------------
# DSH 插件监听 todo_write 后把整表原子写成 dsh-todo-<tag>.json；server 只读，
# 不订阅、不轮询。目录由插件在 spawn 时用 TERMIUS_TODO_DIR 指定；CC 插件不设置
# 这个变量，于是落到 LOCK_DIR/dsh-todo，而那里永远没人写，行为保持不变。
DSH_TODO_TTL = 6 * 3600
DSH_TODO_MAX_BYTES = 256 * 1024
DSH_TODO_MAX_ITEMS = 40
DSH_TODO_STATUS = {"completed": "done", "in_progress": "doing", "pending": "todo"}


def _dsh_todo_dir() -> Path:
    """DSH todo 目录；插件没设置 TERMIUS_TODO_DIR 时用 LOCK_DIR 下的默认位置。"""
    value = os.environ.get("TERMIUS_TODO_DIR") or str(LOCK_DIR / "dsh-todo")
    return Path(value)


def _dsh_todo_path(tag: str) -> Path:
    """`dsh-todo-<tag>.json`。tag 在调用方已经过 _sanitize_session_tag，不含路径分隔符。"""
    return _dsh_todo_dir() / f"dsh-todo-{tag}.json"


def _dsh_age_label(updated_at: float, now: float) -> str:
    """面板上的新鲜度：刚刚 / N 分钟前 / N 小时前（TTL 最多 6 小时）。"""
    age = max(0, int(now - updated_at))
    if age < 60:
        return "刚刚"
    if age < 3600:
        return f"{age // 60} 分钟前"
    return f"{age // 3600} 小时前"


def _read_dsh_todos(tag: str,
                    now: float | None = None) -> tuple[list[dict] | None, str]:
    """(tasks, 来源标签或诊断)。读不到可用文件时 tasks 为 None。

    第二项在「没有文件 / 已过期」时是空串（保持现状，不刷屏）；文件存在但损坏、
    过大、字段缺失时是一句「DSH todo 文件无法解析」，由 progress 决定是否回显。
    过期只视为无效，绝不删除文件。"""
    if not tag:
        return None, ""
    path = _dsh_todo_path(tag)
    try:
        if not path.is_file():
            return None, ""
        if path.stat().st_size > DSH_TODO_MAX_BYTES:
            return None, "DSH todo 文件无法解析"
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return None, ""
    try:
        data = json.loads(raw)
    except ValueError:
        return None, "DSH todo 文件无法解析"
    if not isinstance(data, dict):
        return None, "DSH todo 文件无法解析"
    todos = data.get("todos")
    updated_at = data.get("updatedAt")
    if not isinstance(todos, list) or not todos \
            or len(todos) > DSH_TODO_MAX_ITEMS \
            or not isinstance(updated_at, (int, float)) \
            or isinstance(updated_at, bool):
        return None, "DSH todo 文件无法解析"
    now = time.time() if now is None else now
    updated_s = float(updated_at) / 1000.0
    if now - updated_s > DSH_TODO_TTL:
        return None, ""                     # 过期等同没有；由写方覆盖，不在这里删
    tasks: list[dict] = []
    for item in todos:
        if not isinstance(item, dict):
            return None, "DSH todo 文件无法解析"
        content = item.get("content")
        status = item.get("status")
        if not isinstance(content, str) or not content.strip() \
                or status not in DSH_TODO_STATUS:
            return None, "DSH todo 文件无法解析"
        tasks.append({"title": _progress_text(content, 200),
                      "status": DSH_TODO_STATUS[status],
                      "summary": "", "steps": []})
    return tasks, f"DSH todo · {_dsh_age_label(updated_s, now)}"


def _disp_width(text: str) -> int:
    """Terminal display width: East Asian wide/fullwidth chars count as 2, combining
    marks and format chars as 0. `len()` would misalign every Chinese line."""
    width = 0
    for ch in text or "":
        category = unicodedata.category(ch)
        if category in ("Mn", "Me", "Cf") or unicodedata.combining(ch):
            continue
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return width


def _pad_display(text: str, column: int) -> str:
    return text + " " * max(0, column - _disp_width(text))


def _truncate_display(text: str, width: int) -> str:
    if _disp_width(text) <= width:
        return text
    out, used = "", 0
    for ch in text:
        cw = _disp_width(ch)
        if used + cw > max(0, width - 1):
            break
        out += ch
        used += cw
    return out + "…"


def _wrap_display(text: str, width: int, subsequent_indent: str = "") -> list[str]:
    """Wrap by display width, preferring spaces but hard-splitting a long token
    (Chinese text has no spaces, so that path is the normal one).

    `subsequent_indent` applies from the second line of THIS call onward; the first
    line is already laid out by the caller (a step's number/icon prefix, for example)
    and must not be indented twice."""
    width = max(1, int(width))
    indent_w = _disp_width(subsequent_indent)
    lines: list[str] = []
    first_line = True

    def room() -> int:
        return width if first_line else max(1, width - indent_w)

    for raw in str(text).split("\n"):
        cur, cur_w = "", 0

        def flush() -> None:
            nonlocal cur, cur_w, first_line
            prefix = "" if first_line else subsequent_indent
            lines.append(prefix + cur.rstrip())
            cur, cur_w = "", 0
            first_line = False

        for token in re.findall(r"\s+|\S+", raw):
            if token.isspace():
                if cur and cur_w < room():
                    cur += " "
                    cur_w += 1
                continue
            tw = _disp_width(token)
            if cur and cur_w + tw > room():
                flush()
            if tw <= room():
                cur += token
                cur_w += tw
                continue
            for ch in token:
                cw = _disp_width(ch)
                if cur and cur_w + cw > room():
                    flush()
                cur += ch
                cur_w += cw
        if cur:
            flush()
    return lines or [""]


def _progress_text(value: str | None, limit: int = 400) -> str:
    """One-line, length-capped progress text. Newlines would break the per-step layout,
    and other control characters would either break the shell write or the terminal."""
    text = re.sub(r"[\x00-\x1f\x7f]", " ", str(value or ""))
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def _progress_steps(steps) -> list[dict]:
    """Normalise the tool's steps argument. A JSON string is accepted because some
    clients pass arrays through unchanged and others flatten them."""
    if steps is None:
        return []
    if isinstance(steps, str):
        try:
            steps = json.loads(steps)
        except ValueError:
            raise ValueError("steps 必须是数组；无法解析成 JSON")
    if not isinstance(steps, (list, tuple)):
        raise ValueError("steps 必须是数组，每项含 text/status/note")
    out = []
    for item in list(steps)[:50]:
        if isinstance(item, str):
            item = {"text": item}
        if not isinstance(item, dict):
            raise ValueError("steps 的每一项必须是对象或字符串")
        text = _progress_text(item.get("text"))
        if not text:
            continue
        status = str(item.get("status") or "todo").strip().lower()
        if status not in PROGRESS_STATUSES:
            status = "todo"
        out.append({"text": text, "status": status,
                    "note": _progress_text(item.get("note"), 300)})
    return out


def _progress_activity(activity) -> list[str]:
    """Normalise the preliminary panel's action feed: one short line per action.

    A plain string is one line (agents often pass a sentence); a JSON array string is
    parsed. This is deliberately independent of `steps`: it describes what the agent
    is doing before a task list exists."""
    if activity is None:
        return []
    if isinstance(activity, str):
        text = activity.strip()
        if text.startswith("["):
            try:
                activity = json.loads(text)
            except ValueError:
                activity = [text]
        else:
            activity = [text]
    if not isinstance(activity, (list, tuple)):
        raise ValueError("activity 必须是字符串数组")
    out = []
    for item in list(activity)[:20]:
        if isinstance(item, dict):
            item = item.get("text")
        text = _progress_text(item, 300)
        if text:
            out.append(text)
    return out


def _progress_tasks(tasks) -> list[dict]:
    """Normalise the tool's `tasks` argument into the panel's task list.

    One entry per subtask: `{"title", "status": done|doing|todo, "summary", "steps"}`.
    `summary` is the one-line takeaway of a finished subtask (its steps are dropped
    once it is done, which is what keeps the panel short); `steps` is only rendered
    while the subtask is `doing`, so unfinished work shows its detail and finished
    work shows its result."""
    if tasks is None:
        return []
    if isinstance(tasks, str):
        try:
            tasks = json.loads(tasks)
        except ValueError:
            raise ValueError("tasks 必须是数组；无法解析成 JSON")
    if not isinstance(tasks, (list, tuple)):
        raise ValueError("tasks 必须是数组，每项含 title/status/summary/steps")
    out = []
    for item in list(tasks)[:40]:
        if isinstance(item, str):
            item = {"title": item}
        if not isinstance(item, dict):
            raise ValueError("tasks 的每一项必须是对象或字符串")
        title = _progress_text(item.get("title"), 200)
        if not title:
            continue
        status = str(item.get("status") or "todo").strip().lower()
        if status not in PROGRESS_STATUSES:
            status = "todo"
        out.append({"title": title, "status": status,
                    "summary": _progress_text(item.get("summary"), 300),
                    "steps": _progress_steps(item.get("steps"))})
    return out


def _task_lines(index: int, task: dict, width: int, number_w: int,
                icon_w: int, note_col: int) -> list[str]:
    """One subtask block: the numbered task row, its one-line summary when done, and
    the numbered steps while it is still `doing`.

    The indent is applied *after* wrapping in every branch: `_wrap_display` strips
    leading whitespace, so an indent built into its input silently disappears."""
    icon = PROGRESS_ICONS[task["status"]]
    marker = f"{index:>{number_w}}. {icon}"
    marker += " " * max(0, icon_w + 1 - _disp_width(icon))
    # A right-aligned index carries zero-padding (" 1." beside "10."); that padding is
    # moved into the indent because _wrap_display would eat it.
    right = marker.lstrip()
    indent = "  " + " " * (_disp_width(marker) - _disp_width(right))
    indent_w = _disp_width(indent)
    prefix = indent + right
    body = prefix + task["title"]
    wrapped = [indent + line for line in _wrap_display(
        right + task["title"], max(1, width - indent_w),
        " " * _disp_width(right))]

    summary = task.get("summary") or ""
    if task["status"] == "done" and summary:
        text = "要点: " + summary
        if len(wrapped) == 1 and _disp_width(body) < note_col \
                and note_col + _disp_width(text) <= width:
            wrapped[0] = _pad_display(body, note_col) + text
        else:
            wrapped.extend(indent + line for line in _wrap_display(
                "↳ " + text, max(1, width - indent_w), "  "))
    elif task["status"] != "doing":
        # todo / blocked: title only. Steps of a task that is not running yet would be
        # noise; they appear the moment the task turns `doing`.
        pass

    if task["status"] == "doing" and task["steps"]:
        steps = task["steps"]
        step_no_w = len(str(len(steps)))
        step_indent = " " * _disp_width(prefix)
        step_room = max(8, width - _disp_width(step_indent))
        for si, step in enumerate(steps, 1):
            sicon = PROGRESS_ICONS[step["status"]]
            smarker = f"{si:>{step_no_w}}. {sicon}"
            smarker += " " * max(0, icon_w + 1 - _disp_width(sicon))
            sright = smarker.lstrip()
            sindent = " " * (_disp_width(smarker) - _disp_width(sright))
            sbody = step_indent + sindent + sright + step["text"]
            slines = [step_indent + sindent + line for line in _wrap_display(
                sright + step["text"], step_room, " " * _disp_width(sright))]
            note_text = ("备注: " + step["note"]) if step.get("note") else ""
            if note_text and len(slines) == 1 \
                    and _disp_width(sbody) < note_col \
                    and note_col + _disp_width(note_text) <= width:
                slines[0] = _pad_display(sbody, note_col) + note_text
            elif note_text:
                nindent = " " * _disp_width(sbody[:len(sbody) - len(step["text"])])
                slines.extend(nindent + line for line in _wrap_display(
                    "↳ " + note_text,
                    max(8, width - _disp_width(nindent)), "  "))
            wrapped.extend(slines)
    return wrapped


def _doing_section_lines(title: str, steps: list[dict], width: int) -> list[str]:
    """The `正在做:` paragraph: a titled block of numbered, icon-led steps.

    The step marker mirrors `_task_lines` exactly (right-aligned number, padded icon,
    indented wrap and `↳` note continuation), so a section step looks like a subtask
    step."""
    width = max(1, int(width))
    out = _wrap_display(DOING_PREFIX + _progress_text(title, 300), width,
                        subsequent_indent="  ")
    if not steps:
        return out
    number_w = len(str(len(steps)))
    icon_w = max(_disp_width(v) for v in PROGRESS_ICONS.values())
    note_col = min(width, max(24, width // 2))
    for index, step in enumerate(steps, 1):
        icon = PROGRESS_ICONS[step["status"]]
        marker = f"{index:>{number_w}}. {icon}"
        marker += " " * max(0, icon_w + 1 - _disp_width(icon))
        right = marker.lstrip()
        indent = "  " + " " * (_disp_width(marker) - _disp_width(right))
        indent_w = _disp_width(indent)
        body = indent + right + step["text"]
        wrapped = [indent + line for line in _wrap_display(
            right + step["text"], max(1, width - indent_w),
            " " * _disp_width(right))]
        note_text = ("备注: " + step["note"]) if step.get("note") else ""
        if note_text and len(wrapped) == 1 \
                and _disp_width(body) < note_col \
                and note_col + _disp_width(note_text) <= width:
            wrapped[0] = _pad_display(body, note_col) + note_text
        elif note_text:
            nindent = " " * _disp_width(body[:len(body) - len(step["text"])])
            wrapped.extend(nindent + line for line in _wrap_display(
                "↳ " + note_text,
                max(8, width - _disp_width(nindent)), "  "))
        out.extend(wrapped)
    return out


def _short_form_finished(steps: list[dict]) -> bool:
    """True only when the short form carries steps and every one is done. A title with
    no steps is still running work and stays visible."""
    return bool(steps) and all(step["status"] == "done" for step in steps)


def _doing_entry(text: str) -> dict | None:
    """The first `正在做:` paragraph in a rendered panel.

    Returns `{"title", "finished", "lines"}`; `lines` is the raw block so an automatic
    refresh can carry it verbatim. The block ends at the first line that is neither
    blank nor indented — the footer (`最近:` / `更新:`) is never indented."""
    lines = (text or "").replace("\r\n", "\n").splitlines()
    for index, line in enumerate(lines):
        if not line.startswith(DOING_PREFIX):
            continue
        end = index + 1
        while end < len(lines) and (not lines[end].strip()
                                    or lines[end][:1].isspace()):
            end += 1
        block = lines[index:end]
        statuses = []
        for ln in block[1:]:
            m = DOING_STEP_RE.match(ln)
            if m:
                statuses.append(PROGRESS_BY_ICON[m.group(1)])
        return {"title": line[len(DOING_PREFIX):].strip(),
                "finished": bool(statuses)
                            and all(status == "done" for status in statuses),
                "lines": block}
    return None


def _strip_doing_sections(lines: list[str]) -> list[str]:
    out: list[str] = []
    index = 0
    while index < len(lines):
        if lines[index].startswith(DOING_PREFIX):
            index += 1
            while index < len(lines) and (not lines[index].strip()
                                          or lines[index][:1].isspace()):
                index += 1
            continue
        out.append(lines[index])
        index += 1
    return out


def _dashboard_strip_doing(text: str) -> str:
    lines = (text or "").replace("\r\n", "\n").split("\n")
    return "\n".join(_strip_doing_sections(lines))


def _dashboard_body_footer(text: str) -> tuple[list[str], list[str]] | None:
    """Split a rendered panel into (body, footer) at the `最近:`/`更新:` boundary.

    The same walk as `_dashboard_patch_footer`: every wrapped note line is non-indented
    and every task/step line is indented, so the first indented line above the footer is
    where the body ends. A `正在做:` header also ends the walk — a section with no steps
    has no indented line under it."""
    lines = [line.rstrip() for line in (text or "").replace("\r\n", "\n").split("\n")]
    while lines and not lines[-1]:
        lines.pop()
    if len(lines) < 2 or not lines[-1].startswith("更新: "):
        return None
    index = len(lines) - 1
    while index > 0 and lines[index - 1].strip() \
            and not lines[index - 1][0].isspace() \
            and not lines[index - 1].startswith(DOING_PREFIX):
        index -= 1
    if index <= 0:
        return None
    return lines[:index], lines[index:]


def _dashboard_footer(note: str | None, width: int,
                      updated: str | None = None) -> list[str]:
    tail: list[str] = []
    if note:
        tail.extend(_wrap_display("最近: " + _progress_text(note, 300), width))
    tail.append("更新: " + (updated or time.strftime("%Y-%m-%d %H:%M:%S")))
    return tail


def _task_section_end(lines: list[str], header: int) -> int:
    """First line after the `子任务…` header that is not part of its body.

    The subtask body is entirely indented; a `正在做:` header (and the footer) is not,
    so the section must stop there — otherwise folding could swallow the new section."""
    for index in range(header + 1, len(lines)):
        if lines[index].startswith(DOING_PREFIX) \
                or (lines[index].strip() and not lines[index][0].isspace()):
            return index
    return len(lines)


def _task_rows(lines: list[str], header: int) -> list[tuple[int, str]]:
    """(line index, icon) for every subtask row after `子任务…`.

    Step rows use the same `N. icon` shape but are indented deeper; the shallowest
    indentation inside the subtask body is the subtask level."""
    rows: list[tuple[int, int, str]] = []
    for index in range(header + 1, _task_section_end(lines, header)):
        m = TASK_ROW_RE.match(lines[index])
        if m:
            rows.append((index, _disp_width(m.group(1)), m.group(2)))
    if not rows:
        return []
    task_indent = min(indent for _, indent, _ in rows)
    return [(index, icon) for index, indent, icon in rows if indent == task_indent]


def _fold_done_task_blocks(lines: list[str], budget: int) -> list[str]:
    """Fold finished subtask blocks until the body fits, never touching a `正在做:` block.

    The dashboard state file is rendered text, so a short-form update that keeps an
    existing task list has to fold at the text level. Done blocks go first — the running
    ones and the new section always win — the same rule `_dashboard_render` uses."""
    lines = list(lines)
    header = next((i for i, line in enumerate(lines)
                   if line.startswith("子任务")), None)
    if header is None:
        return lines
    folded = 0
    note_at = None
    for i in range(header + 1, len(lines)):
        m = FOLDED_TASKS_RE.match(lines[i])
        if m:
            folded = int(m.group(1))
            note_at = i
            break
    while len(lines) > budget:
        section_end = _task_section_end(lines, header)
        rows = _task_rows(lines, header)
        done_icon = PROGRESS_ICONS["done"]
        victim = next(((i, icon) for i, icon in rows if icon == done_icon), None)
        if victim is None:
            break
        start = victim[0]
        end = next((i for i, _ in rows if i > start), section_end)
        del lines[start:end]
        folded += 1
        line = f"  … 另有 {folded} 个已完成子任务（见最近记录）"
        if note_at is None:
            note_at = header + 1
            lines.insert(note_at, line)
        else:
            lines[note_at] = line
    return lines


def _dashboard_patch_doing(text: str, block: list[str], *, width: int = 80,
                           height: int | None = None, note: str | None = None,
                           updated: str | None = None) -> str | None:
    """Keep an existing panel's body verbatim and put `block` (a `正在做:` section, or
    nothing) in front of a freshly rendered footer.

    Every old section is removed first, so repeated short forms replace instead of
    stacking. `block=[]` is how an all-done short form deletes the section without
    touching the goal or the task list. Returns None when `text` is not a panel."""
    body_only = _dashboard_body_footer(text)
    if body_only is None:
        return None
    body, _footer = body_only
    body = _strip_doing_sections(body)
    tail = _dashboard_footer(note, width, updated)
    lines = body + list(block)
    if height:
        lines = _fold_done_task_blocks(lines, max(6, int(height) - len(tail) - 1))
    return "\n".join(line.rstrip() for line in lines + tail).rstrip() + "\n"


def _short_form_panel(existing: str | None, title: str, steps: list[dict],
                      goal: str | None, note: str | None, *, width: int,
                      height: int, who: str) -> str:
    """The short form (`title` + `steps`) against whatever panel is already on screen.

    A live panel that has a goal or a subtask list is patched: its body is kept exactly
    as rendered and the `正在做:` section is added at the end of the body (or removed
    when every step is done). A panel already finished by the previous round
    (`DASH_END_MARK`) starts a new round and falls back to the historical single-task
    render; so does the first call, when no usable panel exists."""
    block = [] if _short_form_finished(steps) else \
        _doing_section_lines(title, steps, width)
    old_round = False
    if existing:
        old_round = any(line in (DASH_END_MARK, DASH_STOP_MARK)
                        for line in existing.splitlines())
        if not old_round:
            goal_in_panel = _dashboard_goal_text(existing)
            if _dashboard_task_source(existing) is not None:
                patched = _dashboard_patch_doing(
                    existing, block, width=width, height=height, note=note)
                if patched is not None:
                    return patched
            elif goal_in_panel or goal:
                return _dashboard_render(
                    goal or goal_in_panel, [], note, width=width, height=height,
                    who=who, doing=block or None)
    # Historical form: the short form is one doing subtask, never a recovered goal.
    keep_goal = goal or (None if old_round or not existing
                         else _dashboard_goal_text(existing))
    return _dashboard_render(
        keep_goal,
        [{"title": title, "status": "doing", "summary": "", "steps": steps}],
        note, width=width, height=height, who=who)


def _dashboard_render_prep(goal: str | None, stage: str, activity: list[str],
                           note: str | None, *, width: int, updated: str,
                           who: str, height: int | None,
                           doing: list[str] | None = None) -> str:
    """The preliminary panel: what the agent is doing before a task list exists.

    There is deliberately no `子任务:` section and no DASH_END_MARK: the job is not
    decomposed yet, so "every subtask is done" cannot be true. The last line says the
    task list is still being prepared. `height` folds the *oldest* actions first; the
    goal, stage, the `正在做:` section and footer are never folded."""
    width = max(1, int(width))
    activity = list(activity)
    doing_block = list(doing) if doing else []
    head = [_truncate_display("任务总览" + (f" · {who}" if who else ""), width)]
    head.append("-" * max(1, min(width, _disp_width(head[0]))))
    if goal:
        head.extend(_wrap_display("总目标: " + _progress_text(goal, 300), width))
    head.extend(_wrap_display("阶段: " + _progress_text(stage, 300), width))

    def activity_body(items: list[str], folded: int = 0) -> list[str]:
        if not items and not folded:
            return []
        block = ["进行中:"]
        if folded:
            block.append(f"  … 另有 {folded} 条更早动作")
        number_w = len(str(folded + len(items)))
        for index, text in enumerate(items, folded + 1):
            marker = f"{index:>{number_w}}. "
            wrapped = _wrap_display(marker + text, max(1, width - 2),
                                    " " * _disp_width(marker))
            block.extend("  " + line for line in wrapped)
        return block

    body = activity_body(activity)
    tail: list[str] = []
    if note:
        tail.extend(_wrap_display("最近: " + _progress_text(note, 300), width))
    tail.append("更新: " + updated)
    tail.append("任务清单尚未生成，正在梳理中…")

    if height:
        budget = max(6, int(height) - len(head) - len(tail)
                     - len(doing_block) - 1)
        folded = 0
        while activity and len(body) > budget:
            activity = activity[1:]
            folded += 1
            body = activity_body(activity, folded)

    lines = head + body + doing_block + tail
    return "\n".join(line.rstrip() for line in lines).rstrip() + "\n"


def _dashboard_task_source(text: str) -> str | None:
    """现有面板的子任务来源：'dsh' / 'manual' / None（还没有子任务段）。

    `子任务: (等待 progress 更新…)` 是「还没有清单」的占位，不是 manual 清单；
    把它当成 manual 会让有 DSH todo 时的自动刷新拒绝填表。"""
    for line in (text or "").splitlines():
        if "DSH todo" in line and line.startswith("子任务"):
            return "dsh"
        if line == "子任务:":
            return "manual"
    return None


def _dashboard_goal_text(text: str) -> str | None:
    """从已渲染面板里取回「总目标」第一行；取不到返回 None。

    渲染后的文本没有结构化 goal，自动刷新重建子任务段时只能从这里回收。长目标被
    换行时只保留第一行——这是渲染文本能提供的全部信息。"""
    prefix = "总目标: "
    for line in (text or "").splitlines():
        if line.startswith(prefix):
            return line[len(prefix):].strip() or None
    return None


def _dashboard_render(goal: str | None, tasks: list[dict], note: str | None, *,
                      width: int = 80, updated: str | None = None,
                      who: str = "", height: int | None = None,
                      stage: str | None = None,
                      activity: list[str] | None = None,
                      source: str = "",
                      doing: list[str] | None = None) -> str:
    """Render the human-readable panel: the overall goal, the subtask list (done ones
    collapsed to a one-line takeaway), the steps of whatever is running, and one recent
    note.

    `doing` is an already-rendered `正在做:` section (see `_doing_section_lines`) placed
    after the subtask list — or after the goal when there is no list — and before the
    footer. It is never folded, and an unfinished one prevents DASH_END_MARK even when
    every subtask is done: the panel must not hand the pane back while work is visible.

    `source` labels where the subtasks came from, e.g. `DSH todo · 3 分钟前`; it is
    rendered as `子任务 (DSH todo · 3 分钟前)`. The manual path leaves it empty and
    keeps the historical exact `子任务:` line (existing tests and the footer-only
    patch path depend on it).

    With no tasks but a `stage` (or `activity`), the preliminary panel is rendered
    instead: goal, current stage, action feed and a "task list not ready" footer. It
    has no `子任务:` section and never carries DASH_END_MARK. A non-empty `tasks` list
    cancels that content entirely — stage/activity are not carried into the task panel.

    Everything is measured with _disp_width and wrapped to `width`, so a narrow pane
    never overflows. When `height` is known the panel is capped to it by folding the
    *earliest finished* subtasks first — the running ones, their steps and the `doing`
    section always win.

    A panel whose subtasks are all done gets `DASH_END_MARK` appended: the render loop
    prints without it and then exits, returning the pane to the shell."""
    width = max(1, int(width))
    updated = updated or time.strftime("%Y-%m-%d %H:%M:%S")
    doing_block = list(doing) if doing else []
    head = [_truncate_display("任务总览" + (f" · {who}" if who else ""), width)]
    head.append("-" * max(1, min(width, _disp_width(head[0]))))
    if goal:
        head.extend(_wrap_display("总目标: " + _progress_text(goal, 300), width))
    if not tasks:
        stage_text = _progress_text(stage, 300)
        actions = _progress_activity(activity)
        if stage_text or actions:
            return _dashboard_render_prep(
                goal, stage_text or "正在梳理任务", actions, note,
                width=width, updated=updated, who=who, height=height,
                doing=doing_block)
        tail: list[str] = []
        if note:
            tail.extend(_wrap_display("最近: " + _progress_text(note, 300), width))
        tail.append("更新: " + updated)
        body = doing_block or ["子任务: (等待 progress 更新…)"]
        return "\n".join(head + body + tail).rstrip() + "\n"

    number_w = len(str(len(tasks)))
    icon_w = max(_disp_width(v) for v in PROGRESS_ICONS.values())
    note_col = min(width, max(24, width // 2))

    header = f"子任务 ({source})" if source else "子任务:"
    blocks = [[header]]
    for index, task in enumerate(tasks, 1):
        blocks.append(_task_lines(index, task, width, number_w, icon_w, note_col))

    tail = []
    if note:
        tail.extend(_wrap_display("最近: " + _progress_text(note, 300), width))
    tail.append("更新: " + updated)

    all_done = bool(tasks) and all(task["status"] == "done" for task in tasks) \
        and not doing_block

    # Fold the earliest *finished* subtask blocks first when the pane is too short.
    # A single "… 另有 N 个已完成子任务" replacement line stands in for each fold.
    # blocks[0] is the header and blocks[i + 1] belongs to tasks[i]; folding drops
    # the block and its task together so the two stay aligned. The `doing` section is
    # appended after the blocks and never folded.
    body = [line for block in blocks for line in block]
    if height:
        budget = max(6, int(height) - len(head) - len(tail)
                     - len(doing_block) - 1)
        folded = 0
        while len(body) > budget:
            victim = next((i for i, task in enumerate(tasks)
                           if task["status"] == "done"), None)
            if victim is None:
                break                       # nothing finished is left to fold
            del blocks[victim + 1]
            tasks = tasks[:victim] + tasks[victim + 1:]
            folded += 1
            body = [line for block in blocks for line in block]
        if folded:
            body.insert(1, f"  … 另有 {folded} 个已完成子任务（见最近记录）")

    lines = head + body + doing_block + tail
    if all_done:
        lines.append(DASH_END_MARK)
    return "\n".join(line.rstrip() for line in lines).rstrip() + "\n"


def _dashboard_patch_footer(text: str, note: str | None, *,
                            width: int = 80,
                            updated: str | None = None) -> str | None:
    """Re-render only the footer of an existing task panel: the `最近:` block and the
    `更新:` timestamp. Everything above them — goal, every subtask title, status,
    summary and step line — is carried over unchanged.

    Returns None when `text` is not a task panel (no line starting with `子任务:`), is
    malformed, or carries DASH_END_MARK / DASH_STOP_MARK; the caller then falls back to
    its own rendering. The header may carry a source label
    (`子任务: (DSH todo · 3 分钟前)`), so the check is a prefix match, not an exact
    line. The state file holds rendered text, not structured tasks, so rewriting the
    footer is the only way an automatic refresh can keep a task list it did not render
    itself.

    A wrapped note line never starts with whitespace (`_wrap_display` drops it) and
    every task/step line is indented, so the first indented line above the footer is
    where the body ends. `note=None` keeps the old `最近:` block and only moves the
    clock."""
    lines = [line.rstrip() for line in text.replace("\r\n", "\n").split("\n")]
    while lines and not lines[-1]:
        lines.pop()
    if not lines or not lines[-1].startswith("更新: "):
        return None
    if any(line in (DASH_END_MARK, DASH_STOP_MARK) for line in lines):
        return None
    if not any(line.startswith("子任务") for line in lines):
        return None
    i = len(lines) - 1
    while i > 0 and lines[i - 1].strip() and not lines[i - 1][0].isspace() \
            and not lines[i - 1].startswith(DOING_PREFIX):
        i -= 1
    if not (i > 0 and lines[i - 1].strip()
            and (lines[i - 1][0].isspace()
                 or lines[i - 1].startswith(DOING_PREFIX))):
        return None
    tail = (lines[i:-1] if note is None
            else _wrap_display("最近: " + _progress_text(note, 300), width))
    tail.append("更新: " + (updated or time.strftime("%Y-%m-%d %H:%M:%S")))
    return "\n".join(lines[:i] + tail).rstrip() + "\n"


def _tmux_dash_key(owner: str, window: str) -> str:
    """Stable identity of one owner's dashboard: the owner and the *work window name*.

    The tab id used to be part of this key, so every Termius reconnect (which mints a
    new tab id) silently reset the panel to the seed and left the old file orphaned.
    The work window lives in the tmux session and keeps its name across reconnects, so
    the same owner + the same window always map to the same state file. Secondary work
    windows (`-2`, `-3`, ...) get their own name and therefore their own file."""
    return hashlib.sha1(f"{owner}\0{window}".encode("utf-8")).hexdigest()[:12]


def _tmux_dash_expr(s: dict, tm: dict, owner: str, window: str | None = None) -> str:
    """Path of the dashboard state file *on the tmux host*.

    `window` names the work window this dashboard belongs to; omitted, the primary work
    window recorded on the state is used. The key never contains the tab id, so a
    reconnect keeps the same file and the panel content continues.

    Local (non-WSL) tabs share this machine with the server, so the file sits in the state
    directory under a name derived from owner+window (never the tab id). Everything else
    (SSH, or tmux in WSL) must be written through the out-of-band channel, and `/tmp` is
    a fixed path both the pane shell and that channel can agree on. Do not use `${TMPDIR}`
    here: the pane inherits the tmux server's environment while the out-of-band exec gets
    a fresh one, and the two need not agree."""
    if not window:
        window = (tm.get("work_name") or tm.get("work_base")
                  or _tmux_work_name(tm.get("tag"), bool(tm.get("temp"))))
    key = _tmux_dash_key(owner, window)
    slug = _tmux_slug(owner)
    if (s.get("protocol") or "").strip().lower() == "local" and not tm.get("wsl"):
        # The key already identifies owner+window; the tab id must NOT be part of the
        # name or a reconnect would start a new file again.
        return str((LOCK_DIR / f"dash-v2-{slug}-{key}").resolve())
    # `-v2-` marks the window-keyed format. The GC uses it to tell these files from the
    # old tab-id-keyed ones, which no v11 loop can ever read again.
    return f"/tmp/termius-mcp-dash-v2-{slug}-{key}"


DASH_FILE_PREFIX = "termius-mcp-dash-"
DASH_GC_AGE_SECONDS = 24 * 3600
# 老格式（按 tab id 命名，没有 `-v2-`）没有任何 v11 循环会再读：部署后第一次 live
# 快照就会把所有旧循环重启到新文件。给一小时宽限，避免在重启发生前删掉旧循环正在
# 读的文件。
DASH_GC_LEGACY_AGE_SECONDS = 3600


def _tmux_dash_gc_script(tmpdir: str = "/tmp") -> str:
    """POSIX one-liner that removes this user's expired dashboard state files.

    Safety ladder: only regular files, only the `termius-mcp-dash-` prefix, only our
    own uid, and only when their age passes the format's threshold. Files that carry
    the current `termius-mcp-dash-v2-` marker live 24 h after their last `progress`;
    old tab-id-keyed files (no `-v2-`) get one hour — no v11 loop can read them once
    the deployment's first live snapshot restarts it, and one hour covers that. A live
    dashboard rewrites its file on every `progress` (atomic replace, so mtime moves),
    which keeps it out of the window. Entries we cannot stat (another user's root-owned
    file) make stat print nothing and are skipped silently. `tmpdir` is a parameter so
    the script can be exercised against a temporary directory."""
    qdir = shlex.quote(tmpdir.rstrip("/") or "/")
    return (
        "kcuid=$(id -u 2>/dev/null); kcnow=$(date +%s 2>/dev/null); "
        "[ -n \"$kcuid\" ] && [ -n \"$kcnow\" ] || exit 0; "
        f"for f in {qdir}/{DASH_FILE_PREFIX}*; do "
        "[ -f \"$f\" ] || continue; "
        "kcm=$(stat -c %Y \"$f\" 2>/dev/null || stat -f %m \"$f\" 2>/dev/null); "
        "case \"$kcm\" in ''|*[!0-9]*) continue ;; esac; "
        "kcu=$(stat -c %u \"$f\" 2>/dev/null || stat -f %u \"$f\" 2>/dev/null); "
        "case \"$kcu\" in ''|*[!0-9]*) continue ;; esac; "
        "[ \"$kcu\" = \"$kcuid\" ] || continue; "
        f"case \"${{f##*/}}\" in {DASH_FILE_PREFIX}v2-*) "
        f"kcage={DASH_GC_AGE_SECONDS} ;; "
        f"*) kcage={DASH_GC_LEGACY_AGE_SECONDS} ;; esac; "
        "[ $((kcnow - kcm)) -ge \"$kcage\" ] || continue; "
        "rm -f -- \"$f\" 2>/dev/null && printf 'KCGONE|%s\\n' \"$f\"; "
        "done")


async def _tmux_dash_gc(p: Page, s: dict, tm: dict, oob_kind: str | None) -> str:
    """Best-effort removal of expired dashboard state files on the tmux host.

    Runs only when the out-of-band channel is already known usable: the screen path
    types into a pane, which a housekeeping task must never do. Returns one short note
    for the connect result; never raises and never changes the connection outcome."""
    if not oob_kind:
        return ""
    try:
        out = await _tmux_oob_run(p, s, tm, _tmux_dash_gc_script(),
                                  TMUX_SHELL_TIMEOUT)
    except Exception as e:
        return f"dashboard 状态文件清理跳过：{str(e)[:120]}"
    if out.get("rc") not in (0, None):
        return "dashboard 状态文件清理跳过：命令失败"
    gone = [ln.split("|", 1)[1].strip() for ln in out.get("body") or []
            if ln.strip().startswith("KCGONE|")]
    return f"已清理 {len(gone)} 个过期 dashboard 状态文件" if gone else ""


def _tmux_dash_assign(expr: str) -> str:
    """`kcdash=<expr>` for a shell script. The name is deliberately not `d`: the
    allocation scripts use `$d` for the new window's dashboard pane id."""
    return f"kcdash={shlex.quote(expr)}"


def _tmux_dash_loop(expr: str) -> str:
    """The one-line loop typed into the dashboard pane.

    It redraws only when the state file changes. `progress` atomically replaces the
    file, so `mtime:inode:size` changes on every update: mtime alone has one-second
    resolution and could miss two updates in the same second, while the atomic replace
    always mints a new inode (and usually a new size). GNU and BSD stat spell the
    fields differently; when neither works the value is empty and the loop falls back
    to redrawing on every check, which also becomes the old once-per-second behaviour
    if fractional sleep is unavailable. The first iteration always draws.

    The check runs every TMUX_DASH_POLL seconds when the host's sleep accepts a
    fractional argument; the probe is a single `sleep 0.01`, and on failure the loop
    uses whole seconds instead. Sub-second polling is what makes the focus move that
    `progress` performs right after the write line up with the repaint of the new
    content: the window is no longer up to a second wide.

    `\\033[3J` drops the pane's scrollback on every repaint, so the human can never
    wheel up into a pile of stale panels — only the current frame exists.

    The loop stops for any of three reasons, and each prints its own notice:
      - DASH_END_MARK: every subtask is done;
      - DASH_STOP_MARK: `stop_dashboards` asked for it;
      - idle: the state file has not been rewritten for TERMIUS_TMUX_DASH_IDLE
        seconds (default 30 minutes). A missing state file counts as idle too, using
        the loop start as the reference, so a file that never appears cannot spin
        forever.
    All three set `@agent_dash_paused 1` before exiting so `_tmux_dash_handed_back`
    recognises the handed-back pane and a later `progress` resumes it.

    The idle clock is cheap: a shell counter is bumped every poll, and only every
    `kccheck` rounds does the loop fork `date` once (every 60 s by default, or
    idle/4 for small thresholds). No extra per-round fork is added; the per-round
    `stat` and `grep` are the same two forks the loop already paid.

    Focus is deliberately not handled here. `progress` moves it right after writing
    the file, through the tested `_dashboard_focus_blocker` and a live pane snapshot;
    moving it here as well would decide the same update twice, and the second
    select-pane could pull a human back after they had already moved away."""
    end = DASH_END_MARK
    stop = DASH_STOP_MARK
    idle = _tmux_dash_idle_seconds()
    if idle:
        limit = max(1, int(round(idle)))
        every = max(1, min(60, int(idle / 4)))
        human = _tmux_dash_idle_text(idle)
        idle_init = (
            f"kcidle={limit}; kccheck={every}; "
            # 0.25 秒轮询时把秒数换算成轮数；整数秒回退时一轮就是 1 秒。
            "[ \"$kcpoll\" = 1 ] || kccheck=$((kccheck * 4)); "
            "kcstart=$(date +%s 2>/dev/null); "
            "[ -n \"$kcstart\" ] || kcidle=0; ")
        idle_check = (
            "kcround=$((kcround + 1)); "
            "if [ \"$kcidle\" != 0 ] && [ \"$kcround\" -ge \"$kccheck\" ]; then "
            "kcround=0; kcnowsec=$(date +%s 2>/dev/null); "
            "if [ -n \"$kcnowsec\" ]; then "
            "if [ -n \"$kcnow\" ]; then kcthen=${kcnow%%:*}; "
            "else kcthen=$kcstart; fi; "
            "if [ -n \"$kcthen\" ] "
            "&& [ $((kcnowsec - kcthen)) -ge \"$kcidle\" ]; then "
            "tmux set-option -p -t \"$TMUX_PANE\" @agent_dash_paused 1 2>/dev/null; "
            "kcwhy=idle; break; fi; fi; fi; ")
        idle_notice = (
            "elif [ \"$kcwhy\" = idle ]; then "
            "printf '\\n\\033[32m[dashboard 已停止]\\033[0m 超过 " + human +
            "没有 progress 更新，本 pane 已交还给 shell，可直接输入命令。\\n"
            "再次调用 progress 会重新接管。\\n'; ")
    else:
        idle_init = idle_check = idle_notice = ""
    return (_tmux_dash_assign(expr)
            + "; kcdashstate() { stat -c %Y:%i:%s \"$1\" 2>/dev/null"
              " || stat -f %m:%i:%z \"$1\" 2>/dev/null; }; "
              "kcfirst=1; kclast=; kcpoll=1; kcround=0; kcidle=0; kcwhy=done; "
              "sleep 0.01 2>/dev/null && kcpoll=" + shlex.quote(TMUX_DASH_POLL) + "; "
            + idle_init
            + "while :; do "
              "kcnow=$(kcdashstate \"$kcdash\"); "
              "if [ \"$kcfirst\" = 1 ] || [ -z \"$kcnow\" ] "
              "|| [ \"$kcnow\" != \"$kclast\" ]; then "
              "kcfirst=0; kclast=$kcnow; "
              "printf '\\033[H\\033[2J\\033[3J'; "
              "grep -v -e '^" + end + "$' -e '^" + stop + "$' "
              "\"$kcdash\" 2>/dev/null; "
              "printf '刷新: 内容已更新\\n'; "
              "fi; "
              "kcend=$(grep -E '^(" + end + "|" + stop + ")$' "
              "\"$kcdash\" 2>/dev/null); "
              "if [ -n \"$kcend\" ]; then "
              "case \"$kcend\" in *" + stop + "*) kcwhy=stop ;; "
              "*) kcwhy=done ;; esac; "
              "tmux set-option -p -t \"$TMUX_PANE\" @agent_dash_paused 1 2>/dev/null; "
              "break; fi; "
            + idle_check
            + "sleep \"$kcpoll\"; done; "
              "if [ \"$kcwhy\" = stop ]; then "
              "printf '\\n\\033[32m[dashboard 已停止]\\033[0m 收到 stop_dashboards "
              "指令，刷新循环已退出，本 pane 已交还给 shell。\\n"
              "再次调用 progress 会重新接管。\\n'; "
            + idle_notice
            + "else "
              "printf '\\n\\033[32m[dashboard 已停止]\\033[0m 全部子任务完成，"
              "本 pane 已交还给 shell，可直接输入命令。\\n"
              "再次调用 progress 会重新接管。\\n'; fi")


def _tmux_dash_seed(owner: str) -> str:
    return _dashboard_render(None, [], None, width=80, who=owner,
                             stage="会话已就绪，正在准备任务清单")


def _tmux_dash_start(pane_expr: str, expr: str, owner: str, now: int,
                     restart: bool = False) -> str:
    """Shell fragment: mark `pane_expr` as the dashboard and start its render loop.

    The marker `@agent_dash` records the state-file expression and is written *after*
    the loop was sent. A failed send therefore leaves the old/empty value in place,
    and the next live snapshot retries instead of believing a dead panel is healthy.
    `restart` first interrupts a loop that is still running against an old path (a
    Termius reconnect changed the tab id)."""
    qowner = shlex.quote(owner)
    loop = _tmux_dash_loop(expr)
    seed = _tmux_dash_seed(owner)
    assign = _tmux_dash_assign(expr)
    stop = f"tmux send-keys -t {pane_expr} C-c; sleep 0.1; " if restart else ""
    return (
        f"{stop}"
        f"tmux set-option -p -t {pane_expr} @agent_state {TMUX_DASHBOARD_STATE}; "
        f"tmux set-option -p -t {pane_expr} @agent_owner {qowner}; "
        f"tmux set-option -p -t {pane_expr} @agent_since {now}; "
        f"tmux set-option -p -t {pane_expr} @agent_task ''; "
        f"tmux set-option -p -t {pane_expr} @agent_rc ''; "
        f"tmux set-option -p -t {pane_expr} @agent_done ''; "
        f"tmux set-option -p -t {pane_expr} -u @agent_dash_paused; "
        f"tmux select-pane -t {pane_expr} -T dashboard; "
        f"{assign}; umask 077; [ -s \"$kcdash\" ] || {{ "
        f"tmp=$(mktemp \"${{kcdash}}.XXXXXX\" 2>/dev/null) || tmp=\"$kcdash.$$\"; "
        f"printf '%s' {shlex.quote(seed)} > \"$tmp\" "
        "&& mv -f \"$tmp\" \"$kcdash\" || rm -f \"$tmp\"; }; "
        f"tmux set-option -p -t {pane_expr} -u {TMUX_BORROWED_OPT}; "
        f"tmux send-keys -t {pane_expr} -l -- {shlex.quote(loop)} "
        f"&& tmux send-keys -t {pane_expr} Enter "
        f"&& tmux set-option -p -t {pane_expr} @agent_dash {shlex.quote(expr)} "
        f"&& tmux set-option -p -t {pane_expr} @agent_dash_ver {TMUX_DASH_VER}")


def _tmux_dash_paused_marker(pane: dict) -> bool:
    """The raw `@agent_dash_paused` marker. This is the only place that reads it: the
    string is written by the loop and can be stale, so it must never be trusted on its
    own — use _tmux_dash_handed_back() to decide whether the loop is really gone."""
    return pane.get("paused") == "1"


def _tmux_dash_handed_back(pane: dict) -> bool:
    """True only when the loop really exited and the pane is a shell again.

    `@agent_dash_paused` is a string the loop itself writes, so it can lie: an old
    loop version may carry a stale "1", and a resume that did not backfill the marker
    leaves one behind. The foreground command is the fact — a shell means the loop is
    gone and the paused value is believable; a loop command (sleep, grep, ...) means
    the loop is alive and any paused value must be ignored."""
    return (_tmux_dash_paused_marker(pane)
            and pane.get("cmd") in TMUX_SHELLS)


def _tmux_work_order(work: list[dict], base: str | None) -> list[dict]:
    """Work windows in canonical order: the base-named one first, then by index.

    `_tmux_work_renames` anchors the plain `<prefix>-<tag>` name on the claimed
    window, so this agrees with the window the rest of the server treats as first;
    the index tie-break keeps older layouts deterministic."""
    base_name = (base or "").strip()
    return sorted(work,
                  key=lambda x: (0 if base_name and x.get("name") == base_name
                                 else 1,
                                 int(x.get("index") or 0), x["id"]))


def _tmux_dash_repairs(windows: list[dict], panes: list[dict], owner: str,
                       expr: "str | Callable[[str], str]",
                       base: str | None = None) -> list[dict]:
    """What this identity's single dashboard needs: take, restart, or reset.

    Pure function. This identity has exactly one dashboard, in its foremost work
    window: the window named `<prefix>-<tag>` when there is one, otherwise the lowest
    tmux index. A dashboard found only in another window is moved back to the foremost
    window when that window has a pane we may touch; the extra is then reset. With no
    dashboard anywhere, the foremost window that can host one gets it. Later work
    windows are never given a dashboard of their own: all their panes are task panes.

    `expr` is the state-file expression for this owner: either one string for every
    window (old callers/tests) or a callable that maps the *window name* to its own
    file. An existing dashboard whose `@agent_dash` differs reads a file nobody
    writes any more; a loop older than TMUX_DASH_VER is restarted.

    A borrowed dashboard (state=control + @agent_dash/@agent_ctrl_borrowed) is in use
    by the degraded control path: it is never moved, reset or restarted from here —
    the restore path owns it — and no second dashboard is created while it exists.

    Creating a dashboard:
      - a window with a single idle own shell pane: that pane becomes the dashboard
        (no layout change, no extra pane);
      - otherwise split the leftmost own pane with `-b -h`, which puts the dashboard
        to its left (the first slot) without typing into any pane.
    A window with only user panes is left alone: splitting a human's pane is not ours
    to do.

    Returns one dict per action:
      {"window", "pane" (start on this existing pane), "split" (target or None),
       "restart": bool}                        — take or restart a dashboard
      {"window", "pane", "split": None, "restart": False, "reset": True}
                                               — demote an extra dashboard to an
                                                 idle task pane
    """
    expr_for = expr if callable(expr) else (lambda _window: expr)
    work = _tmux_work_order(_tmux_work_windows(windows, owner), base)
    if not work:
        return []

    def mine_of(w: dict) -> list[dict]:
        return [p for p in panes if p["window"] == w["id"]]

    def dashboards_of(w: dict) -> tuple[dict | None, dict | None]:
        mine = mine_of(w)
        dash = next((p for p in mine
                     if p["state"] == TMUX_DASHBOARD_STATE
                     and p.get("owner") in ("", owner)), None)
        borrowed = next((p for p in mine
                         if p["state"] == TMUX_CONTROL_STATE
                         and p.get("owner") in ("", owner)
                         and (p.get("dash") or p.get("borrowed") == "1")), None)
        return dash, borrowed

    def own_panes(w: dict) -> list[dict]:
        return [p for p in mine_of(w)
                if p.get("owner") in ("", owner)
                and p["state"] not in ("", TMUX_DASHBOARD_STATE,
                                       TMUX_CONTROL_STATE)]

    def creation(w: dict) -> dict | None:
        own = own_panes(w)
        if not own:
            return None                 # only user panes: leave the window alone
        mine = mine_of(w)
        idle = [p for p in own
                if p["state"] == "idle" and p["cmd"] in TMUX_SHELLS
                and p["mode"] == "0"]
        if len(mine) == 1 and idle:
            return {"window": w["id"], "pane": idle[0]["id"], "split": None,
                    "restart": False}
        target = min(own, key=lambda p: (p.get("left", 0), p.get("top", 0),
                                         p["id"]))
        return {"window": w["id"], "pane": None, "split": target["id"],
                "restart": False}

    found = [(w, *dashboards_of(w)) for w in work]
    live = [(w, dash) for w, dash, _borrowed in found if dash is not None]
    borrowed = next(((w, b) for w, _dash, b in found if b is not None), None)
    out: list[dict] = []
    canonical = None
    if live and live[0][0]["id"] == work[0]["id"]:
        canonical = live[0][0]
    elif borrowed is not None:
        canonical = borrowed[0]         # 借出去的 dashboard 正在用：谁都别动
    elif live:
        # 唯一的 dashboard 在后面的窗口：能碰最前面的窗口就把它挪回来，挪不动
        # （那窗口里只有用户手开的 pane）就原地保留，绝不拆用户的 pane。
        plan = creation(work[0])
        if plan is not None:
            out.append(plan)
            canonical = work[0]
        else:
            canonical = live[0][0]
    else:
        for w in work:
            plan = creation(w)
            if plan is not None:
                out.append(plan)
                canonical = w
                break
    if canonical is None:
        return out

    # 多余的 dashboard 复位成普通空闲 shell，能重新被当任务格复用。正在跑用户程序
    # （vim/less…）或处于 copy-mode 的 pane 一律不碰：那已经是用户的地盘。
    for w, dash in live:
        if w["id"] == canonical["id"]:
            continue
        if dash.get("mode") != "0":
            continue
        if not (dash.get("cmd") in TMUX_SHELLS
                or dash.get("cmd") in TMUX_LOOP_CMDS):
            continue
        out.append({"window": w["id"], "pane": dash["id"], "split": None,
                    "restart": False, "reset": True})

    main = next((d for w, d in live if w["id"] == canonical["id"]), None)
    if main is not None and borrowed is None:
        stale = ((main.get("dash") or "") != expr_for(canonical["name"])
                 or (main.get("dash_ver") or "") != TMUX_DASH_VER)
        # 只有「paused=1 且前台已经是 shell」才算真正交还给了人。paused 是循环
        # 自己写的字符串，旧版本循环或未回填的 resume 可能留下过期的 1；前台
        # 命令才是事实。循环还活着（sleep/grep/...）时即使 paused=1 也必须重启
        # 成新版本，否则这个 pane 会永远停在旧循环上、躲过所有升级。真正交还的
        # pane 仍然不自动重启 —— 交给人安静输入，由下一次 progress 复活。
        # 前台必须是 shell 或循环自己的进程：用户在里面跑了别的程序
        # （vim、less…）就绝不 send-keys 进去。
        safe = (main.get("cmd") in TMUX_SHELLS
                or main.get("cmd") in TMUX_LOOP_CMDS)
        if (stale and safe and not _tmux_dash_handed_back(main)
                and main.get("mode") == "0"):
            out.append({"window": canonical["id"], "pane": main["id"],
                        "split": None, "restart": True})
    return out


def _dashboard_focus_blocker(clients: list[dict], panes: list[dict], now: float,
                             quiet: float = TMUX_DASHBOARD_QUIET) -> str | None:
    """Why the focus must NOT be moved to the dashboard, or None when it may move.

    The user's rule is "unless I am on my own pane". Two executable conditions:
      - every attached client is looking at a pane that carries `@agent_owner`
        (a pane without it is a pane the human opened);
      - every attached client has had no keyboard input for `quiet` seconds, read
        from tmux's own `client_activity` timestamp.

    All clients attached to the shared session are checked, not just one: `select-pane`
    moves the session's active pane for everyone, so one human on a user pane or one
    person typing is enough to keep the focus where it is. Copy-mode is also refused
    (the human is scrolling history), matching the existing focus-follow rule.
    """
    if not clients:
        return "没有 attached client"
    by_id = {p["id"]: p for p in panes}
    for client in clients:
        name = client.get("name") or "?"
        pane = by_id.get(client.get("pane") or "")
        if pane is None:
            return f"client {name} 的活动 pane 未知"
        if not pane.get("owner"):
            return f"client {name} 停在用户自己的 pane {pane['id']} 上"
        if pane.get("mode") == "1":
            return f"client {name} 正在 copy-mode 翻历史"
        try:
            activity = float(client.get("activity"))
        except (TypeError, ValueError):
            return f"client {name} 的最近输入时间未知"
        if activity <= 0:
            return f"client {name} 的最近输入时间未知"
        if now - activity < quiet:
            return f"client {name} 最近 {quiet:g}s 内有键盘输入"
    return None


def _tmux_dash_heartbeat(read: dict, tm: dict) -> str | None:
    """A heartbeat proves the loop itself is alive, not just an old screen. The
    change-driven loop (TMUX_DASH_VER 9) prints none, so this returns None for it and
    the borrow path conservatively refuses to interrupt a dashboard it cannot prove
    alive."""
    view = _tmux_control_view(read, tm)
    for line in reversed(view.get("lines") or []):
        m = TMUX_DASH_HEARTBEAT_RE.search(ANSI.sub("", line))
        if m:
            return m.group(1)
    return None


def _tmux_clear_dashboard(tm: dict) -> bool:
    changed = any(tm.get(k) is not None for k in _TMUX_DASH_KEYS)
    for key in _TMUX_DASH_KEYS:
        tm.pop(key, None)
    return changed


def _tmux_find_dashboard(windows: list[dict], panes: list[dict],
                         owner: str, base: str | None = None) -> tuple[dict, dict] | None:
    """This identity's one dashboard: its foremost work window's dashboard pane.

    Only a pane in a work window we own counts. A borrowed dashboard is the same
    pane in state=control carrying the dash marker. A dashboard left in a later
    window by an older layout is not a second target — the live repair path resets
    it — so every render/update/focus path must go through here."""
    for w in _tmux_work_order(_tmux_work_windows(windows, owner), base):
        mine = [p for p in panes if p["window"] == w["id"]
                and p.get("owner") in ("", owner)]
        dash = next((p for p in mine
                     if p["state"] == TMUX_DASHBOARD_STATE), None)
        if dash is None:
            dash = next((p for p in mine
                         if p["state"] == TMUX_CONTROL_STATE
                         and (p.get("dash") or p.get("borrowed") == "1")), None)
        if dash is not None:
            return w, dash
    return None


def _tmux_record_dashboard(tm: dict, windows: list[dict], panes: list[dict],
                           owner: str) -> bool:
    """Remember the single dashboard pane. The screen-only path uses this to borrow
    it without another live query; progress / recovery use it too."""
    found = _tmux_find_dashboard(windows, panes, owner,
                                 tm.get("work_base") or tm.get("work_name"))
    if found is None:
        return _tmux_clear_dashboard(tm)
    primary, dash = found
    fresh = {"dashboard_window": primary["id"],
             "dashboard_pane": dash["id"],
             "dashboard_name": primary["name"],
             "dashboard_index": int(primary["index"] or 0),
             "dashboard_rect": [dash["left"], dash["top"],
                                dash["width"], dash["height"]],
             "dashboard_dash": dash.get("dash") or ""}
    changed = any(tm.get(k) != v for k, v in fresh.items())
    tm.update(fresh)
    return changed


def _tmux_control_mode(tm: dict, windows: list[dict],
                       panes: list[dict]) -> str:
    """none / borrowed-dashboard / independent-window / unknown."""
    ctl = next((p for p in panes if p["id"] == tm.get("control_pane")), None)
    if ctl is None or ctl.get("state") != TMUX_CONTROL_STATE:
        return "none"
    win = next((w for w in windows if w["id"] == ctl["window"]), None)
    if win is None:
        return "unknown"
    if win.get("kind") == TMUX_WORK_KIND:
        if ctl.get("dash") or ctl.get("borrowed") == "1":
            return "borrowed-dashboard"
        return "unknown"
    if win.get("kind") == TMUX_CONTROL_KIND:
        return "independent-window"
    return "unknown"


def _tmux_status_line(read: dict) -> str | None:
    """真正的 tmux 状态栏行：status-left 固定以 [[KCTMUX]] 开头。只认行首，
    避免把控制 pane 里刚键入的 `set-option ... '[[KCTMUX]]'` 回显误当成状态栏。"""
    for ln in reversed(read.get("lines") or []):
        text = ANSI.sub("", ln)
        if text.startswith(TMUX_STATUS_SENTINEL):
            return text
    return None


def _tmux_active_window(read: dict) -> str | None:
    """状态栏上的 >>KC:<窗口名><< 就是这个 client 当前所在的窗口。只解析状态栏行，
    不会匹配到历史里的命令回显。"""
    line = _tmux_status_line(read)
    if not line:
        return None
    m = re.search(r">>KC:([^<]*)<<", line)
    return m.group(1).strip() if m else None


def _tmux_active_pane(read: dict) -> str | None:
    """状态栏上的 >>KCP:<pane_id><< 就是当前活动 pane。

    窗口名不够用：控制 pane 和任务 pane 同处一个窗口，只有 pane id 能说明焦点在哪
    一格。取不到（status-right 被外部改掉 / 老会话还没装标记）返回 None，由
    _tmux_on_control 退回 cursor 矩形判断。"""
    line = _tmux_status_line(read)
    if not line:
        return None
    m = TMUX_PANE_MARK_RE.search(line)
    return m.group(1) if m else None


def _tmux_cursor_row(read: dict) -> int | None:
    """光标在可见屏里的行号，与 control_rect（tmux 的 pane_top）同一坐标系。

    bridge 的 cursor_row 是 buffer 绝对行（baseY + cursorY），终端滚出 scrollback 后
    会整体偏移；cursor_y 才是可见屏行。没有 cursor_y 的旧 bridge 用 base_y 换算。"""
    y = read.get("cursor_y")
    if isinstance(y, int):
        return y
    try:
        row = int(read.get("cursor_row"))
    except (TypeError, ValueError):
        return None
    base = read.get("base_y")
    return row - int(base) if isinstance(base, (int, float)) else row


def _tmux_on_control(read: dict, tm: dict) -> bool:
    """当前焦点是否就在控制 pane。这是所有“可以安全键入”判定的唯一入口。

    首选状态栏：活动窗口 == 控制 pane 所在窗口 且 活动 pane == 控制 pane，两者来自同一行，
    不需要额外读屏。回退（活动 pane 标记缺失）：用 Termius 的可见屏 cursor 坐标
    ——与 tmux 自报的 pane 内光标逐点相等——判断 cursor 是否落在 control_rect 里；
    窗口仍必须对得上，否则别的窗口同坐标的 pane 会误判。"""
    if _tmux_active_window(read) != tm.get("control_name"):
        return False
    active = _tmux_active_pane(read)
    if active is not None:
        return active == tm.get("control_pane")
    rect = tm.get("control_rect")
    if not isinstance(rect, (list, tuple)) or len(rect) != 4:
        return False
    try:
        left, top, width, height = (int(x) for x in rect)
        row = _tmux_cursor_row(read)
        col = int(read.get("cursor_x"))
    except (TypeError, ValueError):
        return False
    if row is None:
        return False
    return (0 <= row - top < height and 0 <= col - left < width)


def _tmux_read_geometry(read: dict, tm: dict) -> bool:
    """从整屏读里找控制命令末尾打印的 KCG|left|top|width|height，刷新裁剪范围。

    布局可能就在同一条控制命令里变化（split / new-window），所以不能只用命令开始
    前的 control_rect；命令结束后自己报一次几何，轮询下一拍就能按新范围裁剪。"""
    for ln in reversed(read.get("lines") or []):
        m = TMUX_GEOM_RE.search(ANSI.sub("", ln))
        if not m:
            continue
        rect = [int(x) for x in m.groups()]
        changed = tm.get("control_rect") != rect
        tm["control_rect"] = rect
        return changed
    return False


def _tmux_control_view(read: dict, tm: dict) -> dict:
    """只保留控制 pane 那一块：先按 top/height 裁行，再按 left/width 裁列。

    同窗结构下控制 pane 只占窗口一角：右侧是相邻任务 pane 的列，下方（split -v
    之后）是另一个任务 pane 的行。整屏读里两者都会混进控制 pane 的列范围；只裁列
    挡不住上下邻居的输出，稳定性比较、提示符和正文都会被污染。bridge 的 raw_lines
    是可见屏的物理行，与 tmux 的 pane_top/pane_height 同一坐标系；lines 会把软换行
    拼成逻辑行，行号不可靠，只在旧 bridge 上回退使用。

    rect 未知时原样返回（旧的整窗结构）。"""
    rect = tm.get("control_rect")
    if not isinstance(rect, (list, tuple)) or len(rect) != 4:
        return read
    try:
        left, top, width, height = (int(x) for x in rect)
    except (TypeError, ValueError):
        return read
    if width <= 0 or height <= 0:
        return read
    left, top = max(0, left), max(0, top)
    right = left + width
    source = read.get("raw_lines")
    if not isinstance(source, list) or not source:
        source = read.get("lines") or []
    rows = source[top:top + height]

    def cut(text: str | None) -> str:
        return (text or "")[left:right]

    out = dict(read)
    out["lines"] = [cut(ln) for ln in rows]
    prompt = cut(read.get("prompt_line"))
    before = cut(read.get("before_cursor"))
    # rect 也可能过期（用户手动分屏/缩放）：光标右侧若已经出现 pane 竖向边框，
    # 提示符行就在边框处截断；否则 _at_prompt 会以为光标后面还有别的内容。
    edge = prompt.find("│", len(before))
    if edge >= 0:
        prompt = prompt[:edge]
    out["prompt_line"] = prompt
    out["before_cursor"] = before
    column = read.get("cursor_x")
    if isinstance(column, int):
        out["cursor_x"] = column - left
    return out


def _tmux_rect_fits_screen(read: dict, tm: dict) -> bool:
    """control_rect 是否落在这次读屏的可见范围内。

    行的边界只在 bridge 带回 raw_lines 时才可验证；旧 bridge / 假 Page 没有这一项，
    按通过处理。rect 完全缺失是旧的整窗结构，同样按通过处理；但一个明确给出的
    rect 越界（终端刚缩放过、几何行还没刷新）不能拿它裁——裁出来的不是控制 pane，
    继续键入就没有可靠的提示符/稳定性判据，宁可拒绝。"""
    rect = tm.get("control_rect")
    if not isinstance(rect, (list, tuple)) or len(rect) != 4:
        return True
    try:
        left, top, width, height = (int(x) for x in rect)
    except (TypeError, ValueError):
        return True
    if left < 0 or top < 0 or width <= 0 or height <= 0:
        return False
    cols = read.get("cols")
    if isinstance(cols, int) and cols > 0 and left + width > cols:
        return False
    raw = read.get("raw_lines")
    if isinstance(raw, list) and raw and top + height > len(raw):
        return False
    return True


def _tmux_strip(lines: list[str]) -> list[str]:
    """去掉 tmux 状态栏、控制 pane 几何行和窗格边框，命令输出要干净地回给 agent。"""
    out = []
    border = re.compile(r"^[│─┌┐└┘├┤┬┴┼╭╮╰╯║═╔╗╚╝╠╣╦╩╬ ]+$")
    geom = re.compile(r"^KCG\|-?\d+\|-?\d+\|-?\d+\|-?\d+")
    token = r"(?:>>KC:[^<]+<<|>>KCP:%\d+<<|KC:[^ ]+)"
    status = re.compile(rf"^{token}(?:[ ]*{token})*$")
    for ln in lines or []:
        text = ANSI.sub("", ln)
        if TMUX_STATUS_SENTINEL in text:
            continue
        if text.strip() and (border.match(text.strip()) or geom.match(text.strip())
                             or status.match(text.strip())):
            continue
        out.append(ln)
    return out


def _tab_accepts_input(s: dict, data: dict, tag: str | None = None) -> bool:
    """这个 tab 现在能不能接新命令。tmux 模式下状态栏标记在就说明 attach 正常：
    agent 会先切回控制 pane，所以用户此刻把焦点放在哪个任务 pane 都不影响（坑 A）。"""
    if _read_tmux(s["id"], tag):
        return bool(_tmux_status_line(data))
    return _at_prompt(data)


def _tmux_extract(lines: list[str], start_mark: str,
                  end_re: re.Pattern, *, require_start: bool = False
                  ) -> tuple[list[str], int] | None:
    """从 capture-pane 里取 [start_mark, end_mark] 之间的输出。结束判据只认 marker。

    require_start=True 时，找不到开始标记就返回 None：那说明取回范围不够长、开始标记
    已经滚出去了。此时硬凑一段“从第 0 行算起”的正文，会把输出开头静默截掉，几千行
    的命令看起来像正常返回却少了头（真机上就是这个样子），必须让调用方放大范围重取。

    默认仍是宽松模式：屏幕通道（inband）下，capture 的内容要打印到控制 pane 里才能
    读回来，命令输出一长就把自己的开始标记冲掉 —— 那里本来就不该按「找不到标记」判
    失败，否则整条 inband 路径会集体超时。宽松模式的正文可能是残缺的，只适合读状态
    栏、确认画面这类不依赖开头内容的用途。"""
    clean = [ANSI.sub("", ln).rstrip() for ln in lines or []]
    for i in range(len(clean) - 1, -1, -1):
        m = end_re.match(clean[i].strip())
        if not m:
            continue
        start = None
        for j in range(i - 1, -1, -1):
            if clean[j].strip() == start_mark:
                start = j
                break
        if start is None and require_start:
            return None
        body = clean[(start + 1 if start is not None else 0):i]
        while body and not body[-1].strip():
            body.pop()
        return body, int(m.group(1))
    return None


def _tmux_wrap(command: str, mark: str) -> tuple[str, str]:
    """发送进 pane 的一行：开始标记 + 带 kcrc 结束标记的命令。
    完成判据只看结束标记，不看提示符（坑 B）。kcrc 打印完再置一个 @agent_done
    提示，供共享 poller 用一条 list-panes 轮询；它只是提示，真正的完成仍由
    capture-pane 里的 kcrc 标记确认。"""
    start = f"KCS-{mark}"
    return start, (f"printf '\\n{start}\\n'; " + _with_rc_posix(command, mark)
                   + '; tmux set-option -p -t "$TMUX_PANE" @agent_done 1 '
                     "2>/dev/null")


def _tmux_scrollback_capture(extra: int = 0) -> str:
    """capture-pane 的取行范围。默认取最近 400 行足够找到结束标记；取最终输出时放宽。"""
    return f"-S -{400 + extra}"


def _tmux_history_ensure(q: str) -> str:
    """Raise history-limit to TMUX_HISTORY_LIMIT when it is smaller.

    Both the global default and this session are checked: the global one decides the
    sessions the user opens later, the session one decides ours. Only *smaller* values
    are raised — a user who already chose something bigger keeps it. history-limit is a
    ceiling that grows on demand, so raising it reserves no memory up front.

    A pane settles history-limit when it is created, so calling this afterwards does
    nothing for panes that already exist — every call site therefore runs it *before*
    split-window / new-window, in the same round trip. Without it a tmux started from the
    user's own config (history-limit 2000 by default) would push a long command's start
    marker out of the scrollback before the command even finished."""
    n = str(TMUX_HISTORY_LIMIT)

    def bump(target: str) -> str:
        return (f"hl=$(tmux show-options {target} history-limit 2>/dev/null "
                "| awk 'NR==1{print $2}'); "
                "case \"$hl\" in "
                # no value at all: adopt ours
                f"'') tmux set-option {target} history-limit {n} 2>/dev/null ;; "
                # something non-numeric (e.g. "default"): leave it alone
                "*) case \"$hl\" in *[!0-9]*) ;; "
                # numeric: only ever raise
                f"*) [ \"$hl\" -ge {n} ] 2>/dev/null "
                f"|| tmux set-option {target} history-limit {n} 2>/dev/null ;; "
                "esac ;; "
                "esac")

    return bump("-g") + "; " + bump(f"-t {q}")


async def _tmux_capture_deep(p: Page, s: dict, tm: dict, pane: str,
                             start: str, mark: str
                             ) -> tuple[tuple[list[str], int] | None, list[str]]:
    """取 start..mark 之间那一段，必要时一路放宽到 history-limit。

    常规轮询只抓最近 400 行找结束标记就够了；但几千行的输出会让开始标记落到更早
    的位置，`-S -4000` 也接不住。带外通道把 stdout 直接交给 Python，放大范围不会
    冲掉任何人的屏幕，所以只在带外可用时才放开到 TMUX_HISTORY_LIMIT；屏幕通道保持
    原来的范围，宁可回报“取不全”也不把控制 pane 刷爆。"""
    lines = await _tmux_capture(p, s, tm, pane, extra=3600)
    got = _tmux_extract(lines, start, _rc_re(mark), require_start=True)
    if got is not None:
        return got, lines
    kind, _why = await _tmux_oob_ready(p, s, tm)
    if not kind:
        return None, lines
    lines = await _tmux_capture(p, s, tm, pane, extra=TMUX_HISTORY_LIMIT)
    return _tmux_extract(lines, start, _rc_re(mark), require_start=True), lines


async def _tmux_await_ready(p: Page, s: dict) -> None:
    """等到 tab 停在干净、稳定的 shell 提示符上，最多 TMUX_READY_WAIT 秒。

    上一条初始化命令以结束标记收尾，提示符可能还在重绘；紧接着的读屏于是会看到
    中间态。这属于瞬时状态，短暂重试即可。安全判据不放松：只有读到提示符、且
    SETTLE 之后画面与光标都没变，才返回让调用方键入；重试只发生在判定为假时。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + TMUX_READY_WAIT
    delay = TMUX_POLL_FAST
    while True:
        before = await p.call("read", s["id"])
        if not _at_prompt(before):
            reason = ("cursor is not at a shell prompt (a command is still running "
                      "in this tab, or text is already typed); nothing was sent.")
        else:
            await asyncio.sleep(SETTLE)
            again = await p.call("read", s["id"])
            if _at_prompt(again) and again["lines"] == before["lines"] \
                    and again["cursor_row"] == before["cursor_row"]:
                return
            reason = ("the screen is still changing, so something is still running "
                      "in this tab; nothing was sent.")
        if loop.time() >= deadline:
            raise RuntimeError(reason)
        await asyncio.sleep(delay)
        delay = _tmux_next_poll(delay)


async def _tmux_run_marked(p: Page, s: dict, command: str, timeout: int) -> dict:
    """tmux 初始化专用：先做和 _run_locked 一样的“提示符 + 画面稳定”检查，完成判据
    改用「开始标记 + kcrc 结束标记」，不再等命令行回显逐帧稳定。初始化命令的输出
    解析都自带 KCPREFIX/KCWINDOWS 之类的段落标记，不依赖回显后的行号。

    就绪检查会短暂重试（`_tmux_await_ready`）：这条路径连续跑多条命令，前一条的
    结束标记会先于提示符重绘出现，直接判失败会让整个自动承载偶发地退回 plain。"""
    await _tmux_await_ready(p, s)
    mark = _rc_mark()
    start = f"KCS-{mark}"
    wrapped = f"printf '\\n{start}\\n'; " + _with_rc_posix(command, mark)
    await p.call("input", s["id"], wrapped)
    await asyncio.sleep(TMUX_TYPE_GAP)
    await p.call("input", s["id"], "\r")
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    delay = TMUX_POLL_FAST
    while loop.time() < deadline:
        await asyncio.sleep(delay)
        data = await p.call("read", s["id"])
        got = _tmux_extract(_clean(data["lines"]), start, _rc_re(mark))
        if got is not None:
            body, rc = got
            return {"status": "done", "rc": rc, "body": body}
        delay = _tmux_next_poll(delay)
    return {"status": "timeout", "rc": None, "body": []}


def _tmux_stage_script(text: str) -> Path:
    """把脚本原样写成一个只有本进程能改的临时文件。

    必须逐字节一致：文本模式写会在 Windows 上翻译换行，shell 读到的脚本就不再是
    调用方传的那一份。所以按 UTF-8 字节写，不做任何替换。"""
    XFER_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=XFER_DIR, prefix=".kc-tmux-", suffix=".sh")
    path = Path(name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(text.encode("utf-8"))
        os.chmod(path, 0o700)
    except BaseException:
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)
        raise
    return path


_WIN_TEMP_PROBE = ("d=$(cygpath -w /tmp 2>/dev/null); [ -n \"$d\" ] || d=$TEMP; "
                   "[ -n \"$d\" ] || d=$LOCALAPPDATA; "
                   "printf 'KCTMP=%s\\n' \"$d\"")


async def _tmux_windows_temp_dirs(p: Page, s: dict, kind: str,
                                  timeout: float) -> tuple[str, str] | None:
    """SSH 到的 Windows 主机上临时目录的两种写法：SFTP 侧的 `C:/...` 和 WSL 侧的
    `/mnt/c/...`。SFTP 与 pane 看的是两个坐标系，只算一份必然出现「上传成功但
    pane 找不到文件」。

    带外通道优先（一次 exec，什么都不键入）；它答不上来时再敲一行问 tab 自己的
    shell —— 一个取路径的小问题，哪怕整段脚本因为引号不能内联也打得出去。"""
    res = None
    with contextlib.suppress(Exception):
        res = await _tmux_oob_run_raw(p, s, {"wsl": True}, _WIN_TEMP_PROBE,
                                      max(8.0, min(float(timeout), 30.0)),
                                      host_side=True)
    found = ""
    if res and res.get("rc") == 0:
        for ln in res["lines"]:
            m = re.match(r"\s*KCTMP=(.+?)\s*$", ln)
            if m:
                found = m.group(1)
    if not found:
        probe = {"powershell": "Write-Output $env:TEMP",
                 "cmd": "echo %TEMP%"}.get(kind)
        if probe is None:
            probe = "cygpath -w /tmp 2>/dev/null || printf '%s\\n' \"$TEMP\""
        try:
            out = await _run_one(p, s, probe, max(8, min(int(timeout), 30)),
                                 shell={"kind": kind})
        except Exception:
            return None
        if out.get("rc") != 0:
            return None
        for ln in out["body"]:
            text = ln.strip().strip('"')
            if re.fullmatch(r"[A-Za-z]:[/\\].+", text):
                found = text
    if not found:
        return None
    win = found.replace("\\", "/").rstrip("/")
    wsl = _win_drive_to_wsl(win)
    if wsl == win:                      # 不是盘符路径：WSL 里根本到不了
        return None
    return win, wsl


@contextlib.asynccontextmanager
async def _tmux_staged_script(p: Page, s: dict, kind: str, script: str,
                              timeout: float):
    """产出一条「只含脚本路径」的命令行；脚本文件在退出时（成功、异常都一样）删掉。

    本机 tab：文件落在 XFER_DIR，也就是这台机器自己的盘上，WSL 从 /mnt/<盘>/...
    读到它。SSH 到 Windows 的主机：脚本经 SFTP 写进主机自己的 %TEMP%，pane 侧用
    /mnt/... 执行同一个文件。两边都对不上时明确报错，绝不退回内联。"""
    local = _tmux_stage_script(script)
    remote = None
    try:
        if (s.get("protocol") or "").lower() == "ssh":
            spots = await _tmux_windows_temp_dirs(p, s, kind, timeout)
            if spots is None:
                raise RuntimeError(
                    "这台主机的 tmux 在 WSL 里，而 Windows 侧的临时目录没能确定；"
                    "tmux 脚本无处落盘，没有执行。请确认带外通道可用后重试。")
            win_dir, wsl_dir = spots
            remote = f"{win_dir}/{local.name}"
            size = local.stat().st_size
            put_timeout = max(20, min(int(timeout), 120))
            got = await _sftp_call(
                p, s, "sftpPut",
                (str(local.resolve()), remote, 0o700, size, put_timeout),
                put_timeout, f"SFTP upload of the tmux script to {remote}")
            if got.get("size") != size:
                raise RuntimeError(f"tmux 脚本上传不完整（{got.get('size')} != "
                                   f"{size} 字节）；没有执行。")
            run_path = f"{wsl_dir}/{local.name}"
        else:
            run_path = _wsl_path(local)
        yield _tmux_host_cmd(kind, script, True, script_path=run_path)
    finally:
        if remote:
            unlink_timeout = max(10, min(int(timeout), 60))
            with contextlib.suppress(Exception):
                await _sftp_call(p, s, "sftpUnlink", (remote, unlink_timeout),
                                 unlink_timeout, "removing the tmux script")
        with contextlib.suppress(OSError):
            local.unlink(missing_ok=True)


async def _tmux_plain_run(p: Page, s: dict, shell: dict, script: str,
                          timeout: int) -> dict:
    """在 tab 自己的 shell 里跑一段 POSIX 脚本（Windows 上经 WSL）。
    POSIX tab 用 marker 判完成（快）；其他 shell 走原来的通用路径。

    PowerShell / cmd 的脚本一律先落盘、命令行只传路径：PowerShell 5.1 会在脚本的
    第一个双引号处截断原生参数，8 KB 的一行也等不到屏幕通道的回显稳定窗口。这里
    没有带外通道可选（configure 发生在它建立之前），落盘是屏幕路径自己的投递方式；
    落不了盘就报错，不退回内联。

    `shell["tmux_wsl"]` 由探测写上：tmux 只在 WSL 里时，脚本要先过 wsl.exe。放在
    shell 上而不是逐个调用点传参，是因为 configure / pick_session / kill-session 这些
    路径都从这里出去，漏一个就会在 Git Bash 里跑 tmux 命令然后报「没有 tmux」。"""
    kind = shell.get("kind") or "posix"
    if kind in ("powershell", "cmd"):
        async with _tmux_staged_script(p, s, kind, script, timeout) as cmd:
            return await _run_one(p, s, cmd, timeout, shell=shell)
    cmd = _tmux_host_cmd(kind, script, bool(shell.get("tmux_wsl")))
    if kind == "posix":
        return await _tmux_run_marked(p, s, cmd, timeout)
    return await _run_one(p, s, cmd, timeout, shell=shell)


async def _tmux_pick_session(p: Page, s: dict, shell: dict, tag: str | None,
                             temp: bool) -> tuple[str, bool, str]:
    """(会话名, 已存在, owner)。会话名恒为 agent，所有客户端共用。

    共享之后不再靠会话级 @agent_owner 挑名字：窗口和 pane 各自带 @agent_owner，
    归属由它们决定。这里只回答 agent 会话在不在，交给 _tmux_configure 建/复用。"""
    owner = _tmux_owner(tag, temp)
    sess = TMUX_SESSION_DEFAULT
    q = shlex.quote(sess)
    script = (f"if tmux has-session -t {q} 2>/dev/null; "
              "then printf 'KCSESS|1\\n'; else printf 'KCSESS|0\\n'; fi")
    out = await _tmux_plain_run(p, s, shell, script, TMUX_SHELL_TIMEOUT)
    text = [ANSI.sub("", ln).strip() for ln in out["body"]]
    for ln in reversed(text):
        if ln.startswith("KCSESS|"):
            return sess, ln.split("|", 1)[1].strip() == "1", owner
    return sess, False, owner


async def _tmux_configure(p: Page, s: dict, shell: dict, sess: str,
                          owner: str, exists: bool,
                          tag: str | None = None, temp: bool = False) -> dict:
    """建/复用会话，设置状态栏标记和窗口选项，返回工作窗口信息。

    正常路径不建控制 pane：工作窗口的第 0 格就是普通任务 pane（@agent_state=idle），
    可以直接分配。只有带外通道不可用时，_tmux_enter_control 才另建一个独立窗口放
    控制 pane；这里负责在重连时把已有的控制窗找回来（没有就留空）。

    建会话、set-option、prefix、工作窗口选项合并成一条普通 shell 命令：旧实现每条
    各付一次 SETTLE + 轮询，实测 13 条串行要 6~8 秒，是 open_local_tab 慢的主因。"""
    q = shlex.quote(sess)
    work_name = _tmux_work_name(tag, temp)
    qwork = shlex.quote(work_name)
    qowner = shlex.quote(owner)
    options = [
        ("renumber-windows", "off"),
        ("status", "on"),
        # 会话级，不改 global：人手动滚屏/选 pane 的体验只在这个会话里生效。
        ("mouse", "on"),
        ("status-left", TMUX_STATUS_SENTINEL),
        ("status-right", TMUX_PANE_MARK),
        ("status-right-length", "30"),
        ("status-interval", "1"),
        ("window-status-current-format", TMUX_CURRENT_FORMAT),
        ("window-status-format", TMUX_INACTIVE_FORMAT),
        ("automatic-rename", "off"),
    ]
    critical = {"status-right", "window-status-current-format", "status-left",
                "window-status-format"}
    # 会话是共享的：归属只看窗口/ pane 级 @agent_owner。会话级 @agent_owner 会被别的
    # 客户端覆盖，不再设置，也不再拿它判断“这个会话是谁的”。
    fmt = ("#{window_id}|#{window_index}|#{window_name}|"
           "#{@agent_window}|#{@agent_owner}")
    # dashboard 的状态文件在 tmux 主机上；WSL 里的 tmux 和 SSH 主机都走固定的
    # /tmp 路径。只有本身份的第一个工作窗口用第 0 格做 dashboard。
    dash_expr = _tmux_dash_expr(
        s, {"wsl": bool(shell.get("host_wsl") or shell.get("tmux_wsl"))}, owner,
        work_name)
    # Early dashboard: an existing work window whose only pane is an idle shell gets
    # its dashboard inside this same round trip, instead of waiting for the first
    # progress. New sessions/windows already start one below. The switch restores the
    # old on-demand behaviour.
    early_dash = ""
    if _tmux_early_dashboard():
        shells = "|".join(sorted(TMUX_SHELLS))
        early_dash = (
            "if [ \"$kc_dash\" = 0 ] && [ -z \"$kc_hasdash\" ]; then "
            "kc_n=$(tmux list-panes -t \"$wid\" -F '#{pane_id}' 2>/dev/null "
            "| awk 'END{print NR+0}'); "
            "kc_cm=$(tmux display-message -p -t \"$p\" "
            "'#{pane_current_command}|#{pane_in_mode}' 2>/dev/null); "
            "kc_state=$(tmux show-options -p -t \"$p\" @agent_state 2>/dev/null); "
            "kc_cmd=${kc_cm%%|*}; kc_mode=${kc_cm#*|}; kc_shell=0; "
            "case \"$kc_cmd\" in " + shells + ") kc_shell=1 ;; esac; "
            "if [ \"$kc_n\" = 1 ] && [ \"$kc_shell\" = 1 ] "
            "&& [ \"$kc_mode\" = 0 ] "
            "&& { [ -z \"$kc_state\" ] "
            "|| [ \"$kc_state\" = \"@agent_state idle\" ]; }; then "
            "kc_dash=1; fi; fi; ")
    parts = []
    if not exists:
        parts.append(f"tmux new-session -d -s {q} -n {qwork} "
                     "|| printf 'KCNEWFAIL\\n'")
    # A pane settles history-limit when it is born, so raise it before any window or
    # pane this session will create below, not after.
    parts.append(_tmux_history_ensure(q))
    parts += [
        f"tmux set-option -t {q} {shlex.quote(name)} {shlex.quote(value)} "
        f"|| printf 'KCFAIL:%s\\n' {shlex.quote(name)}"
        for name, value in options]
    parts += [
        "printf '\\nKCPREFIX\\n'; tmux show-options -g prefix",
        # 判定当前活动 pane 是不是本客户端自己的：只有自己的 pane 才允许把焦点跟到
        # 新建的窗口上。别的客户端 / 用户手工开的 pane 上绝不抢焦点。
        f"kc_cur=$(tmux display-message -p -t {q} '#{{pane_id}}' 2>/dev/null); "
        "kc_agent=0; "
        "case \"$(tmux show-options -p -t \"$kc_cur\" @agent_state 2>/dev/null)\" in "
        f"@agent_state*) [ \"$(tmux show-options -p -t \"$kc_cur\" @agent_owner "
        f"2>/dev/null)\" = \"@agent_owner {owner}\" ] && kc_agent=1 ;; esac; "
        # 工作窗口：优先认领名字已经是新格式的那个；其次任何带自己 owner 的
        # work 窗口（旧名字，稍后会就地改名）；旧版本没有窗口级 owner，则按名字
        # 认领（名字里含本客户端的 prefix 和 tag，不会和别的身份撞）。
        "wid=$(tmux list-windows -t " + q
        + " -F '#{window_id}|#{window_name}|#{@agent_window}|#{@agent_owner}' "
        + f"2>/dev/null | awk -F'|' '$3==\"{TMUX_WORK_KIND}\" "
        + f"&& $4==\"{owner}\" && $2==\"{work_name}\"{{print $1; exit}}'); "
        "[ -n \"$wid\" ] || wid=$(tmux list-windows -t " + q
        + " -F '#{window_id}|#{window_name}|#{@agent_window}|#{@agent_owner}' "
        + f"2>/dev/null | awk -F'|' '$3==\"{TMUX_WORK_KIND}\" "
        + f"&& $4==\"{owner}\"{{print $1; exit}}'); "
        "[ -n \"$wid\" ] || wid=$(tmux list-windows -t " + q
        + " -F '#{window_id}|#{window_name}|#{@agent_window}|#{@agent_owner}' "
        + f"2>/dev/null | awk -F'|' '$3==\"{TMUX_WORK_KIND}\" && $4==\"\" "
        + f"&& $2==\"{work_name}\"{{print $1; exit}}'); "
        "[ -n \"$wid\" ] || wid=$(tmux list-windows -t " + q
        + " -F '#{window_id}|#{window_name}|#{@agent_owner}' "
        + f"2>/dev/null | awk -F'|' '$3==\"\" && $2==\"{work_name}\""
        "{print $1; exit}'); "
        "new=0; "
        f"fresh={'0' if exists else '1'}; "
        # 末尾的冒号让 tmux 把窗口追加到会话末尾。只给会话名时，在用户配置了
# `base-index 1` 且 renumber-windows off 的机器上，窗口数一多就会报
# “index N in use”，第二个客户端/第五个并发任务直接建不出窗口。
        "[ -n \"$wid\" ] || { wid=$(tmux new-window -d -t " + q + f": -n {qwork} "
        "-P -F '#{window_id}'); new=1; }; "
        "[ -n \"$wid\" ] || printf 'KCNOWIN\\n'; "
        # new-window 失败时 wid 为空；空 target 会落到“当前窗口”上，可能误标别的
        # 客户端 / 用户的窗口。后续所有按 wid 的操作都包在非空判断里。
        "if [ -n \"$wid\" ]; then "
        "tmux set-option -w -t \"$wid\" automatic-rename off 2>/dev/null; "
        f"tmux set-option -w -t \"$wid\" @agent_window {TMUX_WORK_KIND} 2>/dev/null; "
        f"tmux set-option -w -t \"$wid\" @agent_owner {qowner} 2>/dev/null; "
        "p=$(tmux list-panes -t \"$wid\" -F '#{pane_id}|#{pane_index}' 2>/dev/null "
        "| awk -F'|' '$2==\"0\"{print $1; exit}'); "
        # 用户的 tmux 配置可能把 pane-base-index 设成 1（oh-my-tmux 就是这样）；
        # 找不到编号 0 时取第一个 pane —— 它仍然是“第 0 格”，只是编号随配置偏移。
        "[ -n \"$p\" ] || p=$(tmux list-panes -t \"$wid\" -F '#{pane_id}' "
        "2>/dev/null | head -1); "
        "[ -n \"$p\" ] || printf 'KCNOPANE\\n'; "
        # 新建会话 / 新建窗口的第 0 格是本服务器创建的 dashboard：标记后立即启动
        # 渲染循环。已有窗口只迁移 control 标记，用户自己的 pane 绝不碰；缺
        # dashboard 的已有窗口由下一次 live 快照补齐。本身份已经有唯一 dashboard
        # 时这里绝不新建：后来的工作窗口全部是任务格。
        "if [ -n \"$p\" ]; then kc_dash=0; "
        "kc_hasdash=$(tmux list-panes -s -t " + q
        + " -F '#{@agent_state}|#{@agent_owner}|#{@agent_dash}"
        "|#{@agent_ctrl_borrowed}' 2>/dev/null | awk -F'|' -v o=" + qowner + " "
        "'($1==\"dashboard\" && ($2==\"\" || $2==o)) "
        "|| ($1==\"control\" && ($2==\"\" || $2==o) "
        "&& ($3!=\"\" || $4==\"1\")){print 1; exit}'); "
        "if [ -z \"$kc_hasdash\" ] && { [ \"$new\" = 1 ] || [ \"$fresh\" = 1 ]; }; "
        "then kc_dash=1; fi; "
        + early_dash
        + "if [ \"$kc_dash\" = 1 ]; then "
        + _tmux_dash_start('"$p"', dash_expr, owner, int(time.time()))
        + "; printf 'KCDASHPANE|%s|%s|' \"$wid\" \"$p\"; "
        "tmux display-message -p -t \"$p\" "
        "'#{pane_left}|#{pane_top}|#{pane_width}|#{pane_height}'; fi; fi; "
        "fi; "
        # 旧状态迁移：老版本把工作窗口第 0 格标成 control，现在它只是普通任务 pane。
        # 只改自己 owner 的工作窗口里带 control 标记的 pane；用户的 pane（没有标记）和
        # 别的客户端的窗口绝不碰。旧版本的 pane 也没有 pane 级 owner，顺手补上。
        "for w in $(tmux list-windows -t " + q
        + " -F '#{window_id}|#{@agent_window}|#{@agent_owner}' "
        + f"2>/dev/null | awk -F'|' '$2==\"{TMUX_WORK_KIND}\" && $3==\"{owner}\""
        "{print $1}'); do "
        # 借出去的 dashboard 也是 state=control，但它在工作窗里且带
        # @agent_dash/@agent_ctrl_borrowed；只迁移真正的旧 control pane。
        "for cp in $(tmux list-panes -t \"$w\" -F "
        "'#{pane_id}|#{@agent_state}|#{@agent_dash}|#{@agent_ctrl_borrowed}' "
        "2>/dev/null | awk -F'|' '$2==\"control\" && $3==\"\" "
        "&& $4!=\"1\"{print $1}'); do "
        "tmux set-option -p -t \"$cp\" @agent_state idle 2>/dev/null; "
        f"tmux set-option -p -t \"$cp\" @agent_owner {qowner} 2>/dev/null; done; "
        "for ap in $(tmux list-panes -t \"$w\" -F "
        "'#{pane_id}|#{@agent_state}|#{@agent_owner}' 2>/dev/null "
        "| awk -F'|' '$2!=\"\" && $3==\"\"{print $1}'); do "
        f"tmux set-option -p -t \"$ap\" @agent_owner {qowner} 2>/dev/null; done; done; "
        # 独立控制窗（只可能由降级路径建立）：只找自己 owner 的，别的客户端的控制窗
        # 不认领也不回收。找回来时校准它的 pane id。
        "cwid=$(tmux list-windows -t " + q
        + " -F '#{window_id}|#{@agent_window}|#{@agent_owner}' "
        + f"2>/dev/null | awk -F'|' '$2==\"{TMUX_CONTROL_KIND}\" "
        + f"&& $3==\"{owner}\"{{print $1; exit}}'); "
        "cp=''; "
        "if [ -n \"$cwid\" ]; then "
        # 只认领已标 control 且 owner 是自己的 pane：用户可能在我们创建的控制窗里又
        # split 了自己的 pane，活动 pane 未必还是控制 pane，不能凭“在控制窗里”就接管。
        "cp=$(tmux list-panes -t \"$cwid\" -F "
        "'#{pane_id}|#{pane_active}|#{@agent_state}|#{@agent_owner}' 2>/dev/null "
        + f"| awk -F'|' '$3==\"control\" && $4==\"{owner}\" "
        + "$2==\"1\"{print $1; exit}'); "
        "[ -n \"$cp\" ] || cp=$(tmux list-panes -t \"$cwid\" -F "
        "'#{pane_id}|#{@agent_state}|#{@agent_owner}' 2>/dev/null "
        + f"| awk -F'|' '$2==\"control\" && $3==\"{owner}\"{{print $1; exit}}'); "
        "[ -n \"$cp\" ] && tmux set-option -p -t \"$cp\" "
        f"@agent_state {TMUX_CONTROL_STATE} 2>/dev/null; "
        "fi; "
        # 焦点跟到新工作窗口：只有创建前焦点在本客户端自己的 pane 上才切。
        "[ -n \"$wid\" ] && [ \"$new\" = 1 ] && [ \"$kc_agent\" = 1 ] "
        "&& tmux select-window -t \"$wid\"; "
        "printf '\\nKCCONTROL|%s|%s|' \"$cwid\" \"$cp\"; "
        "if [ -n \"$cwid\" ] && [ -n \"$cp\" ]; then "
        "tmux display-message -p -t \"$cp\" "
        "'#{pane_left}|#{pane_top}|#{pane_width}|#{pane_height}'; fi; "
        f"printf '\\nKCWORK|%s\\n' \"$wid\"; "
        f"printf '\\nKCWINDOWS\\n'; tmux list-windows -t {q} -F '{fmt}'; true",
    ]
    out = await _tmux_plain_run(p, s, shell, "; ".join(parts), TMUX_SHELL_TIMEOUT)
    body = [ANSI.sub("", ln).strip() for ln in out["body"]]
    if any(ln == "KCNOWIN" for ln in body):
        raise RuntimeError("tmux 工作窗口创建失败："
                           + (" / ".join(body[-2:]) or "no output"))
    if any(ln == "KCNOPANE" for ln in body):
        raise RuntimeError("tmux 工作窗口里找不到可用 pane；不进入 tmux 模式。"
                           + (" " + " / ".join(body[-2:]) if body else ""))
    failed = {ln.split(":", 1)[1] for ln in body if ln.startswith("KCFAIL:")}
    bad = sorted(failed & critical)
    if bad:
        raise RuntimeError(f"tmux set-option {bad[0]} 失败："
                           + (" / ".join(body[-2:]) or "no output"))
    prefix = _tmux_parse_prefix(_tmux_section(body, "KCPREFIX", "KCWINDOWS"))
    if not prefix or _tmux_key_bytes(prefix) is None:
        raise RuntimeError("读不到可用的 tmux prefix（tmux show-options -g prefix）；"
                           "无法安全地切回控制 pane，因此不进入 tmux 模式。")
    windows = _tmux_parse_windows(_tmux_section(body, "KCWINDOWS"))
    claimed = next((ln.split("|", 1)[1].strip() for ln in body
                    if ln.startswith("KCWORK|")), "")
    # 旧版本的工作窗口名字可能是硬编码的 work。认领后按新格式就地改名：只动
    # owner 是自己的 work 窗口；别的客户端和用户窗口只用来避开重名。已经符合
    # 新格式的名字保持原样，所以这一步是幂等的，正常重连不会反复 rename。
    renames = _tmux_work_renames(windows, owner, work_name, claimed or None)
    if renames:
        rename_script = "; ".join(
            f"tmux rename-window -t {shlex.quote(wid)} {shlex.quote(name)}"
            for wid, name in renames)
        rename_script += (f"; printf '\\nKCWINDOWS\\n'; "
                          f"tmux list-windows -t {q} -F '{fmt}'")
        with contextlib.suppress(Exception):
            renamed = await _tmux_plain_run(p, s, shell, rename_script,
                                            TMUX_SHELL_TIMEOUT)
            after = _tmux_parse_windows(_tmux_section(
                [ANSI.sub("", ln).strip() for ln in renamed["body"]],
                "KCWINDOWS"))
            if after:
                windows = after
    claimed_win = next((w for w in windows if w["id"] == claimed), None)
    if claimed_win is None:
        claimed_win = next(iter(_tmux_work_windows(windows, owner)), None)
    actual_work_name = (claimed_win["name"] if claimed_win is not None
                        else work_name)
    line = next((ln for ln in body if ln.startswith("KCCONTROL|")), "")
    fields = line.split("|")
    fresh = {"session": sess, "owner": owner, "prefix": prefix,
             "work_name": actual_work_name, "work_base": work_name,
             "created": not exists,
             "control_name": None, "control_window": None,
             "control_index": None, "control_pane": None, "control_rect": None,
             "control_borrowed": False}
    # 新建 dashboard 时顺手把 pane id 与几何记下来：万一带外通道在第一次 live
    # 查询之前就挂了，降级路径仍能直接借用它，而不是先建一个控制窗。
    dash_line = next((ln for ln in body if ln.startswith("KCDASHPANE|")), "")
    if dash_line:
        dash_fields = dash_line.split("|")
        if len(dash_fields) >= 7:
            try:
                dash_rect = [int(dash_fields[i] or 0) for i in range(3, 7)]
            except ValueError:
                dash_rect = None
            dash_win = next((w for w in windows
                             if w["id"] == dash_fields[1]), None)
            if dash_win is not None and dash_fields[2]:
                fresh.update({
                    "dashboard_window": dash_win["id"],
                    "dashboard_pane": dash_fields[2],
                    "dashboard_name": dash_win["name"],
                    "dashboard_index": int(dash_win["index"] or 0),
                    "dashboard_rect": dash_rect,
                    "dashboard_dash": dash_expr})
    if len(fields) >= 7 and fields[1] and fields[2]:
        cwid, pane = fields[1], fields[2]
        try:
            rect = [int(fields[3] or 0), int(fields[4] or 0),
                    int(fields[5] or 0), int(fields[6] or 0)]
        except ValueError:
            rect = None
        win = next((w for w in windows if w["id"] == cwid), None)
        if win is not None:
            fresh.update({"control_name": win["name"], "control_window": cwid,
                          "control_index": int(win["index"] or 0),
                          "control_pane": pane, "control_rect": rect})
    return fresh


async def _tmux_attach(p: Page, s: dict, shell: dict, tm: dict) -> bool:
    """把 tab 常驻 attach 到会话。attach 之后 tab 的前台进程不再返回，这是正常状态。"""
    data = await p.call("read", s["id"])
    if _tmux_status_line(data):
        return True
    if not _at_prompt(data):
        raise RuntimeError("tab 当前不在干净 shell 提示符上，无法安全 attach tmux；"
                           "没有键入任何东西。")
    sess = shlex.quote(tm["session"])
    if shell.get("kind") in ("powershell", "cmd") or shell.get("tmux_wsl"):
        # Windows 上没有原生 tmux；tab 可能是 PowerShell/cmd，也可能就是 GitHub Bash
        # ——两种都得让 wsl.exe 去 attach，否则 shell 会报 command not found。
        cmd = f"wsl.exe -e env TMUX= tmux attach -t {sess}"
    else:
        cmd = f"env TMUX= tmux attach -t {sess}"
    await p.call("input", s["id"], cmd)
    await asyncio.sleep(TMUX_TYPE_GAP)
    await p.call("input", s["id"], "\r")
    loop = asyncio.get_running_loop()
    deadline = loop.time() + TMUX_ATTACH_WAIT
    delay = TMUX_POLL_FAST
    while loop.time() < deadline:
        await asyncio.sleep(delay)
        data = await p.call("read", s["id"])
        _tmux_read_geometry(data, tm)
        # 状态栏出现就说明 attach 成功。不再要求“控制 pane 在提示符上”：正常路径
        # 根本没有控制 pane，且重连时当前窗口的 pane 可能正跑着任务。第一条命令
        # 的安全判据由 _tmux_control_locked 自己负责，不靠这里预检。
        if _tmux_status_line(data):
            return True
        delay = _tmux_next_poll(delay)
    return False


def _scope_for_session(s: dict) -> dict:
    """The sharing scope a tab belongs to when no connect target was passed.

    A local tab shares one screen for the whole machine; an SSH tab shares the screen
    of that saved host. This fallback is for paths that only have the session record
    (`open_local_tab`, `_tab_for_run`, `install_tmux`); `_connect_tab` passes the
    resolved target.
    """
    if (s.get("protocol") or "").strip().lower() == "local":
        return {"scope": "local", "host_local_id": None,
                "address": None, "label": None}
    return {"scope": "host", "host_local_id": s.get("host_local_id"),
            "address": s.get("address"), "label": s.get("name")}


async def _tmux_enter_mode(p: Page, s: dict, tag: str | None,
                           temp: bool, scope: dict | None = None,
                           allow_join: bool = True, ask: bool = True) -> dict:
    """探测 tmux；旧版/缺失时在 tab 里询问一次（`ask=True`），确认后复用
    install_tmux 的安装流程，随后照常建/复用会话并 attach。

    询问被取消、安装失败或无法询问时返回 plain 降级结果（带 `gate` 供上层播报），
    绝不中断调用方的主任务。`ask=False` 给共享 tab 的恢复路径：那是 attach 既有
    会话，不在这里改主机上的 tmux。"""
    shell = await _ensure_shell(p, s)
    out = await _tmux_plain_run(p, s, shell, _tmux_probe_script(), TMUX_PROBE_TIMEOUT)
    info = _tmux_parse_probe(out["body"])
    if out["status"] != "done" or info is None:
        raise RuntimeError("tmux 探测没有返回可解析的结果"
                           + (f"（status={out['status']}）" if out["status"] != "done"
                              else ""))
    gate = _tmux_host_gate(info.get("version"))
    ask_note: dict | None = None
    if not gate["ok"]:
        # 未安装 / 版本过低 / 无法识别。`unknown` 问也没用，_tmux_gate_ask 会跳过。
        # 无法询问时原样回退到 0.5.13/0.5.14 的文本提示路径。
        decision = (await _tmux_gate_ask(p, s, shell, info, gate, scope)
                    if ask else None)
        suppressed = (decision.get("suppressed")
                      if isinstance(decision, dict) else None)
        if isinstance(suppressed, dict):
            # 只有 _tmux_gate_ask 确认“环境允许、纯被记录挡住”时才带回记录；
            # shell/提示符/已有承载等环境原因不会走到这里。
            key = _tmux_gate_host_key(scope, s)
            note = gate["note"]
            note = (f"{note}（{_tmux_ask_suppress_note(key, suppressed)}）"
                    if note else _tmux_ask_suppress_note(key, suppressed))
            gate = dict(gate, note=note, suppress=suppressed)
            return {"version": gate["version"], "state": None, "note": note,
                    "gate": gate}
        if decision is None:
            return {"version": gate["version"], "state": None, "note": gate["note"],
                    "gate": gate}
        if decision.get("decision") != "yes":
            return {"version": gate["version"], "state": None, "note": gate["note"],
                    "gate": gate, "ask": decision}
        info, ask_note = await _tmux_gate_install(p, s, shell, gate, scope, tag, temp)
        # 安装阶段会替换掉询问结局的文案；切 tab 失败的说明要跟着一起送达。
        focus_note = str(decision.get("focus_note") or "")
        if focus_note and ask_note.get("text"):
            ask_note["text"] = f"{ask_note['text']}；{focus_note}"
        if info is None:
            return {"version": gate["version"], "state": None, "note": gate["note"],
                    "gate": gate, "ask": ask_note}
    result = await _tmux_enter_loaded(p, s, shell, info, tag, temp, scope, allow_join)
    if ask_note is not None:
        result["ask"] = ask_note
    return result


async def _tmux_enter_loaded(p: Page, s: dict, shell: dict, info: dict,
                             tag: str | None, temp: bool,
                             scope: dict | None, allow_join: bool) -> dict:
    """门控通过（或刚安装完成）后的承载：建/复用会话并 attach。

    attach 成功、带外通道可用、且不是临时 tab 时，tab 在这里成为共享 tab：改名为
    tmux / tmux <地址> 并写 .shared。改名之前会再看一眼同名共享 tab 是否已被另一个
    agent 抢先建成；有就加入它并关掉自己刚建的这个（`allow_join=False` 时跳过这一步，
    那是 new_tab=true 的显式例外）。改名失败只放弃共享（没有共享标题就无法被别的
    身份按标题发现），不影响已经成功的 attach。临时 tab 永远不共享。"""
    # 主机是不是 WSL 得从执行端再确认一次：Windows 上 shell 本身就是 WSL bash 的
    # local tab 会让探测报"原生 Linux"，而本进程的 PATH 里没有 tmux。
    host_wsl = _tmux_host_wsl(s, shell, info)
    if info.get("wsl"):
        # Git Bash + WSL：从这里开始，凡是要跑 tmux 的脚本都得先过 wsl.exe；写进
        # shell 让 _tmux_plain_run 的每个出口都自动带上。
        shell = dict(shell, tmux_wsl=True)
    shell = dict(shell, host_wsl=host_wsl)
    if info["inside"]:
        return {"version": info["version"], "state": None,
                "error": "tab 已经在另一个 tmux client 里（不是本服务器启动的）；"
                         "为避免把按键打进用户的 pane，没有接管。请先 detach 或换一个 tab。"}
    sess, exists, owner = await _tmux_pick_session(p, s, shell, tag, temp)
    tm = await _tmux_configure(p, s, shell, sess, owner, exists, tag, temp)
    if not await _tmux_attach(p, s, shell, tm):
        if not exists:
            with contextlib.suppress(Exception):
                # 只清理刚由本服务器建出来的会话：会话是共享的，只要里面出现了任何
                # 不是本 owner 的 pane（另一个客户端、用户手开的），就绝不 kill。
                owner_q = shlex.quote(owner)
                await _tmux_plain_run(
                    p, s, shell,
                    "foreign=$(tmux list-panes -s -t " + shlex.quote(sess)
                    + " -F '#{@agent_owner}' 2>/dev/null | awk -v o=" + owner_q
                    + " '$0 != o {print; exit}'); "
                    "if [ -n \"$foreign\" ]; then printf 'KCFOREIGN\\n'; "
                    "else tmux kill-session -t " + shlex.quote(sess) + "; fi",
                    TMUX_SHELL_TIMEOUT)
        raise RuntimeError("tmux 会话已建好，但 attach 后读不到状态栏标记；"
                           "没有把它当成 tmux 模式，也没有继续键入。"
                           "read_terminal 可查看 tab 现在停在什么界面。")
    tm.update({"version": info["version"], "tag": tag, "temp": bool(temp),
               "wsl": bool(shell.get("host_wsl"))
                      or shell.get("kind") in ("powershell", "cmd"),
               "shell_kind": shell.get("kind"), "at": time.time()})
    _write_tmux(s["id"], tm)
    # Establish the out-of-band channel now, so the first command never pays for it
    # and the connect note can say whether orchestration will use the screen or not.
    kind, _why = None, ""
    with contextlib.suppress(Exception):
        kind, _why = await _tmux_oob_ready(p, s, tm)
    # Housekeeping on the way in: expired dashboard state files on the tmux host.
    # Only the out-of-band channel is used (the screen path types into a pane, which
    # housekeeping must never do); with no channel this is a silent no-op.
    gc_note = await _tmux_dash_gc(p, s, tm, kind)
    if not temp and tag and kind and _tmux_enabled():
        # 只有带外通道可用时才共享：屏幕通道会往共用的 tab 里键入，多个身份根本没法
        # 安全地轮流使用同一块屏。改名失败则不写 .shared，别的身份无从发现它。
        # 共享这一步整体 best-effort：attach 已经成功，不能因为写记录失败而报错。
        with contextlib.suppress(Exception):
            scope = scope or _scope_for_session(s)
            if allow_join:
                other = await _shared_take_over_existing(p, s, tag, scope)
                if other is not None:
                    # 改名前的二次判定：另一个 agent 抢先建成了同名共享 tab。加入它，
                    # 关掉自己刚建的这个，把 s 换成那个 tab，后续命令落在它上面。
                    s.clear()
                    s.update(other)
                    state = _read_tmux(other["id"], tag) or tm
                    return {"version": info["version"], "state": state,
                            "joined": True, "gc": gc_note,
                            "note": "已加入另一个 agent 抢先建成的共享 tmux tab"}
            base = _shared_scope_title(scope)
            current = _tab_title(s)
            title = current if _shared_title_matches(current, base) \
                else await _next_shared_title(p, base)
            renamed = title == current
            if not renamed:
                try:
                    await _rename_tab(p, s, title)
                except Exception:
                    renamed = False
                else:
                    renamed = True
            if renamed:
                _shared_join(s["id"], tag, scope, title)
                s["title"] = title
    return {"version": info["version"], "state": tm, "gc": gc_note, "note": ""}


async def _tmux_after_connect(p: Page, s: dict, tag: str | None,
                              temp: bool = False,
                              scope: dict | None = None,
                              allow_join: bool = True) -> dict:
    """连接/打开 tab 后的自动承载。任何失败都只报告，不让连接本身失败。

    `scope` 决定 attach 成功后 tab 是否有资格成为共享 tab：本地是 local，远程是
    _connect_tab 解析出的保存主机。未传时按 tab 自己的协议推断。`allow_join=False`
    表示调用方明确要一个独立 tab（new_tab=true），改名时不接管已有的共享 tab。"""
    if not _tmux_enabled():
        return {"enabled": False, "note": "TERMIUS_TMUX=off：tmux 自动承载已关闭"}
    # Any section proves the TAB is in tmux mode; the session-level fields are common.
    # The tag-specific read is preferred, but a tab whose record was written by another
    # identity (or an older test state under a different tag) must still be recognised
    # instead of being probed/attached a second time.
    state = _read_tmux(s["id"], None if temp else tag) or _read_tmux_any(s["id"])
    if state:
        with contextlib.suppress(Exception):
            await _tmux_oob_ready(p, s, state)
            state = (_read_tmux(s["id"], None if temp else tag)
                     or _read_tmux_any(s["id"]) or state)
        # 复用已有会话时也校准一次：状态文件里的 control_pane 可能指向早已被 kill 的
        # pane（降级过一次、之后又恢复），不校准就会在连接应答里报一个不存在的 pane。
        # 只在带外可用时做——校准本身要走带外 exec，屏幕通道下多这一次往返不值得。
        oob = state.get("oob") if isinstance(state.get("oob"), dict) else {}
        if oob.get("ok"):
            with contextlib.suppress(Exception):
                await _tmux_live(p, s, state)
                state = (_read_tmux(s["id"], None if temp else tag)
                         or _read_tmux_any(s["id"]) or state)
        return {"enabled": True, "version": state.get("version"), "state": state,
                "note": "已在 tmux 模式"}
    try:
        data = await p.call("read", s["id"])
        if _tmux_status_line(data):
            return {"enabled": True, "version": None, "state": None,
                    "error": "tab 已经在一个不由本服务器管理的 tmux client 里；没有接管。"}
        info = await _tmux_enter_mode(p, s, tag, temp,
                                      scope=scope or _scope_for_session(s),
                                      allow_join=allow_join)
        info["enabled"] = True
        return info
    except Exception as e:                  # 连接成功不能因为 tmux 失败而变成失败
        return {"enabled": True, "version": None, "state": None, "error": str(e)}


# ---------- joining a shared tmux tab ---------------------------------------
# 复用共享 tab 不需要打开 tab，也不需要读屏/键入：会话级字段从 .tmux 的任一节取，
# 自己的 <prefix>-<tag> 分节写进去，members 里加上自己。之后第一次跑命令时
# _tmux_alloc_locked 会自动建自己的工作窗口，所以这里没有任何建窗逻辑。

def _host_scope(target: dict, label: str | None = None) -> dict:
    """The host scope stored in .shared: saved-host id, address and label."""
    return {"scope": "host",
            "host_local_id": target.get("local_id"),
            "address": target.get("address"),
            "label": label or target.get("label")}


def _shared_candidate_shape(s: dict, local: bool, target: dict | None,
                            want: str, base: str) -> bool:
    """Protocol/host and title checks every shared candidate must pass (D4)."""
    if not s.get("connected"):
        return False
    if local:
        if (s.get("protocol") or "").strip().lower() != "local":
            return False
    elif target is None or not _session_is_for(s, target, want):
        return False
    return _shared_title_matches(_tab_title(s), base)


async def _shared_orphan_recover(p: Page, s: dict, tag: str,
                                 scope: dict) -> bool:
    """Turn a title-only candidate into a usable shared tab (D6).

    Termius gives a reconnected tab a new id, so both .shared and .tmux are gone while
    the tmux session is still there. Title alone is not proof -- a user may have
    renamed a tab to `tmux` -- so the out-of-band `has-session` has to pass first.
    Then the screen decides: a status bar means join as-is, a clean prompt means the
    tab was detached and must be re-attached before joining.
    """
    tm0 = {"session": TMUX_SESSION_DEFAULT}
    try:
        res = await _tmux_oob_run_raw(
            p, s, tm0,
            f"tmux has-session -t {shlex.quote(TMUX_SESSION_DEFAULT)}",
            min(float(TMUX_SHELL_TIMEOUT), 8.0))
    except (TmuxOobUnavailable, TmuxOobUnknown):
        return False
    if res.get("rc") != 0:
        return False
    try:
        data = await p.call("read", s["id"])
    except Exception:
        return False
    if _tmux_status_line(data):
        return await _shared_write_orphan_state(p, s, tag, tm0)
    if not _at_prompt(data):
        return False
    try:
        # 干净提示符：tab 已经 detach。_tmux_enter_mode 会重新 attach，并按 C2
        # 补写共享标题和 .shared。这个 tab 是外层已经选定的候选，不能再触发一次
        # “改名前的二次判定”，否则会绕回候选选择、形成递归。
        await _tmux_enter_mode(p, s, tag, False, scope=scope, allow_join=False,
                               ask=False)
    except Exception:
        return False
    return _read_shared(s["id"]) is not None


async def _shared_write_orphan_state(p: Page, s: dict, tag: str,
                                     tm0: dict) -> bool:
    """Reconstruct enough session-level state to join a still-attached orphan.

    prefix/version are read out-of-band; wsl is False by construction -- `has-session`
    just succeeded without a wsl.exe wrapper, so this tmux is reachable natively from
    the tab's protocol. shell_kind comes from the cache, never from a new probe.
    """
    try:
        out = await _tmux_oob_run(
            p, s, tm0, "tmux show-options -g prefix; tmux -V",
            min(float(TMUX_SHELL_TIMEOUT), 8.0))
    except (TmuxOobUnavailable, TmuxOobUnknown):
        return False
    if out.get("rc") != 0:
        return False
    prefix = _tmux_parse_prefix(out["body"])
    version = next((ln.strip() for ln in out["body"]
                    if ln.strip().startswith("tmux ")), None)
    shell = _read_shell(s["id"]) or {}
    owner = _tmux_owner(tag, False)
    work = _tmux_work_name(tag, False)
    now = time.time()
    tm = {"session": TMUX_SESSION_DEFAULT, "owner": owner, "prefix": prefix,
          "work_name": work, "work_base": work, "created": False,
          "control_name": None, "control_window": None, "control_index": None,
          "control_pane": None, "control_rect": None,
          "version": version, "wsl": False, "shell_kind": shell.get("kind"),
          "at": now,
          # has-session 刚刚成功，这就是一次可信的带外可用证据；缓存下来让 join
          # 的 _tmux_oob_ready 不再付第二次探测。
          "oob": {"kind": _tmux_oob_kind(s), "ok": True, "error": "",
                  "at": now, "retry_at": 0.0}}
    _write_tmux(s["id"], tm)
    return True


def _shared_shape_lists(sessions: list[dict], scope: dict,
                        target: dict | None, label: str | None, tag: str,
                        skip_members: bool = False
                        ) -> tuple[str, list[dict], list[dict]]:
    """(base title, record-backed candidates, title-only candidates), suffix-sorted.

    Selection order belongs to the caller. Record-backed tabs are preferred; a
    title-only orphan must still prove `has-session` before it is used."""
    base = _shared_scope_title(scope)
    local = _scope_is_local(scope)
    want = (label or "").strip().lower()
    shapes = [s for s in sessions
              if _shared_candidate_shape(s, local, target, want, base)]
    if skip_members:
        # open_local_tab 已经先问过“自己的空闲 tab”：成员在这里意味着那一步因为
        # busy/dirty/被别的身份持有而放弃了它，不能再从后门拿回来。
        shapes = [s for s in shapes if not _is_shared_member(s, tag)]

    def key(s: dict) -> tuple[int, str]:
        return (_shared_title_rank(_tab_title(s), base), s["id"])

    recorded = [s for s in shapes if _read_shared(s["id"]) is not None]
    orphans = [s for s in shapes if _read_shared(s["id"]) is None]
    return base, sorted(recorded, key=key), sorted(orphans, key=key)


async def _shared_candidate(p: Page, sessions: list[dict], scope: dict,
                            target: dict | None, label: str | None,
                            tag: str, skip_members: bool = False) -> dict | None:
    """The shared tab this identity should use, or None (D4).

    Record-backed candidates are preferred; a title-only orphan is tried only when its
    suffix is not larger than the best recorded candidate, and only in suffix order.
    """
    if not _tmux_enabled():
        return None
    base, recorded, orphans = _shared_shape_lists(
        sessions, scope, target, label, tag, skip_members=skip_members)
    best = recorded[0] if recorded else None
    for s in orphans:
        if best is not None \
                and _shared_title_rank(_tab_title(s), base) \
                > _shared_title_rank(_tab_title(best), base):
            break
        if await _shared_orphan_recover(p, s, tag, scope):
            return s
    return best


async def _join_shared_now(p: Page, s: dict, tag: str, scope: dict,
                           recover: bool = True) -> bool | None:
    """Join by records only: no typing, no screen read (D5).

    Returns True when this call created the claim, False when this identity already
    held it, None when the join failed. The OOB probe is the one thing that must work;
    its failure means the tab cannot be orchestrated without the screen channel, which
    a shared tab refuses, so the caller falls back to opening a new tab.

    `recover=False` is the rename-race probe: it deliberately joins only a tab whose
    cache is intact, so a new tab that is already attached is not yanked away from the
    naming step by a state-less sibling it never chose.
    """
    state = _read_tmux_any(s["id"])
    if state is None:
        # `.shared` is the membership proof; `.tmux` is a cache and may be lost.
        # Abandoning the tab here is what produced an unbounded series of
        # `tmux <host>-N` tabs all attached to the same session: the caller read this
        # None as "no shared tab" and opened another one. Rebuild the cache instead.
        # (A lost cache is a real state: _tmux_cleanup used to clear it even when the
        # kill-session it depended on failed, and Termius reconnect/cleanup can drop
        # per-tab files. See the rc check in _tmux_cleanup.)
        if not recover or _read_shared(s["id"]) is None:
            return None
        if not await _shared_orphan_recover(p, s, tag, scope):
            return None
        state = _read_tmux_any(s["id"])
        if state is None:
            return None
    was_member = _is_shared_member(s, tag)
    owner = _tmux_owner(tag, False)
    work = _tmux_work_name(tag, False)
    merged = {k: state[k] for k in TMUX_SESSION_KEYS if k in state}
    merged.update({"session": state.get("session"), "owner": owner, "tag": tag,
                   "temp": False, "work_name": work, "work_base": work,
                   "created": False, "control_name": None,
                   "control_window": None, "control_index": None,
                   "control_pane": None, "control_rect": None})
    _write_tmux(s["id"], merged)
    if _shared_join(s["id"], tag, scope, _tab_title(s)) is None:
        return None
    with _claims_mutex():
        held = _mine(_read_claim(s["id"]), tag)
        _write_claim(s["id"], tag=tag)
    kind, _why = await _tmux_oob_ready(p, s, merged)
    if not kind:
        # 回退到新 tab 前只清掉“这次加入”留下的痕迹：本来就在 members 里、或本来
        # 就持有 claim 的身份，不能因为一次失败的重复加入被踢出去。
        if not was_member:
            _shared_leave(s["id"], tag)
        if not held:
            with _claims_mutex():
                if _mine(_read_claim(s["id"]), tag):
                    _claim_path(s["id"]).unlink(missing_ok=True)
        return None
    return not held


def _shared_scope_same(rec: dict | None, scope) -> bool:
    """Whether a `.shared` record names the same local screen / saved host as `scope`."""
    if not isinstance(rec, dict):
        return False
    have, want = _scope_fields(rec), _scope_fields(scope)
    return (have["scope"] == want["scope"]
            and str(have["host_local_id"] or "") == str(want["host_local_id"] or "")
            and str(have["address"] or "").lower()
            == str(want["address"] or "").lower())


def _scope_target(scope: dict) -> dict | None:
    """The `_resolve_ref` target shape for a host scope, None for the local screen."""
    if _scope_is_local(scope):
        return None
    if not isinstance(scope, dict):
        return {"local_id": None, "address": str(scope), "label": None}
    return {"local_id": scope.get("host_local_id"),
            "address": scope.get("address"), "label": scope.get("label")}


async def _close_redundant_shared(p: Page, s: dict, tag: str) -> bool:
    """Close one duplicate shared tab by disconnecting its Termius view only.

    Deliberately not `_close_tab_now`: that runs `_tmux_cleanup(kill_session=True)`,
    which would kill this owner's task windows -- or the shared session itself -- while
    the tab we just joined is still using them. Closing the tab detaches this client;
    the tmux session and every other identity's panes keep running.
    """
    async with _tab_lock(s, shared=True):
        claim = _read_claim(s["id"])
        if claim and not _mine(claim, tag):
            return False                 # another identity is typing in it
        if _dirty_reason(s["id"]) or not s.get("connected"):
            return False
        await p.call("closeTab", s["id"])
    _forget_tab(s["id"])
    return True


async def _converge_shared_duplicates(p: Page, sessions: list[dict], scope: dict,
                                      keep: dict, tag: str) -> None:
    """Close redundant `tmux <host>-N` tabs of the scope we just joined.

    Best effort. Only a connected, scope-matched shared tab whose title carries a
    numeric suffix (rank >= 2) is eligible; the canonical `tmux <host>` tab is never
    closed. Closing one of these tabs only disconnects that Termius view: this path
    deliberately does NOT run `_tmux_cleanup`, so every window, pane and task --
    including the caller's own running command -- keeps running. A failure here must
    never fail the join that already succeeded.

    There is deliberately no "busy pane" test here. `tmux list-panes` describes the
    whole shared session: every attached tab reports the same panes, so a busy pane
    cannot tell one tab from another and would block convergence forever while any
    task (or the caller's own command) runs. The identity-level gate lives in
    `_close_redundant_shared`: an active claim held by another identity keeps that tab
    open, as do dirty/blocked and disconnected tabs."""
    base = _shared_scope_title(scope)
    if _shared_title_rank(_tab_title(keep), base) != 1:
        return          # only converge onto the canonical title, never away from it
    local = _scope_is_local(scope)
    target = _scope_target(scope)
    want = (scope.get("label") or "").strip().lower() \
        if isinstance(scope, dict) else ""
    dupes = [s for s in sessions
             if s["id"] != keep["id"]
             and _shared_title_rank(_tab_title(s), base) >= 2
             and _shared_candidate_shape(s, local, target, want, base)
             and _shared_scope_same(_read_shared(s["id"]), scope)]
    for s in dupes:
        try:
            await _close_redundant_shared(p, s, tag)
        except Exception:
            continue


async def _join_shared_tab(p: Page, sessions: list[dict], scope: dict,
                           target: dict | None, label: str | None,
                           tag: str, skip_members: bool = False
                           ) -> tuple[dict | None, bool]:
    """(the tab, whether this call created its claim); (None, False) means open one.

    Every existing candidate is tried, in suffix order, before the caller may open a
    tab. Trying only the first one is what let a missing cache on the base tab turn
    into a new `tmux <host>-N` on every call while sibling shared tabs were usable."""
    if not _tmux_enabled():
        return None, False
    _base, recorded, orphans = _shared_shape_lists(
        sessions, scope, target, label, tag, skip_members=skip_members)
    for s in recorded:
        created = await _join_shared_now(p, s, tag, scope)
        if created is not None:
            await _converge_shared_duplicates(p, sessions, scope, s, tag)
            return s, bool(created)
    # A title-only candidate is not proof of a shared tab: a user may have renamed a
    # tab to `tmux-4`. Keep the old rank guard, so one is tried only when it could
    # outrank the best record-backed candidate (or when there is none at all).
    best_rank = (_shared_title_rank(_tab_title(recorded[0]), _base)
                 if recorded else None)
    for s in orphans:
        if best_rank is not None \
                and _shared_title_rank(_tab_title(s), _base) > best_rank:
            break
        if not await _shared_orphan_recover(p, s, tag, scope):
            continue
        created = await _join_shared_now(p, s, tag, scope)
        if created is not None:
            await _converge_shared_duplicates(p, sessions, scope, s, tag)
            return s, bool(created)
    return None, False


async def _shared_take_over_existing(p: Page, s: dict, tag: str,
                                     scope: dict) -> dict | None:
    """改名前的二次判定：同名共享 tab 是否已被另一个 agent 抢先建成。

    返回那个已存在的 tab；None 表示没有可加入的，正常改名即可。候选只认两类：
    带 .shared 记录的，以及标题相符且 has-session 验证过的孤儿（`_shared_candidate`
    的判断）；用户手开的同名 tab 不会被当成共享 tab 接管。
    """
    try:
        sessions = await p.call("sessions")
    except Exception:
        return None
    candidates = [x for x in sessions if x["id"] != s["id"]]
    local = _scope_is_local(scope)
    target = None if local else {
        "local_id": scope.get("host_local_id") if isinstance(scope, dict) else None,
        "address": scope.get("address") if isinstance(scope, dict) else str(scope),
        "label": scope.get("label") if isinstance(scope, dict) else None}
    label = scope.get("label") if isinstance(scope, dict) else None
    other = await _shared_candidate(p, candidates, scope, target, label, tag)
    if other is None:
        return None
    if await _join_shared_now(p, other, tag, scope, recover=False) is None:
        return None
    # 加入成功后才关自己刚建的这个。关不掉也照样切换：共享优先，残留 tab 留给
    # open_local_tab 的收敛或 close_extra_tabs 处理，绝不让它反过来拖住命令。
    with contextlib.suppress(Exception):
        await _close_tab_now(p, s, tag)
    return other


def _tmux_note(info: dict | None) -> str:
    """connect_host / open_local_tab 返回给 agent 的一句话。"""
    if not info or not info.get("enabled"):
        return ""                      # TERMIUS_TMUX=off 属于配置细节，不反复播报
    ask = _tmux_ask_result(info)
    ask_text = (" " + ask["text"]) if ask is not None else ""
    if info.get("error"):
        return (" tmux: " + info["error"] + " 本次按 plain 模式继续。" + ask_text)
    if info.get("state"):
        st = info["state"]
        oob = st.get("oob") if isinstance(st.get("oob"), dict) else {}
        if oob.get("ok"):
            extra = " 带外通道已建立（编排不读终端画面）。"
        elif oob.get("kind"):
            extra = (" 带外通道已降级为屏幕通道"
                     + (f"：{str(oob.get('error'))[:OOB_DIAG_LIMIT]}"
                        if oob.get("error") else "")
                     + "。")
        else:
            extra = ""
        ctrl = st.get("control_pane")
        # 带外通道正常时控制 pane 不参与编排，报它只会误导：状态文件里那条记录可能
        # 指向早已被 kill 的 pane（_tmux_apply_control 要到下次 live 查询才清掉）。
        if oob.get("ok"):
            where = "带外通道承载，不需要控制 pane；"
        elif ctrl and st.get("control_borrowed"):
            where = (f"控制 pane {ctrl} 借用 dashboard（窗口 "
                     f"{st.get('control_name') or '?'}）；")
        else:
            where = (f"控制 pane {ctrl}（独立控制窗 {st.get('control_name') or '?'}）；"
                     if ctrl else "控制 pane 尚未建立（降级时才建）；")
        name = st.get("work_name") or "<client-prefix>-<session_tag>"
        gc = (info.get("gc") or "").strip()
        return (f" tmux={info.get('version') or 'ok'} 已承载：会话 {st['session']}，"
                + where
                + f"任务在 {name} 工作窗口的 pane 里并行执行（每窗 1 个 dashboard + 3 个任务 pane），"
                "带外不可用时优先借用主工作窗的 dashboard 作控制 pane，"
                "借不到才另建独立控制窗。" + extra + (f" {gc}" if gc else "")
                + ask_text)
    if ask_text:
        # 询问过但这次没有承载（取消/安装失败）：这条结局比版本门控原文更重要。
        return ask_text
    note = (info.get("note") or "").strip()
    if note:
        return " " + note
    if info.get("version"):
        return f" tmux={info['version']} 已安装但本次没有承载。"
    return " tmux=not installed；plain 模式照常可用。"


async def _tmux_ensure_attached(p: Page, s: dict, tm: dict) -> dict:
    """记录在，但 tab 可能因为 Termius 重连 / attach 被中断而回到普通 shell。
    只有确认停在干净提示符上才重新 attach，否则报错，绝不盲打。

    带外通道可用时先用 list-clients 判断展示端是否还挂着（不读屏）；只有确实没有
    client 时才走下面那套“干净提示符 + attach”的屏幕路径。"""
    kind, _why = await _tmux_oob_ready(p, s, tm)
    if kind:
        try:
            out = await _tmux_oob_run(
                p, s, tm,
                f"tmux list-clients -t {shlex.quote(tm['session'])} "
                "-F '#{client_pid}'", TMUX_SHELL_TIMEOUT)
            if out["rc"] == 0 and any(ln.strip() for ln in out["body"]):
                return tm
            if out["rc"] != 0:
                # tmux itself could not answer. Do not keep paying for a dead channel;
                # the screen path below can still re-attach this tab.
                detail = " / ".join(ln.strip() for ln in out["body"][-2:]
                                     if ln.strip())
                _tmux_oob_mark(s, tm, False, TmuxOobError(
                    category=OOB_CAT_REMOTE, command="tmux list-clients",
                    note=f"返回 rc={out['rc']}", raw=detail), kind)
        except TmuxOobUnavailable as e:
            _tmux_oob_mark(s, tm, False, e, kind)
        except TmuxOobUnknown:
            pass
    data = await p.call("read", s["id"])
    if _tmux_status_line(data):
        return tm
    if not _at_prompt(data):
        raise RuntimeError(f"tab {s['name']} 记录为 tmux 模式，但当前既没有 tmux 状态栏，"
                           "也不在干净提示符上；没有键入任何东西。"
                           "read_terminal 查看后重试，或重新 connect_host。")
    shell = await _ensure_shell(p, s)
    # 重新 attach 时不重新探测 WSL：tm 里记的就是这个 tab 的真相，重探一次反而可能
    # 因为 WSL 正在重启而得出相反的答案。
    shell = dict(shell, tmux_wsl=bool(tm.get("wsl")))
    async with _tab_lock(s, shared=True):
        data = await p.call("read", s["id"])
        if _tmux_status_line(data):
            return tm
        if not _at_prompt(data):
            raise RuntimeError("tab 在重新 attach 前被别的输入占用了；没有键入。")
        sess, exists, owner = await _tmux_pick_session(
            p, s, shell, tm.get("tag"), bool(tm.get("temp")))
        fresh = await _tmux_configure(p, s, shell, sess, owner, exists,
                                      tm.get("tag"), bool(tm.get("temp")))
        if not await _tmux_attach(p, s, shell, fresh):
            raise RuntimeError("重新 attach tmux 失败（读不到状态栏标记）；"
                               "没有继续键入。")
    kept = {}
    if tm.get("control_borrowed"):
        # configure 只认领独立控制窗；借出去的 dashboard 不在它的视野里。若不保留，
        # 一次 re-attach 就会丢掉 control 记录，随后可能重复建一个控制窗。
        kept = {k: tm.get(k) for k in
                (*_TMUX_CONTROL_KEYS, *_TMUX_DASH_KEYS)
                if tm.get(k) is not None}
    tm.update(fresh)
    if kept:
        tm.update(kept)
    tm.update({"version": tm.get("version"), "at": time.time()})
    _write_tmux(s["id"], tm)
    return tm


def _tmux_command_prompt(read: dict) -> bool:
    """True when the tmux client is sitting in its own `:` command prompt.

    A previous command-mode line that was never submitted leaves this open; typing the
    prefix and `:` into it again corrupts the line, so every later confirmation fails
    while side effects (new-window) still happen. Callers clear it first."""
    line = ANSI.sub("", read.get("prompt_line") or "").strip()
    return line.startswith(":")


async def _tmux_command_mode(p: Page, s: dict, tm: dict, command: str) -> None:
    """prefix + ':' 打开 tmux 自己的命令行。按键被 tmux 捕获，不会落进任何 pane，
    所以即使当前窗口正跑着 vim/构建，这条通道也是安全的。

    键入前先确认 client 不在一个已经打开的 tmux 命令提示符上（上一条命令没提交成功
    时它会一直留着）。Esc 取消它；清不掉就拒绝键入，绝不在错位的提示符上继续叠加
    字符——那正是 kcctl-* 窗口建出来却确认不了的原因。"""
    prefix = _tmux_key_bytes(tm.get("prefix") or "")
    if not prefix:
        raise RuntimeError("没有可用的 tmux prefix；不键入。")
    data = await p.call("read", s["id"])
    if _tmux_command_prompt(data):
        await p.call("input", s["id"], "\x1b")
        await asyncio.sleep(TMUX_TYPE_GAP)
        data = await p.call("read", s["id"])
        if _tmux_command_prompt(data):
            raise RuntimeError(
                "tab 停在 tmux 命令提示符上，Esc 也没能退出；没有继续键入。"
                "请用 read_terminal 查看，或先用 send_key 发 esc/ctrl-c 清理。")
    await p.call("input", s["id"], _tmux_key_text(prefix))
    await asyncio.sleep(0.05)
    await p.call("input", s["id"], ":")
    await asyncio.sleep(0.05)
    await p.call("input", s["id"], command)
    await asyncio.sleep(0.05)
    await p.call("input", s["id"], "\r")


async def _tmux_select_control(p: Page, s: dict, tm: dict,
                               pane: str) -> dict | None:
    """把焦点切到记录的控制 pane，返回确认后的读屏；确认不了返回 None。
    先试 prefix+窗口序号（少一次命令行往返），再发两次 tmux 命令行 select-pane
    ——序号可能被外部 renumber 改过。全程不键入任何 shell 命令。"""
    loop = asyncio.get_running_loop()
    index = tm.get("control_index")
    if isinstance(index, int) and 0 <= index <= 9:
        prefix = _tmux_key_bytes(tm.get("prefix") or "")
        if not prefix:
            raise RuntimeError("tmux prefix 无法解析；没有键入任何东西。")
        await p.call("input", s["id"], _tmux_key_text(prefix))
        await asyncio.sleep(TMUX_TYPE_GAP)
        await p.call("input", s["id"], str(index))
    for _attempt in range(2):
        await _tmux_command_mode(p, s, tm, f"select-pane -t {pane}")
        deadline = loop.time() + TMUX_SWITCH_WAIT
        delay = TMUX_POLL_FAST
        while loop.time() < deadline:
            await asyncio.sleep(delay)
            data = await p.call("read", s["id"])
            if _tmux_on_control(data, tm):
                return data
            delay = _tmux_next_poll(delay)
    return None


async def _tmux_create_control(p: Page, s: dict, tm: dict) -> dict:
    """带外通道不可用、且没有可借的 dashboard 时，懒建立独立控制窗并返回读屏。

    借用 dashboard 由 _tmux_borrow_dashboard 先尝试；这里只负责兜底。此刻 tab 的
    shell 正被 tmux attach 占用，敲 shell 命令只会落进某个 pane，所以建立动作只能
    走 tmux 自己的 command mode（prefix + ':'）——它不依赖任何 pane。
    控制窗用随机名字并立刻选中，再从状态栏把 pane id 读回来；读不到就报错，绝不
    向当前 pane 盲打。窗口标 @agent_window=control，不进工作窗口池，也不占主工作
    窗口的位置；带外恢复并稳定一个宽限期后由 _tmux_maybe_retire_control 回收。"""
    name = f"kcctl-{uuid.uuid4().hex[:8]}"
    owner = tm.get("owner") or _tmux_owner(tm.get("tag"), bool(tm.get("temp")))
    tm["owner"] = owner
    qowner = shlex.quote(owner)
    data = await p.call("read", s["id"])
    if not _tmux_status_line(data):
        raise RuntimeError("tab 已不在 tmux 界面里（状态栏标记消失）；"
                           "没有建立控制 pane，也没有键入任何东西。")
    await _tmux_command_mode(
        p, s, tm,
        f"new-window -d -n {name} ; select-window -t {name}")
    loop = asyncio.get_running_loop()
    deadline = loop.time() + TMUX_SWITCH_WAIT
    delay = TMUX_POLL_FAST
    pane = ""
    while loop.time() < deadline:
        await asyncio.sleep(delay)
        data = await p.call("read", s["id"])
        if _tmux_active_window(data) == name:
            pane = _tmux_active_pane(data) or ""
            if pane:
                break
        delay = _tmux_next_poll(delay)
    if not pane:
        # new-window 的副作用可能已经发生，但确认/标记没成功。删掉这个窗口再报错，
        # 不要留下无人认领的 kcctl-*。此刻命令通道本身可能不可用，所以是 best-effort
        # 并在错误里点名窗口。
        with contextlib.suppress(Exception):
            await _tmux_command_mode(
                p, s, tm, f"kill-window -t {shlex.quote(name)}")
        raise RuntimeError(
            f"无法确认新建的 tmux 控制窗（{name}）；已尝试删除该窗口，若仍残留请人工 "
            "kill-window。没有向任何 pane 键入命令。请用 read_terminal 查看 tab 当前界面。")
    # 新窗口只有一个 pane，刚才读到的活动 pane 就是它。标记同样走 command mode。
    # 窗口和 pane 都写 @agent_owner：共享会话里别的客户端据此避开它。
    await _tmux_command_mode(
        p, s, tm,
        f"set-option -w -t {name} @agent_window {TMUX_CONTROL_KIND} ; "
        f"set-option -w -t {name} @agent_owner {qowner} ; "
        f"set-option -p -t {pane} @agent_state {TMUX_CONTROL_STATE} ; "
        f"set-option -p -t {pane} @agent_owner {qowner}")
    tm.update({"control_name": name, "control_window": None,
               "control_index": None, "control_pane": pane,
               "control_rect": None, "control_borrowed": False})
    if s.get("id"):
        _write_tmux(s["id"], tm)
    return await p.call("read", s["id"])


async def _tmux_select_window_pane(p: Page, s: dict, tm: dict,
                                   window: str, pane: str) -> None:
    """用 tmux command mode 切到指定窗口的指定 pane。

    必须同时 select-window：select-pane 只改目标窗口内的活动格，目标窗口不是
    client 当前窗口时焦点不会跟过去。command mode 不依赖任何 shell pane，所以
    即使焦点正停在某个任务 pane 的程序上也不会把命令文字打进去。"""
    await _tmux_command_mode(
        p, s, tm,
        f"select-window -t {window} ; select-pane -t {pane}")


async def _tmux_borrow_dashboard(p: Page, s: dict, tm: dict) -> dict | None:
    """Try to use this identity's primary dashboard pane as the degraded control
    pane. Returns the post-switch screen read on success, None on any doubt.

    The borrow is deliberately conservative: the recorded pane must be the primary
    work window's dashboard, the status bar must confirm it is active, and the render
    loop must print two different heartbeat timestamps across a second. Only then is
    Ctrl-C sent (to that pane, which is our own loop). If anything is off we leave the
    pane untouched and let the caller fall back to a new control window.
    """
    if not _tmux_enabled():
        return None
    owner = tm.get("owner") or _tmux_owner(tm.get("tag"), bool(tm.get("temp")))
    pane = tm.get("dashboard_pane") or ""
    window = tm.get("dashboard_window") or ""
    name = tm.get("dashboard_name") or ""
    rect = tm.get("dashboard_rect")
    if not pane or not window or not name \
            or not isinstance(rect, (list, tuple)) or len(rect) != 4:
        return None
    # 只借主工作窗的 dashboard：客户端回收永远不关主工作窗，借出去的 pane 才安全。
    if name not in (tm.get("work_name"), tm.get("work_base")):
        return None
    data = await p.call("read", s["id"])
    if not _tmux_status_line(data):
        return None
    saved = {k: tm.get(k) for k in _TMUX_CONTROL_KEYS}
    tm.update({"control_window": window, "control_pane": pane,
               "control_name": name,
               "control_index": tm.get("dashboard_index"),
               "control_rect": list(rect), "control_borrowed": True})
    stopped = False
    try:
        await _tmux_select_window_pane(p, s, tm, window, pane)
        data = await p.call("read", s["id"])
        if _tmux_active_window(data) != name or _tmux_active_pane(data) != pane:
            raise RuntimeError("dashboard pane 没有成为活动 pane")
        if not _tmux_rect_fits_screen(data, tm):
            raise RuntimeError("dashboard pane 的几何信息已过期")
        loop = asyncio.get_running_loop()
        # 旧循环清屏那一帧可能暂时没有心跳，所以重试几次。v4 的变化驱动循环根本
        # 不打印心跳，这里会超时，借用随后保守放弃并回退到独立控制窗。
        deadline = loop.time() + 2.5
        first = None
        while True:
            data = await p.call("read", s["id"])
            if _tmux_active_window(data) != name \
                    or _tmux_active_pane(data) != pane:
                await _tmux_select_window_pane(p, s, tm, window, pane)
                data = await p.call("read", s["id"])
            first = _tmux_dash_heartbeat(data, tm)
            if first or loop.time() >= deadline:
                break
            await asyncio.sleep(0.2)
        if not first:
            raise RuntimeError("dashboard 渲染循环没有心跳")
        await asyncio.sleep(TMUX_DASH_BEAT_WAIT)
        deadline = loop.time() + 2.5
        second = first
        while True:
            data = await p.call("read", s["id"])
            value = _tmux_dash_heartbeat(data, tm)
            if value:
                second = value
            if second != first or loop.time() >= deadline:
                break
            await asyncio.sleep(0.2)
        if second == first:
            raise RuntimeError("dashboard 渲染循环的心跳没有变化")
        # 心跳证明前台就是我们的循环；用 tmux 定向发送 Ctrl-C，避免用户把 tmux
        # prefix 配成 C-c 时按键被 tmux 自己截走。
        await _tmux_command_mode(
            p, s, tm, f"send-keys -t {shlex.quote(pane)} C-c")
        stopped = True
        loop = asyncio.get_running_loop()
        deadline = loop.time() + TMUX_PROMPT_WAIT + 1.5
        delay = TMUX_POLL_FAST
        while True:
            await asyncio.sleep(delay)
            data = await p.call("read", s["id"])
            if _tmux_active_window(data) != name or _tmux_active_pane(data) != pane:
                await _tmux_select_window_pane(p, s, tm, window, pane)
                data = await p.call("read", s["id"])
            if _tmux_on_control(data, tm) \
                    and _at_prompt(_tmux_control_view(data, tm)):
                break
            if loop.time() >= deadline:
                raise RuntimeError("dashboard pane 没有回到 shell 提示符")
            delay = _tmux_next_poll(delay)
        qp = shlex.quote(pane)
        await _tmux_command_mode(
            p, s, tm,
            f"set-option -p -t {qp} @agent_state {TMUX_CONTROL_STATE} ; "
            f"set-option -p -t {qp} {TMUX_BORROWED_OPT} 1 ; "
            f"select-pane -t {qp} -T control")
        if s.get("id"):
            _write_tmux(s["id"], tm)
        data = await p.call("read", s["id"])
        if _tmux_on_control(data, tm):
            return data
        raise RuntimeError("借用后的 pane 没有通过控制 pane 判定")
    except Exception:
        # 只有真的停过循环才动这个 pane；否则它还在正常渲染，不能碰。
        if stopped:
            with contextlib.suppress(Exception):
                qp = shlex.quote(pane)
                await _tmux_command_mode(
                    p, s, tm,
                    f"set-option -p -t {qp} @agent_state "
                    f"{TMUX_DASHBOARD_STATE} ; "
                    f"set-option -p -t {qp} -u {TMUX_BORROWED_OPT} ; "
                    f"set-option -p -t {qp} -u @agent_dash ; "
                    f"set-option -p -t {qp} -u @agent_dash_ver ; "
                    f"select-pane -t {qp} -T dashboard")
            # 下一拍 live 快照发现 dashboard 没有 @agent_dash，会重新启动循环。
        for key in _TMUX_CONTROL_KEYS:
            if saved.get(key) is None:
                tm.pop(key, None)
            else:
                tm[key] = saved[key]
        return None


async def _tmux_enter_control(p: Page, s: dict, tm: dict) -> dict:
    """无条件切到控制 pane 并读屏确认。确认不了就报错；绝不把命令盲打进当前 pane。
    返回最后一次读屏结果：调用方可以直接用它做“控制 pane + 提示符”判定，省掉一次
    CDP 读（正常路径只读一次）。

    控制 pane 只在降级路径存在。记录里没有（或记录里的 pane 已经被 kill）时，先
    尝试借用本身份主工作窗的 dashboard（_tmux_borrow_dashboard）；借不到才用 tmux
    command mode 另建一个独立控制窗。两条路都不依赖任何 shell pane，也不会把命令
    敲进用户正在用的窗口。

    切换用 select-pane：tmux 会自动把该 pane 所在窗口设为当前窗口，一条命令就够。
    控制 pane 所在窗口的序号在 0-9 时仍先用 prefix+数字快速切窗（少一次命令行往返），
    随后照样发 select-pane —— 切窗只保证窗口对，不保证焦点落在第 0 格。"""
    data = await p.call("read", s["id"])
    if tm.get("control_pane") and _tmux_on_control(data, tm):
        return data
    if not _tmux_status_line(data):
        raise RuntimeError("tab 已不在 tmux 界面里（状态栏标记消失）；没有键入任何东西。")
    pane = tm.get("control_pane")
    if pane:
        switched = await _tmux_select_control(p, s, tm, pane)
        if switched is not None:
            return switched
        # 记录里的 pane 可能已被用户 kill（控制 pane 本来就是可牺牲的）。清掉旧记录
        # 后重建，而不是对着一具尸体反复切。
        _tmux_clear_control(tm)
        if s.get("id"):
            _write_tmux(s["id"], tm)
    # 先借本身份的 dashboard；只有确实借不到时才退回独立控制窗。
    borrowed = await _tmux_borrow_dashboard(p, s, tm)
    if borrowed is not None:
        return borrowed
    data = await _tmux_create_control(p, s, tm)
    if _tmux_on_control(data, tm):
        return data
    seen = f"{_tmux_active_window(data) or 'unknown'} / {_tmux_active_pane(data) or 'unknown'}"
    raise RuntimeError(f"无法确认已切到新建的控制 pane（状态栏当前显示 {seen!r}）；"
                       "没有向任何 pane 键入命令。请人工确认 tab 后重试。")


async def _tmux_clear_control_input(p: Page, s: dict, tm: dict) -> dict | None:
    """清掉控制 pane 输入行上的残留文字，返回清空后的读屏；清不掉（真有程序占着
    控制 pane）返回 None。只发行编辑键、绝不发回车，所以不可能执行残留内容。"""
    await p.call("input", s["id"], TMUX_CLEAR_INPUT)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + TMUX_PROMPT_WAIT
    delay = TMUX_POLL_FAST
    while True:
        await asyncio.sleep(delay)
        data = await p.call("read", s["id"])
        _tmux_read_geometry(data, tm)
        if not _tmux_on_control(data, tm):
            return None
        if _at_prompt(_tmux_control_view(data, tm)):
            return data
        if loop.time() >= deadline:
            return None
        delay = _tmux_next_poll(delay)


async def _tmux_control_inband_locked(p: Page, s: dict, tm: dict, script: str,
                                      timeout: int = TMUX_SHELL_TIMEOUT,
                                      readonly: bool = False) -> dict:
    """在控制 pane 里跑一条 tmux 命令。调用方必须已持有 tab 锁。

    readonly=True 只用于 capture-pane / display-message / list-*：仍然确认“活动 pane
    就是控制 pane、控制 pane 在提示符上”，但不付 SETTLE 双读——这些命令不改任何状态，
    控制 pane 的画面变化（状态栏、任务 pane 的活动标记）不影响它们。写命令保持原来的
    三项检查，判据不满足就报错、绝不键入。

    用「开始标记 + kcrc 结束标记」从整屏提取输出，不靠提示符、也不靠 echo 行号：
    换行/滚动/状态栏都不会影响完成判据（坑 B）。"""
    if _read_shared(s["id"]) is not None:
        # 共享 tab 的画面是所有身份共用的：控制 pane 里的一次键入会落在所有人眼前，
        # 也无法保证另一个身份不会在同一块屏上同时操作。宁可拒绝，也不静默降级。
        raise RuntimeError(
            "共享 tab 不能走屏幕通道；带外通道不可用时请用 new_tab=true 单独开 "
            "tab。")
    data = await _tmux_enter_control(p, s, tm)
    _tmux_read_geometry(data, tm)
    if not _tmux_on_control(data, tm):
        raise RuntimeError("控制 pane 确认失败；没有键入。")
    if not _tmux_rect_fits_screen(data, tm):
        raise RuntimeError("控制 pane 几何与画面不一致；没有键入。")
    view = _tmux_control_view(data, tm)
    if not _at_prompt(view):
        # 上一条控制命令的结束标记可能先于提示符重绘被读到。先等提示符出现。
        loop = asyncio.get_running_loop()
        deadline = loop.time() + TMUX_PROMPT_WAIT
        delay = TMUX_POLL_FAST
        while not _at_prompt(view) and loop.time() < deadline:
            await asyncio.sleep(delay)
            delay = _tmux_next_poll(delay)
            data = await p.call("read", s["id"])
            _tmux_read_geometry(data, tm)
            if not _tmux_on_control(data, tm):
                data = await _tmux_enter_control(p, s, tm)
                _tmux_read_geometry(data, tm)
                if not _tmux_on_control(data, tm):
                    raise RuntimeError("控制 pane 确认失败；没有键入。")
            view = _tmux_control_view(data, tm)
        if not _at_prompt(view):
            # 控制 pane 里可能残留一条已键入、未执行的命令（用户手敲了一半，或正文与
            # 回车之间被外部切 pane 撞开）。shell 会把光标停在这行文字上，_at_prompt
            # 永远为假；先清掉这行再继续。清不掉说明真有程序占着控制 pane，仍然拒绝。
            data = await _tmux_clear_control_input(p, s, tm)
            if data is None:
                raise RuntimeError("控制 pane 当前不在 shell 提示符上（有程序在里面运行？）；"
                                   "没有键入。任务 pane 不受影响。")
            _tmux_read_geometry(data, tm)
            view = _tmux_control_view(data, tm)
            if not _at_prompt(view):
                raise RuntimeError("控制 pane 当前不在 shell 提示符上（有程序在里面运行？）；"
                                   "没有键入。任务 pane 不受影响。")
    if not _tmux_rect_fits_screen(data, tm):
        raise RuntimeError("控制 pane 几何与画面不一致；没有键入。")
    if not readonly:
        await asyncio.sleep(SETTLE)
        again = await p.call("read", s["id"])
        _tmux_read_geometry(again, tm)
        again_view = _tmux_control_view(again, tm)
        # 状态栏可能因任务 pane 的活动标记而变，比较时先去掉它；裁剪后相邻任务
        # pane 的输出也不会被误当成控制 pane 画面变化。
        if not _tmux_on_control(again, tm) \
                or not _tmux_rect_fits_screen(again, tm) \
                or _tmux_strip(_clean(again_view["lines"])) \
                != _tmux_strip(_clean(view["lines"])) \
                or _tmux_cursor_row(again) != _tmux_cursor_row(data) \
                or not _at_prompt(again_view):
            raise RuntimeError("控制 pane 画面仍在变化；没有键入。")
    mark = _rc_mark()
    start = f"KCS-{mark}"
    # 控制命令自己的几何行放在结束标记之后：轮询先拿它校准裁剪范围，再按控制 pane
    # 的列匹配开始/结束标记；正文（start..mark）里不会混进这一行。
    wrapped = (f"printf '\\n{start}\\n'; " + _with_rc_posix(script, mark)
               + "; " + TMUX_GEOM_CMD)
    # 正文和回车必须在同一次 input 里送达：两次输入之间的空档正是外部切窗插进来
    # 的窗口，回车会落到别的 pane，控制 pane 留下半条未执行的命令。
    await p.call("input", s["id"], wrapped + "\r")
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    delay = TMUX_POLL_FAST
    while loop.time() < deadline:
        await asyncio.sleep(delay)
        data = await p.call("read", s["id"])
        _tmux_read_geometry(data, tm)
        view = _tmux_control_view(data, tm)
        got = _tmux_extract(_clean(view["lines"]), start, _rc_re(mark))
        if got is not None:
            body, rc = got
            return {"status": "done", "rc": rc, "body": _tmux_strip(body)}
        delay = _tmux_next_poll(delay)
    raise RuntimeError(f"tmux 控制命令未完成（{timeout}s 内没等到结束标记）；"
                       "没有继续键入。用 read_terminal / tmux_status 查看控制 pane。")


async def _tmux_control_locked(p: Page, s: dict, tm: dict, script: str,
                               timeout: int = TMUX_SHELL_TIMEOUT,
                               readonly: bool = False,
                               retire: bool = True) -> dict:
    """编排命令的统一入口：带外优先，屏幕路径只在带外建不起来时兜底。

    带外通道只在建立时失败才算“没发出去”，可以安全地改走屏幕；如果命令已经发出、
    通道才断，写命令绝不重放（可能执行两次），readonly 命令才允许兜底。返回字典带
    degraded=True 时，调用方要把“已降级”带回给 agent。

    成功走带外后顺手检查临时控制窗是否该回收（retire=True）。live 快照的调用方
    传 retire=False：它拿到的是回收前的窗口/pane 表，之后还会用这张表覆盖状态，
    在中间删控制窗会让刚清掉的记录又写回去。"""
    kind, why = await _tmux_oob_ready(p, s, tm)
    if kind:
        try:
            out = await _tmux_oob_run(p, s, tm, script, timeout)
        except TmuxOobUnavailable as e:
            # 探测/启动阶段就失败：命令一个字都没发出去，屏幕通道是安全的。
            _tmux_oob_mark(s, tm, False, e, kind)
            why = str(e)
        except TmuxOobUnknown as e:
            _tmux_oob_mark(s, tm, False, e, kind)
            if not readonly:
                raise RuntimeError(
                    "tmux 带外通道在命令发出后中断，无法确认它是否执行；"
                    "为避免重复执行，没有改走屏幕通道。" + str(e)) from e
            why = str(e)
        else:
            if retire:
                await _tmux_maybe_retire_control(p, s, tm, kind)
            return out
    else:
        # 带外不可用：宽限期的起点作废，等下一次真正恢复再重新计时。
        _tmux_oob_ok_reset(s, tm)
    out = await _tmux_control_inband_locked(p, s, tm, script, timeout,
                                            readonly=readonly)
    out["degraded"] = True
    out["degraded_reason"] = why
    return out


async def _tmux_control(p: Page, s: dict, tm: dict, script: str,
                        timeout: int = TMUX_SHELL_TIMEOUT,
                        readonly: bool = False) -> dict:
    """控制 pane 命令的公共入口：锁只在“往控制 pane 打字”这一小段持有。
    tmux 模式没有跨任务的长锁，等一会儿比直接失败更合适（并发任务会短时争用）。"""
    async with _tab_lock(s, wait=max(LOCK_WAIT, 30), shared=True):
        return await _tmux_control_locked(p, s, tm, script, timeout,
                                          readonly=readonly)


TMUX_WIN_FMT = ("#{window_id}|#{window_index}|#{window_name}|#{@agent_window}|"
                "#{@agent_owner}")
TMUX_PANE_FMT = ("#{window_id}|#{pane_id}|#{pane_index}|#{pane_current_command}|"
                 "#{pane_in_mode}|#{@agent_state}|#{@agent_since}|#{@agent_task}|"
                 "#{pane_left}|#{pane_top}|#{pane_width}|#{pane_height}|"
                 "#{@agent_done}|#{@agent_owner}|#{@agent_dash}|"
                 "#{@agent_dash_ver}|#{@agent_ctrl_borrowed}|#{@agent_dash_paused}")


_TMUX_CONTROL_KEYS = ("control_window", "control_pane", "control_name",
                      "control_index", "control_rect", "control_borrowed")
_TMUX_DASH_KEYS = ("dashboard_window", "dashboard_pane", "dashboard_name",
                   "dashboard_index", "dashboard_rect", "dashboard_dash")


def _tmux_clear_control(tm: dict) -> bool:
    """抹掉控制 pane 记录，返回是否真的改过。控制 pane 只存在于降级路径，被用户
    kill 掉是常态；记录必须跟着消失，否则 tmux_status 会一直报一个不存在的 pane。"""
    changed = any(tm.get(k) is not None for k in _TMUX_CONTROL_KEYS)
    for k in _TMUX_CONTROL_KEYS:
        tm.pop(k, None)
    return changed


def _tmux_apply_control(tm: dict, windows: list[dict],
                        panes: list[dict], owner: str) -> bool:
    """用一次 live 查询刷新 tm 里的控制 pane 记录，返回是否有变化。

    控制 pane 的矩形会随窗口布局变化，持久化的旧值可能过期；cursor 回退判定依赖
    它，所以每次取窗口/pane 表时顺手校准。控制 pane 有两种：独立控制窗
    （@agent_window=control）和借出去的 dashboard（仍在 work 窗口里，带
    @agent_dash 或 @agent_ctrl_borrowed）。只认窗口和 pane 级 @agent_owner 都是
    自己的：共享会话里别的客户端的控制 pane 绝不能被接管。找不到就清空记录并返回
    True，让调用方把这次变化写回状态文件。"""
    control_windows = {w["id"] for w in windows
                       if w.get("kind") == TMUX_CONTROL_KIND
                       and w.get("owner") == owner}
    work_windows = {w["id"] for w in windows
                    if w.get("kind") == TMUX_WORK_KIND
                    and w.get("owner") == owner}

    def usable(p: dict) -> bool:
        if p["state"] != TMUX_CONTROL_STATE or p.get("owner") != owner:
            return False
        if p["window"] in control_windows:
            return True
        # 借出去的 dashboard 留在工作窗口里；@agent_dash / @agent_ctrl_borrowed
        # 是它区别于旧版“工作窗里的 control pane”的唯一凭据。
        return (p["window"] in work_windows
                and bool(p.get("dash") or p.get("borrowed") == "1"))

    ctl = next((p for p in panes
                if p["id"] == tm.get("control_pane") and usable(p)), None)
    if ctl is None:
        # 借出去的 dashboard 优先于独立控制窗：否则一次记录丢失就会把它永久
        # 留在 state=control，既不是 dashboard 也不再被恢复路径认领。
        ctl = next((p for p in panes
                    if usable(p) and p["window"] in work_windows
                    and (p.get("dash") or p.get("borrowed") == "1")), None)
    if ctl is None:
        ctl = next((p for p in panes if usable(p)), None)
    win = next((w for w in windows if w["id"] == ctl["window"]), None) if ctl else None
    if ctl is None or win is None:
        return _tmux_clear_control(tm)
    fresh = {"control_window": win["id"], "control_pane": ctl["id"],
             "control_name": win["name"],
             "control_index": int(win["index"] or 0),
             "control_rect": [ctl["left"], ctl["top"], ctl["width"], ctl["height"]],
             "control_borrowed": bool(ctl.get("dash")
                                      or ctl.get("borrowed") == "1")}
    changed = any(tm.get(k) != v for k, v in fresh.items())
    tm.update(fresh)
    return changed


def _tmux_retire_defer(s: dict, tm: dict) -> None:
    """这次没回收成（控制 pane 还在跑程序 / 通道刚断）：重新等一个完整宽限期。"""
    tm["oob_ok_since"] = time.time()
    _tmux_write_state(s, tm)


async def _tmux_maybe_retire_control(p: Page, s: dict, tm: dict,
                                     kind: str) -> None:
    """带外通道恢复并稳定一段宽限期后，收掉降级控制通道。

    只在带外可用时做，且直接用带外 exec——绝不能再走“敲控制 pane”的降级路径，
    否则要销毁/恢复的正是自己脚下的 pane。安全条件都在同一条 tmux 命令里判定，
    避免查询与动作之间被别的输入插进来：
      - 借出去的 dashboard（工作窗 + @agent_dash/@agent_ctrl_borrowed）：**只恢复**
        成 dashboard、重启渲染循环，绝不 kill pane；
      - 独立控制窗：前台仍是 shell、不在 copy-mode、@agent_state 仍是 control 时，
        窗口里只有它一格 -> kill-window；还有别的 pane（可能是用户自己 split 的）
        -> 只 kill 控制 pane 并清掉窗口标记；
      - 工作窗里没有 dashboard 标记的旧 control pane：只迁移，绝不 kill 工作窗。
    控制 pane 已消失则只清记录。判定失败会推迟一个宽限期再试。"""
    if not kind:
        _tmux_oob_ok_reset(s, tm)
        return
    pane = tm.get("control_pane")
    if not pane:
        return
    now = time.time()
    since = tm.get("oob_ok_since")
    if not isinstance(since, (int, float)):
        # 老状态没有起点：从现在开始算，别把“第一次看到”当成“已稳定很久”。
        _tmux_retire_defer(s, tm)
        return
    if now - float(since) < TMUX_CONTROL_RETIRE_GRACE:
        return
    owner = tm.get("owner") or _tmux_owner(tm.get("tag"), bool(tm.get("temp")))
    qowner = shlex.quote(owner)
    qp = shlex.quote(pane)
    shells = "|".join(sorted(TMUX_SHELLS))
    dash_expr = _tmux_dash_expr(s, tm, owner)
    restore = _tmux_dash_start(qp, dash_expr, owner, int(time.time()),
                               restart=True)
    script = (
        f"cur=$(tmux display-message -p -t {qp} "
        "'#{pane_current_command}|#{pane_in_mode}|#{@agent_state}|#{window_id}|"
        "#{@agent_owner}|#{@agent_dash}|#{@agent_ctrl_borrowed}' 2>/dev/null); "
        "if [ -z \"$cur\" ]; then "
        f"w={shlex.quote(tm.get('control_window') or '')}; "
        # 旧状态里记录可能指向工作窗：只清真正的、属于本客户端的控制窗标记；
        # 工作窗和别的客户端的控制窗绝不碰。
        "if [ -n \"$w\" ]; then "
        "kw=$(tmux display-message -p -t \"$w\" "
        "'#{@agent_window}|#{@agent_owner}' 2>/dev/null); "
        "kind=${kw%%|*}; wown=${kw#*|}; "
        "[ \"$kind\" = " + TMUX_CONTROL_KIND + " ] && [ \"$wown\" = " + qowner + " ] && { "
        "tmux set-option -w -t \"$w\" -u @agent_window 2>/dev/null; "
        "tmux set-option -w -t \"$w\" -u @agent_owner 2>/dev/null; }; fi; "
        "printf 'KCGONE\\n'; exit 0; fi; "
        # 逐段取值而不用 case 匹配整行：窗口 id / 状态都可能是空的。
        "cmd=${cur%%|*}; rest=${cur#*|}; "
        "mode=${rest%%|*}; rest=${rest#*|}; "
        "state=${rest%%|*}; rest=${rest#*|}; "
        "w=${rest%%|*}; rest=${rest#*|}; "
        "pown=${rest%%|*}; rest=${rest#*|}; "
        "dash=${rest%%|*}; borrowed=${rest#*|}; "
        f"case \"$cmd\" in {shells}) ;; *) printf 'KCSKIP\\n'; exit 0 ;; esac; "
        # 记录里的 pane 已经明确属于别的客户端：只清掉自己的记录，绝不 kill。
        "if [ -n \"$pown\" ] && [ \"$pown\" != " + qowner + " ]; then "
        "printf 'KCGONE\\n'; exit 0; fi; "
        "if [ \"$mode\" != 0 ] || [ \"$state\" != control ] "
        "|| [ \"$pown\" != " + qowner + " ]; then "
        "printf 'KCSKIP\\n'; exit 0; fi; "
        # 窗口也必须属于本客户端。
        "kw=$(tmux display-message -p -t \"$w\" "
        "'#{@agent_window}|#{@agent_owner}' 2>/dev/null); "
        "kind=${kw%%|*}; wown=${kw#*|}; "
        "if [ -n \"$wown\" ] && [ \"$wown\" != " + qowner + " ]; then "
        "printf 'KCGONE\\n'; exit 0; fi; "
        # 借出去的 dashboard：工作窗 + @agent_dash / @agent_ctrl_borrowed。
        # 只恢复成 dashboard 并重启渲染循环，绝不 kill pane。
        "if [ \"$kind\" = " + TMUX_WORK_KIND + " ] && [ \"$wown\" = " + qowner + " ] "
        "&& { [ -n \"$dash\" ] || [ \"$borrowed\" = 1 ]; }; then "
        + "{ " + restore + "; } "
        "&& printf 'KCRESTORED\\n' || { "
        f"tmux set-option -p -t {qp} @agent_state {TMUX_DASHBOARD_STATE} "
        "2>/dev/null; "
        f"tmux set-option -p -t {qp} -u @agent_dash 2>/dev/null; "
        f"tmux set-option -p -t {qp} -u @agent_dash_ver 2>/dev/null; "
        "printf 'KCSKIP\\n'; }; exit 0; fi; "
        # 工作窗里没有 dashboard 标记的旧 control pane：只迁移，不 kill 工作窗。
        "if [ \"$kind\" = " + TMUX_WORK_KIND + " ]; then "
        "printf 'KCSKIP\\n'; exit 0; fi; "
        # 独立控制窗：保持原来的回收行为。
        "if [ \"$kind\" != " + TMUX_CONTROL_KIND + " ] "
        "|| [ \"$wown\" != " + qowner + " ]; then "
        "printf 'KCSKIP\\n'; exit 0; fi; "
        "n=$(tmux list-panes -t \"$w\" -F '#{pane_id}' 2>/dev/null "
        "| awk 'END{print NR+0}'); "
        "if [ \"$n\" = 1 ]; then "
        "tmux kill-window -t \"$w\" && printf 'KCKILLED\\n'; "
        "else if tmux kill-pane -t " + qp + "; then "
        "tmux set-option -w -t \"$w\" -u @agent_window 2>/dev/null; "
        "tmux set-option -w -t \"$w\" -u @agent_owner 2>/dev/null; "
        "printf 'KCPARTIAL\\n'; fi; fi")
    try:
        out = await _tmux_oob_run(p, s, tm, script,
                                  min(float(TMUX_SHELL_TIMEOUT), 8.0))
    except TmuxOobUnavailable:
        _tmux_oob_ok_reset(s, tm)
        return
    except TmuxOobUnknown:
        # 命令可能已经发出（甚至已经 kill）：按契约不重放。重新等一个宽限期，
        # 下一次 live 查询会如实反映控制窗是否还在。
        _tmux_retire_defer(s, tm)
        return
    marks = {ln.strip() for ln in out.get("body") or []}
    if out.get("rc") in (0, None) \
            and marks & {"KCKILLED", "KCPARTIAL", "KCGONE", "KCRESTORED"}:
        _tmux_clear_control(tm)
        tm.pop("oob_ok_since", None)
        _tmux_write_state(s, tm)
        return
    _tmux_retire_defer(s, tm)


async def _tmux_live_locked(p: Page, s: dict, tm: dict) -> tuple[list[dict], list[dict]]:
    """一次控制 pane 命令取回窗口和 pane 两张表：分配/回收要尽快，锁只占这一小段。"""
    q = shlex.quote(tm["session"])
    script = (f"tmux list-windows -t {q} -F '{TMUX_WIN_FMT}'; "
              "printf '\\nKCLIST\\n'; "
              f"tmux list-panes -s -t {q} -F '{TMUX_PANE_FMT}'")
    out = await _tmux_control_locked(p, s, tm, script, readonly=True,
                                     retire=False)
    body = out["body"]
    cut = next((i for i, ln in enumerate(body) if ln.strip() == "KCLIST"), None)
    if cut is None:
        return _tmux_parse_windows(body), []
    windows, panes = _tmux_parse_windows(body[:cut]), _tmux_parse_panes(body[cut + 1:])
    owner = tm.get("owner") or _tmux_owner(tm.get("tag"), bool(tm.get("temp")))
    tm["owner"] = owner
    work_name = tm.get("work_name") or ""
    # 新状态直接带 work_base；上一版状态有 tag/temp，可以按当前身份重算。两者都没
    # 有的极老状态不猜名字，跳过改名迁移（work_name 仍用于按名认领）。
    work_base = tm.get("work_base") or ""
    if not work_base and (tm.get("tag") or tm.get("temp")):
        work_base = _tmux_work_name(tm.get("tag"), bool(tm.get("temp")))
    work_names = {n for n in (work_name, work_base) if n}
    control_name = tm.get("control_name") or ""
    stamps: list[str] = []
    state_dirty = False

    def stamp_window(w: dict) -> None:
        if not w.get("owner"):
            w["owner"] = owner
            stamps.append(
                f"tmux set-option -w -t {shlex.quote(w['id'])} "
                f"@agent_owner {shlex.quote(owner)}")

    # 旧版本没有窗口/pane 级 owner。工作窗口按名字认领（名字里含本身份的 prefix+tag）；
    # 控制窗只有状态文件记录的 pane 正好在它里面、且名字对得上时才认领。共享会话里
    # 其余无主窗口可能是用户或另一个客户端的，一律不碰。
    for w in windows:
        if w.get("owner"):
            continue
        if w.get("kind") == TMUX_WORK_KIND:
            if w.get("name") in work_names:
                stamp_window(w)
        elif w.get("kind") == TMUX_CONTROL_KIND:
            ctl = next((x for x in panes if x["id"] == tm.get("control_pane")), None)
            if control_name and w.get("name") == control_name \
                    and ctl is not None and ctl["window"] == w["id"]:
                stamp_window(w)
    work_ids = {w["id"] for w in windows
                if w.get("kind") == TMUX_WORK_KIND and w.get("owner") == owner}
    control_ids = {w["id"] for w in windows
                   if w.get("kind") == TMUX_CONTROL_KIND and w.get("owner") == owner}
    # 旧版本的 agent pane 没有 pane 级 owner：窗口已经是自己的，就给带状态标记的
    # pane 补上；控制窗里只补状态文件记录的那一格。用户手开的 pane 没有 @agent_state。
    for x in panes:
        if x.get("owner") or not x.get("state"):
            continue
        if x["window"] in work_ids or (x["window"] in control_ids
                                       and x["id"] == tm.get("control_pane")):
            x["owner"] = owner
            stamps.append(
                f"tmux set-option -p -t {shlex.quote(x['id'])} "
                f"@agent_owner {shlex.quote(owner)}")
    # 旧状态迁移：老版本把控制 pane 放在工作窗口里。服务重启后 tab 可能仍 attach 着，
    # 不会走 _tmux_configure，所以每次 live 查询顺手把这类 pane 改标 idle，让它回到
    # 任务池；独立控制窗（@agent_window=control）里的 control pane 不受影响。
    legacy = [x for x in panes
              if x["window"] in work_ids and x["state"] == TMUX_CONTROL_STATE
              and x.get("owner") in ("", owner)
              and not (x.get("dash") or x.get("borrowed") == "1")]
    if legacy:
        now = int(time.time())
        for x in legacy:
            stamps.append(
                f"tmux set-option -p -t {shlex.quote(x['id'])} @agent_state idle; "
                f"tmux set-option -p -t {shlex.quote(x['id'])} @agent_since {now}")
            x["state"], x["since"] = "idle", float(now)
    # 旧版本的工作窗口可能还叫 work。已 attach 的 tab 不一定再走 _tmux_configure，
    # 所以 live 查询也顺手按新格式改名；只动 owner 是自己的 work 窗口。
    work_windows = _tmux_work_windows(windows, owner)
    claimed = next((w["id"] for w in work_windows
                    if work_base and w.get("name") == work_base), None)
    if claimed is None and work_windows:
        claimed = min(work_windows, key=lambda w: int(w.get("index") or 0))["id"]
    for wid, name in (_tmux_work_renames(windows, owner, work_base, claimed)
                      if work_base else []):
        stamps.append(
            f"tmux rename-window -t {shlex.quote(wid)} {shlex.quote(name)}")
        hit = next((w for w in windows if w["id"] == wid), None)
        if hit is not None:
            hit["name"] = name
        if wid == claimed:
            tm["work_name"] = name
            state_dirty = True
    if work_base and tm.get("work_base") != work_base:
        tm["work_base"] = work_base
        state_dirty = True
    # dashboard：整个身份只有一个，位于最前面的工作窗口。这里同时处理——首次进入、
    # dashboard 被用户 kill 掉、旧状态里多出来的 dashboard 复位、Termius 重连换了
    # tab id（新方案不再受影响：文件按 owner+窗口名命名）。重建/重启/复位都只走
    # tmux 命令和 send-keys，命令本身绝不落进任何任务 pane。
    def dash_expr_for(name: str | None) -> str:
        return _tmux_dash_expr(s, tm, owner, name)

    repairs = _tmux_dash_repairs(
        windows, panes, owner, dash_expr_for,
        tm.get("work_base") or tm.get("work_name"))
    ops = list(stamps)
    if any(r["split"] for r in repairs):
        ops.append(_tmux_history_ensure(q))
    now = int(time.time())
    for repair in repairs:
        win = next((w for w in windows if w["id"] == repair["window"]), None)
        dash_expr = dash_expr_for(win["name"] if win else None)
        if repair.get("reset"):
            qp = shlex.quote(repair["pane"])
            hit = next((x for x in panes if x["id"] == repair["pane"]), None)
            # 循环还活着就先 C-c 停掉自己的循环；前台已经是 shell 时不必多按一次。
            # 这里不 select-pane（连 -T 都不带）：那会改变窗口内的活动格，可能把
            # 用户正在看的焦点抢走。pane 标题停在 "dashboard" 只是显示问题。
            stop = ""
            if hit is not None and hit.get("cmd") in TMUX_LOOP_CMDS:
                stop = f"tmux send-keys -t {qp} C-c; sleep 0.1; "
            ops.append(
                f"p={qp}; if [ -n \"$p\" ]; then " + stop
                + f"tmux set-option -p -t {qp} @agent_state idle; "
                f"tmux set-option -p -t {qp} @agent_since {now}; "
                f"tmux set-option -p -t {qp} @agent_task ''; "
                f"tmux set-option -p -t {qp} -u @agent_dash; "
                f"tmux set-option -p -t {qp} -u @agent_dash_ver; "
                f"tmux set-option -p -t {qp} -u @agent_dash_paused; fi")
            if hit is not None:
                hit.update(state="idle", owner=owner, task="",
                           dash="", dash_ver="", paused="",
                           since=float(now))
            continue
        if repair["split"]:
            ops.append(
                f"p=$(tmux split-window -b -h -t {shlex.quote(repair['split'])} "
                "-P -F '#{pane_id}'); "
                "if [ -n \"$p\" ]; then "
                + _tmux_dash_start('"$p"', dash_expr, owner, now)
                + f"; printf 'KCDASH|{repair['window']}|%s\\n' \"$p\"; fi")
        else:
            qp = shlex.quote(repair["pane"])
            ops.append(
                f"p={qp}; if [ -n \"$p\" ]; then "
                + _tmux_dash_start('"$p"', dash_expr, owner, now,
                                   restart=bool(repair["restart"]))
                + f"; printf 'KCDASH|{repair['window']}|%s\\n' \"$p\"; fi")
        # 转换/重启的 pane id 已知：先在内存里按新状态算，免得同一次分配把 dashboard
        # 当成空闲任务 pane。真正以 tmux 为准的校准在下一拍 live 查询。
        if repair["pane"]:
            hit = next((x for x in panes if x["id"] == repair["pane"]), None)
            if hit is not None:
                hit.update(state=TMUX_DASHBOARD_STATE, owner=owner,
                           dash=dash_expr, task="", since=float(now))
    if ops:
        with contextlib.suppress(Exception):
            out = await _tmux_control_locked(p, s, tm, "; ".join(ops))
            for line in out.get("body") or []:
                text = ANSI.sub("", line).strip()
                if not text.startswith("KCDASH|"):
                    continue
                _mark, wid, pid = (text.split("|", 2) + ["", ""])[:3]
                win = next((w for w in windows if w["id"] == wid), None)
                expr = dash_expr_for(win["name"] if win else None)
                hit = next((x for x in panes if x["id"] == pid), None)
                if hit is None:
                    panes.append({"window": wid, "id": pid, "index": "",
                                  "cmd": "sh", "mode": "0",
                                  "state": TMUX_DASHBOARD_STATE,
                                  "since": float(now), "task": "",
                                  "left": 0, "top": 0, "width": 80, "height": 24,
                                  "owner": owner, "dash": expr})
                else:
                    hit.update(state=TMUX_DASHBOARD_STATE, owner=owner,
                               dash=expr, task="", since=float(now))
    if _tmux_record_dashboard(tm, windows, panes, owner):
        state_dirty = True
    if (_tmux_apply_control(tm, windows, panes, owner) or state_dirty) \
            and s.get("id"):
        _write_tmux(s["id"], tm)
    return windows, panes


async def _tmux_live(p: Page, s: dict, tm: dict) -> tuple[list[dict], list[dict]]:
    async with _tab_lock(s, wait=max(LOCK_WAIT, 30), shared=True):
        return await _tmux_live_locked(p, s, tm)


async def _tmux_wait_pane_ready(p: Page, s: dict, tm: dict, pane: str,
                                timeout: float = 6.0) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    q = shlex.quote(pane)
    while loop.time() < deadline:
        out = await _tmux_control_locked(
            p, s, tm, f"tmux display-message -p -t {q} "
                      "'#{pane_current_command}|#{pane_in_mode}'", readonly=True)
        line = (out["body"][-1] if out["body"] else "").strip()
        cmd, _, mode = line.partition("|")
        if cmd in TMUX_SHELLS and mode.strip() == "0":
            return True
        await asyncio.sleep(0.2)
    return False


def _tmux_busy_marks(expr: str, task_id: str, now: int, owner: str) -> str:
    # expr 是 pane id 的 shell 表达式（"$p" 或字面量）
    return "; ".join([
        f"tmux set-option -p -t {expr} @agent_state busy",
        f"tmux set-option -p -t {expr} @agent_since {now}",
        f"tmux set-option -p -t {expr} @agent_task {shlex.quote(task_id)}",
        f"tmux set-option -p -t {expr} @agent_rc ''",
        f"tmux set-option -p -t {expr} @agent_done ''",
        f"tmux set-option -p -t {expr} @agent_owner {shlex.quote(owner)}",
        f"tmux select-pane -t {expr} -T {shlex.quote('busy ' + task_id)}",
    ])


def _tmux_send_cmd(expr: str, send: str, fail: str = "KCSENDFAIL") -> str:
    # 正文与 Enter 交给 tmux 顺序写进同一个 pty；失败时不再补发 Enter。
    q = shlex.quote(send)
    return (f"( tmux send-keys -t {expr} -l -- {q} && "
            f"tmux send-keys -t {expr} Enter ) || printf '{fail}\\n'")


def _tmux_focus_probe(session_q: str) -> str:
    """判定当前活动 pane 是不是 agent 的，决定这次要不要把焦点跟到目标 pane。

    判据是「带 @agent_state 且带非空 @agent_owner」——即**任意** agent 客户端创建的
    pane，不要求 owner 等于自己。共享会话里多个客户端（dsh / cc / agent…）各自拥有
    工作窗，用户停在哪个 agent 的 pane 上，任何一个 agent 干活都该把焦点跟过去：
    否则另一个客户端执行时用户完全看不见，只能自己手动切。用户手开的 pane 没有这两个
    标记，永远不抢。

    额外排除 copy-mode：用户正在翻历史（滚轮/翻页）时不动焦点，否则刚滚上去就被拽走。

    判定放在下发同一条 tmux 命令里，避免多一次往返和竞态。取的是会话的当前活动 pane：
    带外路径下命令在 tmux 之外执行，不能拿本进程的 pane；降级路径下活动 pane 就是
    控制 pane（agent 自己的），同样成立。末尾不带分号，由调用方决定分隔符。"""
    return (f"kc_cur=$(tmux display-message -p -t {session_q} '#{{pane_id}}' "
            "2>/dev/null); kc_agent=0; "
            "case \"$(tmux show-options -p -t \"$kc_cur\" @agent_state 2>/dev/null)\" in "
            "@agent_state*) [ -n \"$(tmux show-options -p -t \"$kc_cur\" @agent_owner "
            "2>/dev/null)\" ] && [ \"$(tmux display-message -p -t \"$kc_cur\" "
            "'#{pane_in_mode}' 2>/dev/null)\" != 1 ] && kc_agent=1 ;; esac")


def _tmux_focus_follow(window_expr: str, pane_expr: str) -> str:
    """创建后把焦点跟到新 pane：只在创建前焦点属于 agent 时才切；用户在别人的
    pane 上时创建动作不改变焦点，操作完也不 select 回去。

    必须同时 select-window：select-pane 只改目标窗口里的活动格，目标窗口若不是
    client 当前窗口，焦点并不会跟过去（新开窗口时尤其明显）。末尾不带分号。"""
    return (f"[ \"$kc_agent\" = 1 ] && {{ tmux select-window -t {window_expr}; "
            f"tmux select-pane -t {pane_expr}; }}")


async def _tmux_alloc_locked(p: Page, s: dict, tm: dict,
                             send: str | None = None) -> tuple[str, str]:
    """分配 pane：空闲复用 → 左右 → 右侧上下 → 左侧上下 → 满 3 个任务格开新工作窗口。
    创建、标记 busy 和（可选）把任务命令 send-keys 进 pane 合并成一条控制命令：
    分配与下发之间不再有第二个 SETTLE 等待，也没有“已 busy 但还没下发”的空档。

    新工作窗口：本身份已经有 dashboard 时，第 0 格直接就是任务 pane；还没有时
    第 0 格建成 dashboard，任务 pane 从它右边 split 出来。同一身份永远只有一个
    dashboard。带外不可用、必须走屏幕通道时，控制 pane 早已在独立窗口里，不参与
    这里的分配。"""
    windows, panes = await _tmux_live_locked(p, s, tm)
    owner = tm.get("owner") or _tmux_owner(tm.get("tag"), bool(tm.get("temp")))
    plan = _tmux_plan_pane(windows, panes, owner)
    task_id = f"task-{uuid.uuid4().hex[:8]}"
    now = int(time.time())
    launch = "; " + _tmux_send_cmd('"$p"', send) if send is not None else ""
    q = shlex.quote(tm["session"])
    qowner = shlex.quote(owner)
    pane = ""
    if plan["action"] == "reuse":
        pane = plan["pane"]
        # 复用空闲 pane 也要跟焦点：否则用户在别的 agent 的 pane 上看时，这一条命令
        # 的输出仍然发生在看不见的地方。probe 要求当前 pane 属于某个 agent，用户手开的
        # pane 和 copy-mode 都不会被抢。
        out = await _tmux_control_locked(
            p, s, tm, _tmux_focus_probe(q) + "; "
            + _tmux_focus_follow(shlex.quote(plan["window"]), shlex.quote(pane))
            + "; " + _tmux_busy_marks(shlex.quote(pane), task_id, now, owner)
            + ("; " + _tmux_send_cmd(shlex.quote(pane), send)
               if send is not None else ""))
    elif plan["action"] == "split":
        out = await _tmux_control_locked(
            p, s, tm,
            _tmux_history_ensure(q) + "; " + _tmux_focus_probe(q) + "; "
            + f"p=$(tmux split-window -d {plan['dir']} -t {shlex.quote(plan['target'])} "
            "-P -F '#{pane_id}'); "
            # split 失败时 p 为空；空 target 会落到当前 pane 上，绝不能这样标记。
            "if [ -n \"$p\" ]; then "
            f"tmux set-option -w -t {shlex.quote(plan['window'])} automatic-rename off; "
            + _tmux_busy_marks('"$p"', task_id, now, owner)
            + "; " + _tmux_focus_follow(shlex.quote(plan["window"]), '"$p"') + launch
            + "; fi; printf 'KCPANE=%s\\n' \"$p\"")
        pane = next((ln.split("=", 1)[1].strip() for ln in out["body"]
                     if ln.startswith("KCPANE=")), "")
    else:
        name = _tmux_next_work_name(
            windows, tm.get("work_base") or tm.get("work_name") or "work")
        dash_expr = _tmux_dash_expr(s, tm, owner, name)
        has_dash = _tmux_has_dashboard(windows, panes, owner)
        if has_dash:
            # 本身份已经有唯一 dashboard：这个窗口全部是任务格，第 0 格直接当
            # 任务 pane 用，不在这里起渲染循环。
            out = await _tmux_control_locked(
                p, s, tm,
                _tmux_history_ensure(q) + "; " + _tmux_focus_probe(q) + "; "
                + f"wp=$(tmux new-window -d -t {q}: "
                f"-n {shlex.quote(name)} -P -F '#{{window_id}}|#{{pane_id}}'); "
                "w=${wp%%|*}; p=${wp#*|}; "
                f"if [ -n \"$w\" ] && [ -n \"$p\" ]; then "
                "tmux set-option -w -t \"$w\" automatic-rename off; "
                f"tmux set-option -w -t \"$w\" @agent_window {TMUX_WORK_KIND}; "
                f"tmux set-option -w -t \"$w\" @agent_owner {qowner}; "
                + _tmux_busy_marks('"$p"', task_id, now, owner)
                + "; " + _tmux_focus_follow('"$w"', '"$p"') + launch
                + "; fi; printf 'KCWIN=%s KCPANE=%s\\n' \"$w\" \"$p\"")
        else:
            out = await _tmux_control_locked(
                p, s, tm,
                _tmux_history_ensure(q) + "; " + _tmux_focus_probe(q) + "; "
                + f"wp=$(tmux new-window -d -t {q}: "
                f"-n {shlex.quote(name)} -P -F '#{{window_id}}|#{{pane_id}}'); "
                "w=${wp%%|*}; p=''; d=${wp#*|}; "
                # new-window 失败时 w/d 为空；空 target 会落到当前窗口/pane 上。
                # 本身份还没有 dashboard：第 0 格建成 dashboard，任务 pane 从它
                # 右边 split 出来（第 2 格）。
                "if [ -n \"$w\" ] && [ -n \"$d\" ]; then "
                + _tmux_dash_start('"$d"', dash_expr, owner, now)
                + "; p=$(tmux split-window -h -d -t \"$d\" -P -F '#{pane_id}'); "
                "fi; "
                "if [ -n \"$w\" ] && [ -n \"$p\" ]; then "
                "tmux set-option -w -t \"$w\" automatic-rename off; "
                f"tmux set-option -w -t \"$w\" @agent_window {TMUX_WORK_KIND}; "
                f"tmux set-option -w -t \"$w\" @agent_owner {qowner}; "
                + _tmux_busy_marks('"$p"', task_id, now, owner)
                + "; " + _tmux_focus_follow('"$w"', '"$p"') + launch
                + "; fi; printf 'KCWIN=%s KCPANE=%s\\n' \"$w\" \"$p\"")
        for ln in out["body"]:
            m = re.search(r"KCPANE=(\S+)", ln)
            if m:
                pane = m.group(1)
                break
    if send is not None and (out["rc"] not in (0, None)
                             or any(ln.strip() == "KCSENDFAIL" for ln in out["body"])):
        raise RuntimeError(f"tmux send-keys 失败（exit={out['rc']}）；任务未执行。")
    if not pane:
        raise RuntimeError("tmux 没有给出可用的任务 pane；任务未执行。")
    return pane, task_id


class _TmuxAllocRequest:
    __slots__ = ("send", "page", "future")

    def __init__(self, send: str, page: Page):
        self.send = send
        self.page = page
        self.future = asyncio.get_running_loop().create_future()


def _tmux_has_dashboard(windows: list[dict], panes: list[dict],
                        owner: str) -> bool:
    """Whether this identity already has its one dashboard in a work window."""
    work_ids = {w["id"] for w in _tmux_work_windows(windows, owner)}
    return any(p["window"] in work_ids
               and p.get("owner") in ("", owner)
               and (p["state"] == TMUX_DASHBOARD_STATE
                    or (p["state"] == TMUX_CONTROL_STATE
                        and (p.get("dash") or p.get("borrowed") == "1")))
               for p in panes)


def _tmux_batch_plans(windows: list[dict], panes: list[dict],
                      reqs: list[_TmuxAllocRequest], now: int,
                      work_name: str = "work", owner: str = "") -> list[dict]:
    """按顺序在快照上模拟 _tmux_plan_pane，得到每个请求的分配计划。
    新 pane / 新窗口用 %batchN / @batchN 占位，脚本里对应 $pN / $wN。新窗口的第 0 格
    本身就是任务 pane，所以模拟时直接把它以 busy 状态放进快照；不这样做，下一个请求
    会误以为窗口里没有别人的任务、把同一个 pane 再分一次。只有在本身份还没有
    dashboard 时，新窗口才带一个 dashboard 占位（%batchdN），任务 pane 从它右边
    split；已有 dashboard 的窗口再开新窗口时，第一格直接就当任务格用。"""
    w = [dict(x) for x in windows]
    p = [dict(x) for x in panes]
    has_dash = _tmux_has_dashboard(w, p, owner)
    next_index = max((int(x.get("index") or 0) for x in w), default=0) + 1
    plans = []
    for i, req in enumerate(reqs):
        plan = _tmux_plan_pane(w, p, owner)
        task_id = f"task-{uuid.uuid4().hex[:8]}"
        if plan["action"] == "reuse":
            pane = next(x for x in p if x["id"] == plan["pane"])
            pane.update(state="busy", since=now, task=task_id)
            plans.append({"req": req, "plan": plan, "task": task_id,
                          "pane": plan["pane"], "new_pane": "", "new_window": "",
                          "new_name": ""})
        elif plan["action"] == "split":
            target = next(x for x in p if x["id"] == plan["target"])
            oldw, oldh = target["width"], target["height"]
            if plan["dir"] == "-h":
                half = oldw // 2
                target["width"] = half
                new = dict(target, left=target["left"] + half + 1,
                           width=oldw - half - 1)
            else:
                half = oldh // 2
                target["height"] = half
                new = dict(target, top=target["top"] + half + 1,
                           height=oldh - half - 1)
            new.update(id=f"%batch{i}", state="busy", since=now, task=task_id,
                       cmd="bash", mode="0", owner=owner)
            p.append(new)
            plans.append({"req": req, "plan": plan, "task": task_id,
                          "pane": f"%batch{i}", "new_pane": f"%batch{i}",
                          "new_window": "", "new_name": ""})
        else:
            base = next((x for x in p if x["state"] != ""), None)
            width = base["width"] if base else 80
            height = base["height"] if base else 24
            wid = f"@batch{i}"
            name = _tmux_next_work_name(w, work_name)
            if has_dash:
                # 本身份已经有唯一 dashboard：新窗口全部是任务格，第 0 格直接 busy。
                p.append({"window": wid, "id": f"%batch{i}", "index": "0",
                          "cmd": "bash", "mode": "0", "state": "busy",
                          "since": now, "task": task_id,
                          "left": 0, "top": 0, "width": width, "height": height,
                          "owner": owner, "dash": ""})
                plans.append({"req": req, "plan": plan, "task": task_id,
                              "pane": f"%batch{i}", "new_pane": f"%batch{i}",
                              "new_window": wid, "new_name": name,
                              "new_dash": ""})
            else:
                # 本身份还没有 dashboard：这个新窗口是第一个工作窗口，第 0 格是
                # dashboard（不占任务槽），任务 pane 从它右边 split 出来。模拟时
                # 两个都要放进快照，否则下一个请求会把 dashboard 当成唯一任务 pane，
                # 在错误的几何上再分一次。
                half = width // 2
                p.append({"window": wid, "id": f"%batchd{i}", "index": "0",
                          "cmd": "sh", "mode": "0",
                          "state": TMUX_DASHBOARD_STATE, "since": now, "task": "",
                          "left": 0, "top": 0, "width": half, "height": height,
                          "owner": owner, "dash": ""})
                p.append({"window": wid, "id": f"%batch{i}", "index": "1",
                          "cmd": "bash", "mode": "0", "state": "busy",
                          "since": now, "task": task_id,
                          "left": half + 1, "top": 0,
                          "width": width - half - 1, "height": height,
                          "owner": owner, "dash": ""})
                has_dash = True
                plans.append({"req": req, "plan": plan, "task": task_id,
                              "pane": f"%batch{i}", "new_pane": f"%batch{i}",
                              "new_window": wid, "new_name": name,
                              "new_dash": f"%batchd{i}"})
            w.append({"id": wid, "index": str(next_index),
                      "name": name, "kind": TMUX_WORK_KIND, "owner": owner})
            next_index += 1
    return plans


def _tmux_batch_expr(pid: str) -> str:
    # 新窗口的 dashboard 占位是 %batchdN，脚本里对应 $dN；任务 pane 是 %batchN -> $pN。
    # 顺序不能反，否则 %batchd0 会被当成任务 pane 的 %batch 前缀。
    if pid.startswith("%batchd"):
        return f'"$d{pid[len("%batchd"):]}"'
    if pid.startswith("%batch"):
        return f'"$p{pid[len("%batch"):]}"'
    if pid.startswith("@batch"):
        return f'"$w{pid[len("@batch"):]}"'
    return shlex.quote(pid)


def _tmux_batch_script(plans: list[dict], session: str, now: int,
                       owner: str = "",
                       dash_expr: "str | Callable[[str], str] | None" = None) -> str:
    q = shlex.quote(session)
    qowner = shlex.quote(owner)
    parts = []
    for i, item in enumerate(plans):
        plan, task, req = item["plan"], item["task"], item["req"]
        fail = f"KCSENDFAIL-{i}"
        if plan["action"] == "reuse":
            qp = shlex.quote(item["pane"])
            parts.append(
                _tmux_focus_follow(_tmux_batch_expr(plan["window"]), qp) + "; "
                + _tmux_busy_marks(qp, task, now, owner) + "; "
                + _tmux_send_cmd(qp, req.send, fail)
                + f"; printf 'KCPANE-{i}=%s\\n' {qp}")
        elif plan["action"] == "split":
            target = _tmux_batch_expr(plan["target"])
            window = _tmux_batch_expr(plan["window"])
            parts.append(
                f"p{i}=$(tmux split-window -d {plan['dir']} -t {target} "
                "-P -F '#{pane_id}'); "
                f"if [ -n \"$p{i}\" ]; then "
                f"tmux set-option -w -t {window} automatic-rename off; "
                + _tmux_busy_marks(f'"$p{i}"', task, now, owner) + "; "
                + _tmux_focus_follow(window, f'"$p{i}"') + "; "
                + _tmux_send_cmd(f'"$p{i}"', req.send, fail)
                + f"; fi; printf 'KCPANE-{i}=%s\\n' \"$p{i}\"")
        else:
            name = shlex.quote(item.get("new_name") or "work")
            if not item.get("new_dash"):
                # 本身份已经有唯一 dashboard：这个窗口全部是任务格，第 0 格直接
                # 当任务 pane 用，不在这里起任何渲染循环。
                parts.append(
                    f"wp{i}=$(tmux new-window -d -t {q}: -n {name} "
                    "-P -F '#{window_id}|#{pane_id}'); "
                    f"w{i}=${{wp{i}%%|*}}; p{i}=${{wp{i}#*|}}; "
                    f"if [ -n \"$w{i}\" ] && [ -n \"$p{i}\" ]; then "
                    f"tmux set-option -w -t \"$w{i}\" automatic-rename off; "
                    f"tmux set-option -w -t \"$w{i}\" @agent_window "
                    f"{TMUX_WORK_KIND}; "
                    f"tmux set-option -w -t \"$w{i}\" @agent_owner {qowner}; "
                    + _tmux_busy_marks(f'"$p{i}"', task, now, owner) + "; "
                    + _tmux_focus_follow(f'"$w{i}"', f'"$p{i}"') + "; "
                    + _tmux_send_cmd(f'"$p{i}"', req.send, fail)
                    + f"; fi; printf 'KCPANE-{i}=%s\\n' \"$p{i}\"")
                continue
            expr_i = (dash_expr(item.get("new_name") or "work")
                      if callable(dash_expr) else dash_expr) \
                or "/tmp/termius-mcp-dash-unknown"
            parts.append(
                f"wp{i}=$(tmux new-window -d -t {q}: -n {name} "
                "-P -F '#{window_id}|#{pane_id}'); "
                f"w{i}=${{wp{i}%%|*}}; d{i}=${{wp{i}#*|}}; p{i}=; "
                f"if [ -n \"$w{i}\" ] && [ -n \"$d{i}\" ]; then "
                + _tmux_dash_start(f'"$d{i}"', expr_i, owner, now)
                + f"; p{i}=$(tmux split-window -h -d -t \"$d{i}\" "
                "-P -F '#{pane_id}'); fi; "
                f"if [ -n \"$w{i}\" ] && [ -n \"$p{i}\" ]; then "
                f"tmux set-option -w -t \"$w{i}\" automatic-rename off; "
                f"tmux set-option -w -t \"$w{i}\" @agent_window {TMUX_WORK_KIND}; "
                f"tmux set-option -w -t \"$w{i}\" @agent_owner {qowner}; "
                + _tmux_busy_marks(f'"$p{i}"', task, now, owner) + "; "
                + _tmux_focus_follow(f'"$w{i}"', f'"$p{i}"') + "; "
                + _tmux_send_cmd(f'"$p{i}"', req.send, fail)
                + f"; fi; printf 'KCPANE-{i}=%s\\n' \"$p{i}\"")
    # 焦点判定排在动手之前：它要反映本批次开始前的活动 pane，而不是本批次已经切过去的
    # 那个。复用空闲 pane 也要判定，所以 probe 不再只在有创建动作时才发。
    head = ""
    if any(item["plan"]["action"] != "reuse" for item in plans):
        # Every pane this batch is about to create settles history-limit on birth,
        # so the bump has to come first, in the same round trip.
        head = _tmux_history_ensure(q) + "; "
    parts.insert(0, head + _tmux_focus_probe(q))
    return "; ".join(parts)


def _tmux_batch_pane(body: list[str], i: int) -> str:
    prefix = f"KCPANE-{i}="
    for ln in body or []:
        text = ANSI.sub("", ln).strip()
        if text.startswith(prefix):
            return text[len(prefix):].strip()
    return ""


class _TmuxAllocBatch:
    """把同一批并发 run_command 的分配 + 下发合并成一条控制 pane写命令。

    第一个请求进来时启动；live 查询（约 0.2s）期间到达的请求会加入同一批。这样
    4 个并发任务共享一次 SETTLE 检查，而不是 4 次串行分配。"""

    def __init__(self, tab_id: str, s: dict, tm: dict, page: Page):
        self.tab_id = tab_id
        self.s = s
        self.tm = tm
        self.page = page
        self.requests: list[_TmuxAllocRequest] = []
        self.wake = asyncio.Event()
        self.task = asyncio.create_task(self._run())
        self.task.add_done_callback(_tmux_background_done)

    def submit(self, req: _TmuxAllocRequest) -> None:
        self.requests.append(req)
        self.wake.set()

    async def _run(self) -> None:
        try:
            while True:
                self.requests = [r for r in self.requests if not r.future.done()]
                if not self.requests:
                    self.wake.clear()
                    await self.wake.wait()
                    continue
                async with _tab_lock(self.s, wait=max(LOCK_WAIT, 30)):
                    reqs = [r for r in self.requests if not r.future.done()]
                    self.requests = []
                    self.wake.clear()
                    if not reqs:
                        continue
                    try:
                        windows, panes = await _tmux_live_locked(
                            reqs[0].page, self.s, self.tm)
                        # live 查询期间到达的请求并入同一批写入。
                        reqs += [r for r in self.requests if not r.future.done()]
                        self.requests = []
                        reqs = [r for r in reqs if not r.future.done()]
                        if not reqs:
                            continue
                        self.page = reqs[0].page
                        now = int(time.time())
                        owner = (self.tm.get("owner")
                                 or _tmux_owner(self.tm.get("tag"),
                                                bool(self.tm.get("temp"))))
                        plans = _tmux_batch_plans(
                            windows, panes, reqs, now,
                            self.tm.get("work_base")
                            or self.tm.get("work_name") or "work",
                            owner)
                        script = _tmux_batch_script(
                            plans, self.tm["session"], now, owner,
                            lambda name: _tmux_dash_expr(
                                self.s, self.tm, owner, name))
                        out = await _tmux_control_locked(self.page, self.s,
                                                         self.tm, script)
                        body = out["body"]
                        for i, item in enumerate(plans):
                            req = item["req"]
                            if req.future.done():
                                continue
                            if any(ln.strip() == f"KCSENDFAIL-{i}" for ln in body):
                                req.future.set_exception(RuntimeError(
                                    f"tmux send-keys 失败（exit={out['rc']}）；任务未执行。"))
                                continue
                            pane = _tmux_batch_pane(body, i)
                            if not pane:
                                req.future.set_exception(RuntimeError(
                                    "tmux 没有给出可用的任务 pane；任务未执行。"))
                                continue
                            req.future.set_result(pane)
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        for r in reqs:
                            if not r.future.done():
                                r.future.set_exception(e)
                self.requests = [r for r in self.requests if not r.future.done()]
                if not self.requests:
                    _TMUX_ALLOCS.pop(self.tab_id, None)
                    return
        except asyncio.CancelledError:
            pass


_TMUX_ALLOCS: dict[str, _TmuxAllocBatch] = {}


async def _tmux_mark_idle(p: Page, s: dict, tm: dict, pane: str,
                          rc: int | None = None) -> None:
    if pane == tm.get("control_pane"):
        return                      # 控制 pane 永远不是任务，状态不能被改成 idle
    try:
        qp = shlex.quote(pane)
        now = int(time.time())
        script = (f"tmux set-option -p -t {qp} @agent_state idle; "
                  f"tmux set-option -p -t {qp} @agent_since {now}; "
                  f"tmux set-option -p -t {qp} @agent_task ''; "
                  f"tmux set-option -p -t {qp} @agent_rc "
                  f"{shlex.quote('' if rc is None else str(rc))}; "
                  f"tmux set-option -p -t {qp} @agent_done ''; ")
        owner = tm.get("owner")
        if owner:
            script += (f"tmux set-option -p -t {qp} @agent_owner "
                       f"{shlex.quote(owner)}; ")
        script += f"tmux select-pane -t {qp} -T idle"
        await _tmux_control(p, s, tm, script)
    except Exception:
        return                      # 状态标记失败不能把任务结果吃掉


async def _tmux_send_literal(p: Page, s: dict, tm: dict, pane: str, text: str) -> None:
    """正文和 Enter 合成一条控制 pane 命令：tmux 按顺序写进任务 pane 的 pty，
    不需要两次 SETTLE 检查，也不会在正文发出后、Enter 前留下一个空档。"""
    qp = shlex.quote(pane)
    out = await _tmux_control(
        p, s, tm,
        f"tmux send-keys -t {qp} -l -- {shlex.quote(text)} && "
        f"tmux send-keys -t {qp} Enter")
    if out["rc"] not in (0, None):
        raise RuntimeError(f"tmux send-keys 失败（exit={out['rc']}）；任务未执行。")


async def _tmux_send_key(p: Page, s: dict, tm: dict, pane: str, key: str) -> None:
    names = {"enter": "Enter", "tab": "Tab", "esc": "Escape", "backspace": "BSpace",
             "ctrl-c": "C-c", "ctrl-d": "C-d", "ctrl-u": "C-u", "ctrl-l": "C-l",
             "ctrl-z": "C-z", "ctrl-r": "C-r", "up": "Up", "down": "Down",
             "right": "Right", "left": "Left"}
    name = names.get(key.lower(), key)
    await _tmux_control(p, s, tm,
                        f"tmux send-keys -t {shlex.quote(pane)} {shlex.quote(name)}")


async def _tmux_capture(p: Page, s: dict, tm: dict, pane: str,
                        extra: int = 0) -> list[str]:
    # 不用 -J：老一些的 tmux 没有它；结束标记本身是短行，不会被换行拆开。
    out = await _tmux_control(
        p, s, tm,
        f"tmux capture-pane -p -t {shlex.quote(pane)} "
        f"{_tmux_scrollback_capture(extra)}", timeout=TMUX_SHELL_TIMEOUT,
        readonly=True)
    return out["body"]


def _tmux_background_done(task: asyncio.Task) -> None:
    if not task.cancelled():
        task.exception()                 # 取走异常，避免“never retrieved”告警


class _TmuxPaneWaiter:
    __slots__ = ("pane", "start", "mark", "page", "event", "finished", "result")

    def __init__(self, pane: str, start: str, mark: str, page: Page):
        self.pane = pane
        self.start = start
        self.mark = mark
        self.page = page
        self.event = asyncio.Event()
        self.finished = False
        self.result: tuple[list[str], int] | None = None


class _TmuxPanePoller:
    """每个 tab 一条共享轮询：一条控制 pane 命令取回所有等待中 pane 的结束标记。

    四个任务并发时，旧实现每个任务各发一条 capture-pane，控制 pane被 4 倍的轮询塞满；
    这里无论多少任务都只占一条。命令只回传“这个 pane 的 kcrc 到了没有”，正文仍由
    完成的那个任务自己取，避免把整屏内容倒进控制 pane。"""

    def __init__(self, tab_id: str, s: dict, tm: dict, page: Page):
        self.tab_id = tab_id
        self.s = s
        self.tm = tm
        self.page = page
        self.waiters: dict[str, _TmuxPaneWaiter] = {}
        self.wake = asyncio.Event()
        self.fast = False
        self.round = 0
        # 每条 _run 有自己的退场信号。取消只是请求：3.11 的 wait_for 有时会吞掉
        # CancelledError，任务会继续跑到 Event.wait() 停住；stop 信号让它在下一次
        # 循环时无条件退出，不会变成 GC 时才报警的 pending task。
        self._stop = asyncio.Event()
        self.task = asyncio.create_task(self._run(self._stop))
        self.task.add_done_callback(_tmux_background_done)

    def add(self, waiter: _TmuxPaneWaiter) -> None:
        self.waiters[waiter.pane] = waiter
        self.page = waiter.page
        self.fast = True
        if self._stop.is_set() or self.task.done() or self.task.cancelling():
            # cancel() 只是请求；任务可能已结束，也可能吞掉取消停死在 Event.wait()
            # （Python 3.11 的 wait_for 竞态）。此时它不会再轮询，另起一条；旧任务
            # 的 stop 已经置位，醒来后会自己退出。
            self._stop.set()
            self._stop = asyncio.Event()
            self.task = asyncio.create_task(self._run(self._stop))
            self.task.add_done_callback(_tmux_background_done)
            current = _TMUX_POLLERS.get(self.tab_id)
            if current is None or current is self:
                _TMUX_POLLERS[self.tab_id] = self
        self.wake.set()

    async def remove(self, waiter: _TmuxPaneWaiter) -> None:
        if self.waiters.get(waiter.pane) is waiter:
            del self.waiters[waiter.pane]
        if self.waiters:
            if self.page is waiter.page:
                self.page = next(iter(self.waiters.values())).page
            # 只唤醒重排，不重置退避：每完成一个任务都重置会让长任务的轮询永远
            # 停在快速档，4 个并发时控制 pane被轮询塞满。
            self.wake.set()
        else:
            if _TMUX_POLLERS.get(self.tab_id) is self:
                _TMUX_POLLERS.pop(self.tab_id, None)
            # 先置 stop 再 cancel：即使取消被 wait_for 吞掉，任务醒来也会看到 stop
            # 并退出。不能 await 它：那会把整条命令永久挂死（上一轮的死锁）。
            self._stop.set()
            self.task.cancel()
            self.wake.set()

    async def _run(self, stop: asyncio.Event) -> None:
        delay = TMUX_POLL_FAST
        try:
            while not stop.is_set():
                if self.fast:
                    delay = TMUX_POLL_FAST
                    self.fast = False
                self.wake.clear()
                pending = [w for w in self.waiters.values() if not w.finished]
                if not pending:
                    await self.wake.wait()
                    continue
                try:
                    done = await _tmux_poll_panes(
                        self.page, self.s, self.tm, pending,
                        deep=(self.round % 5 == 4))
                except asyncio.CancelledError:
                    raise
                except Exception:
                    done = set()
                if stop.is_set():
                    break
                self.round += 1
                fresh = [w for w in pending if w.pane in done and not w.finished]
                if fresh:
                    try:
                        results = await _tmux_finish_batch(
                            self.page, self.s, self.tm, fresh)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        results = {}
                    for w in fresh:
                        if w.finished:
                            continue
                        w.result = results.get(w.pane)
                        w.finished = True
                        w.event.set()
                if stop.is_set():
                    break
                try:
                    await asyncio.wait_for(self.wake.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    delay = _tmux_next_poll(delay)
                else:
                    if self.fast:
                        delay = TMUX_POLL_FAST
                        self.fast = False
        except asyncio.CancelledError:
            pass


_TMUX_POLLERS: dict[str, _TmuxPanePoller] = {}


def _tmux_poll_script(waiters: list[_TmuxPaneWaiter]) -> str:
    """一条脚本里逐个 pane 取 capture-pane，再用 awk 只回一行 KCP 状态。
    awk 从 start 标记之后找 kcrc 结束行，找不到就仍算 running；旧任务留下的
    kcrc 行在 start 之前，不会被误认。"""
    parts = []
    for w in waiters:
        qp, qs = shlex.quote(w.pane), shlex.quote(w.start)
        parts.append(
            f"p={qp}; s={qs}; "
            "o=$(tmux capture-pane -p -t \"$p\" -S -400 2>/dev/null); "
            "printf '%s\\n' \"$o\" | awk -v p=\"$p\" -v s=\"$s\" "
            "'$0==s{seen=1;next} "
            "seen&&/^kcrc-[0-9a-f]+=-?[0-9]+$/{"
            "print \"KCP|\"p\"|done\"; found=1; exit} "
            "END{if(!found)print \"KCP|\"p\"|running\"}'")
    return "; ".join(parts)


def _tmux_parse_poll(body: list[str]) -> set[str]:
    done = set()
    for ln in body or []:
        text = ANSI.sub("", ln).strip()
        if text.startswith("KCP|"):
            parts = text.split("|")
            if len(parts) >= 3 and parts[2] == "done":
                done.add(parts[1])
    return done


def _tmux_poll_hint_script(tm: dict) -> str:
    """一条 list-panes 读完所有 pane 的 @agent_done：共享 poller 的常规轮询。
    这是提示，不是完成判据；capture-pane 里的 kcrc 标记仍由完成命令复核。"""
    q = shlex.quote(tm["session"])
    return f"tmux list-panes -s -t {q} -F '#{{pane_id}}|#{{@agent_done}}'"


def _tmux_parse_hint(body: list[str], panes: set[str]) -> set[str]:
    done = set()
    for ln in body or []:
        parts = ANSI.sub("", ln).strip().split("|", 1)
        if len(parts) == 2 and parts[0] in panes and parts[1].strip() == "1":
            done.add(parts[0])
    return done


async def _tmux_poll_panes(p: Page, s: dict, tm: dict,
                           waiters: list[_TmuxPaneWaiter],
                           deep: bool = False) -> set[str]:
    async with _tab_lock_try(s) as got:
        if not got:
            return set()                 # 控制 pane正被分配/完成命令占着，下一轮再来
        if not deep:
            out = await _tmux_control_locked(p, s, tm, _tmux_poll_hint_script(tm),
                                             readonly=True)
            return _tmux_parse_hint(out["body"], {w.pane for w in waiters})
        done: set[str] = set()
        # 一条脚本太长会把控制 pane 的 start 标记顶出可见区；按 2×2 的 pane 数分批。
        for i in range(0, len(waiters), TMUX_POLL_BATCH):
            out = await _tmux_control_locked(
                p, s, tm, _tmux_poll_script(waiters[i:i + TMUX_POLL_BATCH]),
                readonly=True)
            done |= _tmux_parse_poll(out["body"])
        return done


def _tmux_parse_finish(body: list[str], nonce: str) -> dict[str, tuple[list[str], int] | None]:
    head, tail = f"KCBF-{nonce}|", f"KCEF-{nonce}|"
    found: dict[str, tuple[list[str], int] | None] = {}
    current = None
    lines = None
    for raw in body or []:
        text = ANSI.sub("", raw).rstrip()
        if text.startswith(head):
            pane, _, rc = text[len(head):].partition("|")
            if re.fullmatch(r"-?\d+", rc):
                lines = []
                found[pane] = (lines, int(rc))
                current = pane
            else:
                found[pane] = None
                current = None
        elif text.startswith(tail):
            current = None
        elif current is not None and lines is not None:
            lines.append(raw)
    return found


async def _tmux_finish_batch(p: Page, s: dict, tm: dict,
                             waiters: list[_TmuxPaneWaiter]
                             ) -> dict[str, tuple[list[str], int] | None]:
    """一条写命令完成本轮所有 pane：取正文 + 标 idle。

    每条 pane 只回传开始标记到 kcrc 结束标记之间的少量行；超过 cap、标记不在可见区
    或正文取不全时一律不标 idle，让调用方走原来的 capture + mark_idle 保守路径——
    绝不在正文取回前把 pane 交给下一个任务。"""
    nonce = uuid.uuid4().hex[:8]
    cap = max(1, 12 // max(1, len(waiters)))
    now = int(time.time())
    seg = ("'index($0,s)==1{seen=1;next} "
           "seen&&index($0,m\"=\")==1{exit} seen{print}'")
    parts = []
    for w in waiters:
        qp, qs, qm = shlex.quote(w.pane), shlex.quote(w.start), shlex.quote(w.mark)
        parts.append(
            f"p={qp}; s={qs}; m={qm}; "
            "o=$(tmux capture-pane -p -t \"$p\" 2>/dev/null); "
            "rc=$(printf '%s\\n' \"$o\" | awk -v m=\"$m\" "
            "'index($0,m\"=\")==1{print substr($0,length(m)+2); exit}'); "
            "case \"$o\" in *\"$s\"*) seen=1;; *) seen=0;; esac; "
            "n=$(printf '%s\\n' \"$o\" | awk -v s=\"$s\" -v m=\"$m\" "
            + seg + " | wc -l); "
            f"if [ -n \"$rc\" ] && [ \"$seen\" = 1 ] && [ \"$n\" -le {cap} ]; then "
            f"tmux set-option -p -t \"$p\" @agent_state idle; "
            f"tmux set-option -p -t \"$p\" @agent_since {now}; "
            f"tmux set-option -p -t \"$p\" @agent_task ''; "
            f"tmux set-option -p -t \"$p\" @agent_rc \"$rc\"; "
            f"tmux set-option -p -t \"$p\" @agent_done ''; "
            f"tmux select-pane -t \"$p\" -T idle; "
            f"printf 'KCBF-{nonce}|%s|%s\\n' \"$p\" \"$rc\"; "
            "printf '%s\\n' \"$o\" | awk -v s=\"$s\" -v m=\"$m\" " + seg + "; "
            f"printf 'KCEF-{nonce}|%s\\n' \"$p\"; "
            f"else printf 'KCBF-{nonce}|%s|!\\nKCEF-{nonce}|%s\\n' \"$p\" \"$p\"; fi")
    out = await _tmux_control(p, s, tm, "; ".join(parts))
    return _tmux_parse_finish(out["body"], nonce)


async def _tmux_wait_pane_done(p: Page, s: dict, tm: dict, pane: str,
                               start: str, mark: str, deadline: float):
    poller = _TMUX_POLLERS.get(s["id"])
    if poller is None:
        poller = _TmuxPanePoller(s["id"], s, tm, p)
        _TMUX_POLLERS[s["id"]] = poller
    waiter = _TmuxPaneWaiter(pane, start, mark, p)
    poller.add(waiter)
    loop = asyncio.get_running_loop()
    try:
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                return "timeout"
            try:
                await asyncio.wait_for(waiter.event.wait(), timeout=remaining)
            except asyncio.TimeoutError:
                return "timeout"
            if waiter.finished:
                return waiter.result if waiter.result is not None else "fallback"
    finally:
        await poller.remove(waiter)


async def _tmux_pane_exec(p: Page, s: dict, tm: dict, pane: str, command: str,
                          timeout: int, sudo: bool = False,
                          mark: str | None = None, start: str | None = None,
                          sent: bool = False) -> dict:
    """把包装后的命令 send-keys 进 pane，等结束标记，然后取输出并归还 pane。
    超时保留 pane 不回收，返回已经产出的输出。调用方用 `sent=True` 表示命令已经
    和 busy 标记一起在分配阶段下发（少一次 SETTLE 级别的控制 pane写入）。"""
    mark = mark or _rc_mark()
    start = start or f"KCS-{mark}"
    _job_source(kind="tmux", tab=s["id"], pane=pane, start=start, mark=mark,
                label=s.get("name"))
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    last: list[str] = []
    try:
        if not sent:
            if sudo:
                await _tmux_sudo(p, s, tm, pane, timeout)
                command = _sudo_wrap(command)
            else:
                command = _pager_guard(command, {"kind": "posix"}, False)
            start, wrapped = _tmux_wrap(command, mark)
            await _tmux_send_literal(p, s, tm, pane, wrapped)
            sent = True
        while loop.time() < deadline:
            res = await _tmux_wait_pane_done(p, s, tm, pane, start, mark, deadline)
            if isinstance(res, tuple):
                body, rc = res
                return _tmux_stamp({"status": "done", "rc": rc,
                                    "body": _tmux_strip(_clean(body)),
                                    "pane": pane}, tm)
            if res == "timeout":
                break
            # 批量完成命令没能安全取回正文（输出太长 / 可见区截断）：走原来的
            # capture + mark_idle 保守路径；pane 仍是 busy，不会被别的任务复用。
            while loop.time() < deadline:
                lines = await _tmux_capture(p, s, tm, pane)
                last = lines
                _job_feed(_job_tmux_body(lines, start, mark))
                # 这里必须要求真的见到开始标记：显式 400 行范围接不住长输出，宽松
                # 模式下会返回一段从中间算起的正文，看起来成功却少了开头。
                got = _tmux_extract(lines, start, _rc_re(mark), require_start=True)
                if got is None:
                    got, lines = await _tmux_capture_deep(
                        p, s, tm, pane, start, mark)
                if got is not None:
                    body, rc = got
                    if len(_tmux_strip(body)) > 200:
                        again, _more = await _tmux_capture_deep(
                            p, s, tm, pane, start, mark)
                        if again is not None:
                            body, rc = again
                    await _tmux_mark_idle(p, s, tm, pane, rc)
                    return _tmux_stamp({"status": "done", "rc": rc,
                                        "body": _tmux_strip(_clean(body)),
                                        "pane": pane}, tm)
                await asyncio.sleep(TMUX_POLL_FAST)
            break
    except SudoRefused:
        raise
    except Exception:
        if not sent and not sudo:
            await _tmux_mark_idle(p, s, tm, pane)
        raise
    # 超时：pane 保留 busy，让人/agent 接手；输出原样带回。
    if not last:
        with contextlib.suppress(Exception):
            last = await _tmux_capture(p, s, tm, pane)
    # 超时是“尽量带点上下文回去”，不追求完整：宽松模式从中途截一段也能接受，
    # 比把整屏原文（含提示符、旧命令）全丢给 agent 更有用。
    found = _tmux_extract(last, start, _rc_re(mark))
    body = found[0] if found else last
    _job_feed(_tmux_strip(_clean(body)))
    return _tmux_stamp({"status": "running", "rc": None,
                        "body": _tmux_strip(_clean(body)), "pane": pane,
                        "note": (f"(仍在 tmux pane {pane} 中运行；该 pane 保留不回收。"
                                 f"send_key('ctrl-c', pane='{pane}') 可中断，"
                                 "tmux_status 查看 pane 池。)")}, tm)


async def _tmux_sudo(p: Page, s: dict, tm: dict, pane: str, timeout: int) -> None:
    """在目标 pane 里做 sudo -v，需要密码时把 client 临时切到该 pane，
    让 Termius 的渲染器把保存的密码打进 sudo 提示（密码不经过本进程/模型）。"""
    mark = f"kcsudo-{uuid.uuid4().hex[:8]}"
    start = f"KCS-{mark}"
    wrapped = (f"printf '\\n{start}\\n'; "
               f"SUDO_PROMPT={shlex.quote(mark)} sudo -v; "
               f"printf '\\n{mark}=%s\\n' $?")
    await _tmux_send_literal(p, s, tm, pane, wrapped)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(5, min(timeout, 60))
    asked = 0
    while loop.time() < deadline:
        await asyncio.sleep(0.3)
        lines = await _tmux_capture(p, s, tm, pane)
        got = _tmux_extract(lines, start, _rc_re(mark))
        if got is not None:
            _, rc = got
            if rc == 0:
                return
            raise SudoRefused(
                f"sudo 授权失败（exit={rc}）：{s['name']}。密码不会再试，"
                "也不会重复键入。若主机要的是 OTP，请人工在 Termius 里回答。")
        prompts = sum(1 for ln in lines if ANSI.sub("", ln).strip() == mark)
        if prompts > asked:
            if asked:
                with contextlib.suppress(Exception):
                    await _tmux_send_key(p, s, tm, pane, "ctrl-c")
                raise SudoRefused("sudo 再次要密码，说明 Termius 保存的密码被拒绝；"
                                  "已中断，不会重复键入。")
            # 把 client 切到这个 pane，让渲染器把密码打进 sudo 的提示。
            # 这一段必须独占 tab 锁：否则另一个任务的编排命令可能在切 pane 与
            # typeHostPassword 之间把 client 切走，密码就会被打进别的 shell。
            async with _tab_lock(s, wait=max(LOCK_WAIT, 30)):
                data = await p.call("read", s["id"])
                if not _tmux_status_line(data):
                    raise RuntimeError("tab 已不在 tmux 界面里；密码没有键入。")
                # 记住切换前的焦点，密码打完原样还回去——人在看任务 pane 时不该被
                # 永久拽到别处；焦点本来在 agent 的 pane 上时也回到原处。
                before = _tmux_active_pane(data)
                before_win = ""
                if before:
                    out = await _tmux_control_locked(
                        p, s, tm,
                        f"tmux display-message -p -t {shlex.quote(before)} "
                        "'#{window_id}'", readonly=True)
                    before_win = out["body"][-1].strip() if out["body"] else ""
                panes_out = await _tmux_control_locked(
                    p, s, tm,
                    f"tmux display-message -p -t {shlex.quote(pane)} '#{{window_id}}'",
                    readonly=True)
                win = panes_out["body"][-1].strip() if panes_out["body"] else ""
                if not win:
                    raise RuntimeError("无法定位任务 pane 所在窗口，密码没有键入。")
                # tmux command mode 直接执行 select-window/select-pane：此刻焦点可能
                # 停在某个任务 pane 的程序上，敲 shell 命令会把文字打进那个程序。
                await _tmux_select_window_pane(p, s, tm, win, pane)
                saw = False
                switch_deadline = loop.time() + TMUX_SWITCH_WAIT + 1.0
                while loop.time() < switch_deadline:
                    await asyncio.sleep(0.1)
                    data = await p.call("read", s["id"])
                    if any(ANSI.sub("", ln).strip() == mark
                           for ln in data.get("lines") or []):
                        saw = True
                        break
                if not saw:
                    if before and before_win:
                        with contextlib.suppress(Exception):
                            await _tmux_select_window_pane(
                                p, s, tm, before_win, before)
                    raise RuntimeError("切到任务 pane 后看不到 sudo 提示；密码没有键入。")
                await p.call("typeHostPassword", s["id"])
                asked = prompts
                # 焦点回到切换前的位置；切不回去也不影响密码已经送达。
                if before and before != pane and before_win:
                    with contextlib.suppress(Exception):
                        await _tmux_select_window_pane(
                            p, s, tm, before_win, before)
            await asyncio.sleep(0.5)
    raise SudoRefused(f"sudo 授权没有在 {timeout}s 内完成；密码未被重复键入。")


_LAST_RECLAIM: dict[str, float] = {}


async def _tmux_exec(p: Page, s: dict, command: str, timeout: int,
                     sudo: bool = False, tag: str | None = None) -> dict:
    """tmux 模式下的 run_command：分配 pane → send-keys → 等 marker → 归还。
    普通命令把“标记 busy + send-keys”合成一条编排命令；sudo 需要先单独预授权，
    保持原来的两段。"""
    tm = _read_tmux(s["id"], tag)
    if tm is None:
        # 锁外执行时 tab 可能刚被并发关闭、或 Termius 重连后换了 id：此时必须明确
        # 报「tab 已不可用」，绝不能把命令发给别的 tab 或别的 pane。
        if not any(x["id"] == s["id"] for x in await p.call("sessions")):
            raise RuntimeError(
                f"tab {s['name']} ({s['id'][:8]}) 已不可用：它已被关闭，或 Termius "
                "重连后换了 id；命令没有发送。请重新 open_local_tab / connect_host "
                "获取 tab 后重试。")
        raise RuntimeError("tab 不在 tmux 模式")
    tm = await _tmux_ensure_attached(p, s, tm)
    mark = start = wrapped = None
    sent = False
    if not sudo:
        command = _pager_guard(command, {"kind": "posix"}, False)
        mark = _rc_mark()
        start, wrapped = _tmux_wrap(command, mark)
        batch = _TMUX_ALLOCS.get(s["id"])
        if batch is None:
            batch = _TmuxAllocBatch(s["id"], s, tm, p)
            _TMUX_ALLOCS[s["id"]] = batch
        req = _TmuxAllocRequest(wrapped, p)
        batch.submit(req)
        pane = await req.future
        sent = True
    else:
        async with _tab_lock(s, wait=max(LOCK_WAIT, 30)):
            pane, _task = await _tmux_alloc_locked(p, s, tm)
    try:
        return await _tmux_pane_exec(p, s, tm, pane, command, timeout, sudo=sudo,
                                     mark=mark, start=start, sent=sent)
    finally:
        with contextlib.suppress(Exception):
            await _tmux_reclaim_maybe(p, s, tm)


async def _tmux_reclaim_now(p: Page, s: dict, tm: dict) -> list[str]:
    """按 TTL 回收 pane。非主工作窗里的任务 pane 全部到期时整窗关闭；
    主工作窗永远保留。控制窗（降级路径才有）是独立窗口，不参与回收。"""
    windows, panes = await _tmux_live(p, s, tm)
    owner = tm.get("owner") or _tmux_owner(tm.get("tag"), bool(tm.get("temp")))
    plan = _tmux_reclaim_plan(windows, panes, time.time(), TMUX_IDLE_TTL,
                              tm.get("control_window"), owner=owner)
    window_of = {x["id"]: x["window"] for x in panes}
    killed: list[str] = []
    for pane in plan["panes"]:
        try:
            await _tmux_control(p, s, tm,
                                f"tmux kill-pane -t {shlex.quote(pane)}")
        except Exception:
            continue
        killed.append(pane)
    for wid in plan["windows"]:
        try:
            await _tmux_control(p, s, tm,
                                f"tmux kill-window -t {shlex.quote(wid)}")
        except Exception:
            continue
        killed += [pid for pid, win in window_of.items()
                   if win == wid and pid not in killed]
    return killed


async def _tmux_reclaim_maybe(p: Page, s: dict, tm: dict) -> list[str]:
    now = time.time()
    if now - _LAST_RECLAIM.get(s["id"], 0) < TMUX_RECLAIM_EVERY:
        return []
    _LAST_RECLAIM[s["id"]] = now
    return await _tmux_reclaim_now(p, s, tm)


async def _tmux_busy_panes(p: Page, s: dict, tm: dict,
                           locked: bool = False) -> list[dict]:
    if locked:
        _windows, panes = await _tmux_live_locked(p, s, tm)
    else:
        _windows, panes = await _tmux_live(p, s, tm)
    owner = tm.get("owner") or _tmux_owner(tm.get("tag"), bool(tm.get("temp")))
    return [p for p in panes
            if p["state"] == "busy" and p.get("owner") == owner]


def _tmux_primary_work(tm: dict, windows: list[dict], owner: str) -> str | None:
    """不自动关闭的那个工作窗口：老状态可能记在工作窗口上，新状态记的是独立控制窗
    （不在 work_ids 里），那就退回索引最小的工作窗口。只看本客户端 owner 的窗口。"""
    work = _tmux_work_windows(windows, owner)
    if not work:
        return None
    recorded = tm.get("control_window")
    if any(w["id"] == recorded for w in work):
        return recorded
    return min(work, key=lambda w: int(w.get("index") or 0))["id"]


async def _tmux_cleanup(p: Page, s: dict, tm: dict,
                        kill_session: bool = False, locked: bool = False) -> dict:
    """归还/回收：空闲 pane 可以销毁；busy 的、用户手工开的 pane 一律不碰。
    tab 关闭时 kill_session=true；只要还有 busy 就不杀会话，让任务继续跑。

    非主工作窗里只要任务 pane 全是 idle（或本来就没有任务 pane），就整窗关掉，
    而不是逐格 kill-pane 留下空窗口。控制窗（降级路径才有）不走这里的任务回收
    规则，只在带外恢复并过了宽限期后由 _tmux_maybe_retire_control 单独收掉。"""
    ctl = _tmux_control_locked if locked else _tmux_control
    try:
        if locked:
            windows, panes = await _tmux_live_locked(p, s, tm)
        else:
            windows, panes = await _tmux_live(p, s, tm)
    except Exception as e:
        return {"error": str(e) or e.__class__.__name__}
    # 带外恢复且过了宽限期时，顺手收掉降级留下的控制窗。上面的窗口/pane 表是回收
    # 前快照；cleanup 只动 work 窗口，删控制窗不会影响这份回收计划。
    kind, _why = await _tmux_oob_ready(p, s, tm)
    if kind:
        if locked:
            await _tmux_maybe_retire_control(p, s, tm, kind)
        else:
            # 不带锁进来时，回收也要和可能的降级键入串行：销毁的正是控制 pane，
            # 不能和“正在往它里面敲命令”撞在一起。
            async with _tab_lock(s, wait=max(LOCK_WAIT, 30)):
                await _tmux_maybe_retire_control(p, s, tm, kind)
    owner = tm.get("owner") or _tmux_owner(tm.get("tag"), bool(tm.get("temp")))
    busy = [p for p in panes if p["state"] == "busy" and p.get("owner") == owner]
    # 用户手开的 pane、另一个客户端的窗口/pane 都算 foreign：它们既不能被回收，
    # 也阻止 kill-session 把共享会话整个端掉。
    foreign = [p for p in panes if p.get("owner") != owner]
    primary = _tmux_primary_work(tm, windows, owner)
    # 主工作窗至少留一格：清空它会让 tmux 关窗（唯一窗口时连会话一起消失），
    # tab 仍 attach 着就再也发不了命令。空闲 pane 全在回收名单里时保留最新的一格。
    anchor = None
    if primary:
        primary_panes = [p for p in panes if p["window"] == primary]
        if primary_panes and all(p.get("owner") == owner and p["state"] == "idle"
                                 for p in primary_panes):
            anchor = max(primary_panes,
                         key=lambda p: (p["since"] or 0, p["id"]))["id"]
    killed = []
    closed: list[str] = []
    closed_ids: set[str] = set()
    for w in _tmux_work_windows(windows, owner):
        if w["id"] == primary:
            continue                    # 主工作窗是任务池的锚点，永不关闭
        mine = [p for p in panes if p["window"] == w["id"]]
        if any(p.get("owner") != owner for p in mine):
            continue                    # 用户 / 别的客户端的 pane：整窗保留
        tasks = [p for p in mine
                 if p["state"] not in (TMUX_CONTROL_STATE, TMUX_DASHBOARD_STATE)]
        if not all(p["state"] == "idle" for p in tasks):
            continue                    # 还有 busy / 用户 pane：保留窗口
        try:
            await ctl(p, s, tm, f"tmux kill-window -t {shlex.quote(w['id'])}")
        except Exception:
            continue
        closed.append(w["id"])
        closed_ids.add(w["id"])
        killed += [p["id"] for p in mine]
    for item in panes:
        if item["state"] != "idle" or item.get("owner") != owner \
                or item["window"] in closed_ids or item["id"] == anchor:
            continue
        try:
            await ctl(p, s, tm, f"tmux kill-pane -t {shlex.quote(item['id'])}")
        except Exception:
            continue
        killed.append(item["id"])
    session_killed = False
    if kill_session and not busy and not foreign:
        with contextlib.suppress(Exception):
            res = await ctl(p, s, tm,
                            f"tmux kill-session -t {shlex.quote(tm['session'])}")
            # Only a kill that really succeeded may forget the state. The tmux
            # command can fail (a stale session name, a server this channel cannot
            # reach) and still return normally; clearing the cache on that failure is
            # how a live shared tab lost its .tmux while .shared and the session
            # stayed alive.
            if isinstance(res, dict) and res.get("rc") == 0:
                session_killed = True
                _clear_tmux(s["id"])
    return {"killed": killed, "busy": [p["id"] for p in busy],
            "foreign": [p["id"] for p in foreign],
            "closed": closed, "session_killed": session_killed}


def _wsl_path(path: Path) -> str:
    """本机 Windows 路径 → WSL 里能访问的路径。只用于 Windows 的 tmux 承载。"""
    posix = path.resolve().as_posix()
    m = re.fullmatch(r"([A-Za-z]):/(.*)", posix)
    if m:
        return f"/mnt/{m.group(1).lower()}/{m.group(2)}"
    return posix


def _win_drive_to_wsl(path: str) -> str:
    """`C:/Users/x` → `/mnt/c/Users/x`；已经不是盘符路径就原样返回。"""
    m = re.fullmatch(r"([A-Za-z]):[/\\](.*)", path)
    if m:
        return f"/mnt/{m.group(1).lower()}/{m.group(2).replace(chr(92), '/')}"
    return path


async def _tmux_windows_temp(p: Page, s: dict, tm: dict,
                             timeout: float) -> tuple[str, str] | None:
    """SSH 到 Windows 的主机临时目录：SFTP 侧的 `C:/...`，以及 WSL 侧的 `/mnt/c/...`。

    为什么必须两边各算一份：SFTP 是 Windows 的 OpenSSH 在看盘，写进 WSL 的 /tmp 它
    根本看不见；而脚本最终是在 WSL 的 tmux pane 里执行的，Windows 的 C:\\ 在那边只有
    /mnt/c 这一个名字。两边任一对不上，run_script 就只剩「上传成功却找不到文件」。

    问的是主机自己的 shell（`host_side`），不是 WSL —— 这个路径本来只有 Windows
    知道。答不出来就不要猜 `/tmp`，返回 None 让调用方明确失败。"""
    cached = tm.get("win_temp")
    if isinstance(cached, dict) and cached.get("sftp") and cached.get("wsl"):
        return cached["sftp"], cached["wsl"]
    script = ("d=$(cygpath -w /tmp 2>/dev/null); [ -n \"$d\" ] || d=$TEMP; "
              "[ -n \"$d\" ] || d=$LOCALAPPDATA; "
              "printf 'KCTMP=%s\\n' \"$d\"")
    try:
        res = await _tmux_oob_run_raw(p, s, tm, script, timeout, host_side=True)
    except Exception:
        return None
    found = ""
    for ln in res["lines"]:
        m = re.match(r"\s*KCTMP=(.+?)\s*$", ln)
        if m:
            found = m.group(1)
    if not found:
        return None
    sftp = found.replace("\\", "/").rstrip("/")
    wsl = _win_drive_to_wsl(sftp)
    if wsl == sftp:                        # 不是盘符路径：WSL 里根本到不了
        return None
    # 记到状态文件里，而不是只留在这次的 tm 上：下一个进程（或同一个进程的另一次
    # run_script）不必再问一遍，也就少一次「带外通道恰好不可用」的机会。
    # 写回的是 tm 本身：共享 tab 的状态文件有多份身份分节，无标签读取会因歧义返回
    # None，那时写一份没有 owner 的扁平记录会把别人的分节整份抹掉。
    with contextlib.suppress(Exception):
        tm["win_temp"] = {"sftp": sftp, "wsl": wsl}
        _write_tmux(s["id"], tm)
    tm["win_temp"] = {"sftp": sftp, "wsl": wsl}
    return sftp, wsl


async def _tmux_run_script(p: Page, s: dict, tm: dict, text: str, args: str,
                           interpreter: str | None, timeout: int,
                           sudo: bool, tag: str | None = None) -> dict:
    """tmux 模式下的 run_script：先上传成临时文件，再在 pane 里执行。
    多行脚本绝不拼进 send-keys 的字符串。`tag` 必须往 `_tmux_exec` 传：状态文件
    按身份分节，缺了就只剩 `tmp/<token>` 那节，带 tag 的 tab 会被误判成「不在
    tmux 模式」而整体失败。"""
    shebang = text.startswith("#!")
    words = shlex.split(interpreter) if interpreter else ([] if shebang else ["sh"])
    if interpreter is not None and not words:
        raise ValueError("interpreter is empty")
    stage: Path | None = None
    remote: str | None = None
    local: Path | None = None
    try:
        if (s.get("protocol") or "").lower() == "ssh":
            stage = _stage_content(text.encode())
            name = f".kc-{uuid.uuid4().hex[:8]}.sh"
            if tm.get("wsl"):
                # Windows 主机：SFTP 落在 Windows 的盘上，执行的却是 WSL 里的 pane。
                # 两边坐标不同，必须各算一份，否则上传成功了 pane 也找不到这个文件。
                spots = await _tmux_windows_temp(p, s, tm, max(10, min(timeout, 30)))
                if not spots:
                    raise RuntimeError(
                        "这台主机的 tmux 在 WSL 里，而 Windows 侧的临时目录没能问到；"
                        "脚本无处可放，没有执行。请确认带外通道可用后重试。")
                win_dir, wsl_dir = spots
                remote = f"{win_dir}/{name}"
                run_path = f"{wsl_dir}/{name}"
            else:
                remote = f"/tmp/{name}"
                run_path = remote
            size = stage.stat().st_size
            got = await _sftp_call(
                p, s, "sftpPut",
                (str(stage.resolve()), remote, 0o700, size, timeout),
                max(20, min(timeout, 120)), f"SFTP upload of the script to {remote}")
            if got.get("size") != size:
                raise RuntimeError(f"脚本上传不完整（{got.get('size')} != {size} 字节）；"
                                   "没有执行。")
        else:
            XFER_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd, name = tempfile.mkstemp(dir=XFER_DIR, prefix=".kc-tmux-", suffix=".sh")
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
            os.chmod(name, 0o700)
            local = Path(name)
            run_path = _wsl_path(local) if tm.get("wsl") else local.as_posix()
        if shebang and not interpreter:
            command = shlex.quote(run_path)
        else:
            command = " ".join(shlex.quote(w) for w in words) + " " + shlex.quote(run_path)
        if args:
            command += " " + args
        return await _tmux_exec(p, s, command, timeout, sudo=sudo, tag=tag)
    finally:
        # 脚本是调用方的文本，任务结束后不留在主机上。POSIX 下删除正在执行的脚本是
        # 安全的（解释器持有 inode）；上传失败也会走到这里。
        if remote:
            with contextlib.suppress(Exception):
                await _sftp_call(p, s, "sftpUnlink", (remote, timeout),
                                 max(10, min(timeout, 60)), "removing the temp script")
        if local is not None:
            with contextlib.suppress(OSError):
                local.unlink(missing_ok=True)
        if stage is not None:
            with contextlib.suppress(OSError):
                stage.unlink(missing_ok=True)


def _rc_bit(out: dict) -> str:
    """The exit code and, when it did not finish, why."""
    bit = f" exit={out['rc']}" if out["rc"] is not None else " exit=?"
    status = out["status"]
    if status == "returned":
        bit += (" status=returned (the tab came back to a prompt, but no exit-code "
                "marker did; a pager was exited automatically, so the output may be "
                "incomplete)")
    elif status == "closed":
        bit += (" status=closed (the tab was closed because it could not be recovered; "
                "the output ends here)")
    elif status == "running":
        pane = out.get("pane")
        bit += (f" status=running (still running in tmux pane {pane or '?'}; the tab "
                "stays usable and other panes keep working. send_key('ctrl-c', "
                f"pane='{pane}') interrupts it, tmux_status shows the pool)")
    elif status != "done":
        bit += (f" status={status} (NOT necessarily finished; the tab is blocked until "
                "send_key('ctrl-c') or send_key('q') escapes it)")
    elif out["rc"] is None:
        bit += " (no exit-code marker came back: a trailing comment or an interactive "\
               "program can swallow it)"
    return bit


def _fmt_result(name: str, out: dict, cap: int) -> str:
    """One short header line, then the output. The command itself is NOT repeated: the
    caller sent it and paying for it twice is the single largest waste in a long script."""
    text = f"[{name}]" + _rc_bit(out) + "\n" + (
        _cap(out["body"], cap) if out["body"] else "(no output)")
    if out.get("note"):
        text += "\n" + out["note"]
    if out.get("degraded"):
        why = str(out.get("degraded_reason") or "")[:OOB_DIAG_LIMIT]
        text += ("\n(tmux 带外通道已降级为屏幕通道"
                 + (f"：{why}" if why else "") + ")")
    return text


@mcp.tool(annotations=EXEC)
async def run_command(command: str, session: str | None = None, timeout: int = 30,
                      sudo: bool = False, session_tag: str | None = None) -> str:
    """EXECUTE one shell command line and return its OUTPUT and its EXIT CODE
    (`exit=N`). The command text is not echoed back, so there is no need to add
    `; echo RC=$?` or a success marker yourself.

    With `session_tag`, the tag's idle tab is reused (or a tagged Local Terminal is
    opened), and `session=` may name a tab that tag has claimed. Without it, a temporary
    Local Terminal is opened, the command runs there, and the tab is closed immediately
    -- whether it succeeded, failed or timed out. `session=` needs a tag, because an
    untagged call must not keep or close a tab it did not create.

    `sudo=true` runs it as root: Termius types its own saved password for the host, which
    is never read by this server and never returned. A prompt it cannot answer is
    interrupted rather than left hanging.
    Still running or waiting for input at `timeout`: returns what it has with a status.
    A pager (git log/diff, man, systemctl and friends) is exited with q automatically; a
    tab this session_tag opened is closed if neither q nor ctrl-c recovers it. On an own
    PowerShell/cmd tab the pager-disabling variables are set once in the tab's own
    environment, so the caller's command line itself stays clean.
    In tmux mode the command runs in a task pane (up to 3 per window behind the dashboard
    pane, then a new window),
    so several calls can run at once. Completion is the exit-code marker, not a prompt; a
    timeout keeps the pane and reports status=running with its id. Pane-pool orchestration
    uses an out-of-band channel and never reads the terminal screen; only the command
    itself goes into the pane through send-keys, so the human still sees it. If that
    channel is unavailable the result says it was degraded to the screen path.
    For a whole script or a file, use run_script / put_file instead of pasting one line.

    Long task: this call blocks in the foreground for TERMIUS_TOOL_WAIT_SECONDS
    (default 45 s, capped at 100 s); a command still running then returns
    `status=running job=<id>` immediately. Poll `job_output(job=<id>)` for the output
    since the previous poll, whether it finished, and its exit code. `timeout` still
    bounds the job itself (unchanged), not this call's foreground wait."""
    if _JOB_CURRENT.get() is None:
        return await _dispatch_job(
            "run_command", _sanitize_session_tag(session_tag),
            run_command(command=command, session=session, timeout=timeout,
                        sudo=sudo, session_tag=session_tag),
            None)
    if "\n" in command or "\r" in command:
        raise ValueError("one command per call (no newlines); use run_script for a script")
    timeout = max(1, min(timeout, JOB_TIMEOUT_MAX_SECONDS))
    tag = _sanitize_session_tag(session_tag)
    if not tag:
        if session is not None:
            raise RuntimeError("run_command 的 session= 需要 session_tag；未传时临时 tab "
                               "不属于调用方。请传 session_tag 后重试。")
        async with Page() as p:
            if p.windows > 1:
                raise RuntimeError(_window_warning(p) + " Nothing was run.")
            s = await _open_temp_local(p)
            await _tmux_after_connect(p, s, None, temp=True)
            out, close_note, err = None, "", None
            try:
                if _read_tmux(s["id"]):
                    out = await _tmux_exec(p, s, command, timeout, sudo=sudo)
                else:
                    async with _tab_lock(s):
                        out = await _exec(p, s, command, timeout, sudo=sudo)
            except Exception as e:
                err = e
            finally:
                close_note = await _close_temp(p, s)
            if err is not None:
                if "未能关闭" in close_note:
                    raise RuntimeError(f"{err}; {close_note}") from err
                raise err
            _job_record_out(out)
            return _fmt_result(s["name"], out, MAX_LINES) + (
                f"\n{_temp_note(s, True)}" if _temp_note(s, True) else "")

    async with Page() as p:
        tm = None
        out = None
        async with _tag_lock(tag):
            if session is not None:
                s = await _resolve(p, session, strict=True, tag=tag)
            else:
                sessions = await p.call("sessions")
                _sweep_markers(sessions, tag=tag)
                s, _opened = await _tab_for_run(p, sessions, tag)
            tm = _read_tmux(s["id"], tag)
            if tm is None:
                async with _tab_lock(s):
                    _require_claim(s, tag)
                    out = await _exec(p, s, command, timeout, sudo=sudo, tag=tag,
                                      setup_pager_env=True)
                    _touch_claim(s, tag)
            else:
                # 选 tab / 认领在 tag 锁内完成；真正的长任务在锁外跑，pane 之间可并行。
                _require_claim(s, tag)
        if tm is not None:
            out = await _tmux_exec(p, s, command, timeout, sudo=sudo, tag=tag)
            _touch_claim(s, tag)
    _job_record_out(out)
    return _fmt_result(s["name"], out, MAX_LINES)


@mcp.tool(annotations=EXEC)
async def run_bash(command: str, session: str | None = None, timeout: int = 30,
                   sudo: bool = False, session_tag: str | None = None) -> str:
    """EXECUTE one command line with BASH semantics and return its OUTPUT and its EXIT
    CODE (`exit=N`). Use this instead of run_command when the line contains `&&`, `||`,
    a pipe, `$(...)`, a redirection or bash quoting and the tab may not be a POSIX shell:
    on a Windows Local Terminal (PowerShell, cmd or fish) the line is run by Git Bash,
    not typed into the tab's own shell, so it means on every tab what it means in bash.
    On a POSIX tab this is exactly run_command.

    The line goes to a file Git Bash reads; the tab's shell never parses it, so quotes,
    `$VAR`, backslashes, `!` and Chinese reach bash unchanged. After a Git Bash run the
    tab's current directory is moved to where bash ended, so the next run_bash /
    run_command starts there. `exit N` comes back as `exit=N`, and a missing command as
    bash's 127.

    With `session_tag`, the tag's idle tab is reused (or a tagged Local Terminal is
    opened), and `session=` may name a tab that tag has claimed. Without it, a temporary
    Local Terminal is opened, the line runs there, and the tab is closed immediately --
    whether it succeeded, failed or timed out. `session=` needs a tag, because an
    untagged call must not keep or close a tab it did not create.

    One line per call (no newlines): use `run_script(interpreter="bash")` for a multi-line
    script. `sudo=true` is supported on a POSIX shell only; on PowerShell/cmd/fish the
    call is refused instead of running with different privileges. A non-POSIX REMOTE tab
    is refused too: Git Bash is on this machine, so the line would run on the wrong
    computer. Still running or waiting for input at `timeout`: returns what it has with a
    status and the tab is blocked until send_key('ctrl-c'), exactly like run_command.

    Long task: this call blocks for TERMIUS_TOOL_WAIT_SECONDS (default 45 s, capped at
    100 s); a command still running then returns `status=running job=<id>` immediately.
    Poll `job_output(job=<id>)` for new output, state and the final exit code.
    `timeout` still bounds the job itself."""
    if _JOB_CURRENT.get() is None:
        return await _dispatch_job(
            "run_bash", _sanitize_session_tag(session_tag),
            run_bash(command=command, session=session, timeout=timeout,
                     sudo=sudo, session_tag=session_tag),
            None)
    if "\n" in command or "\r" in command:
        raise ValueError("one command per call (no newlines); use "
                         'run_script(interpreter="bash") for a multi-line bash script')
    if not command.strip():
        raise ValueError("empty command")
    timeout = max(1, min(timeout, JOB_TIMEOUT_MAX_SECONDS))
    tag = _sanitize_session_tag(session_tag)
    if not tag:
        if session is not None:
            raise RuntimeError("run_bash 的 session= 需要 session_tag；未传时临时 tab "
                               "不属于调用方。请传 session_tag 后重试。")
        async with Page() as p:
            if p.windows > 1:
                raise RuntimeError(_window_warning(p) + " Nothing was run.")
            s = await _open_temp_local(p)
            await _tmux_after_connect(p, s, None, temp=True)
            out, note, err = None, "", None
            try:
                if _read_tmux(s["id"]):
                    out = await _tmux_exec(p, s, command, timeout, sudo=sudo)
                else:
                    async with _tab_lock(s):
                        out, note = await _run_bash_locked(p, s, command, timeout, sudo)
            except Exception as e:
                err = e
            finally:
                close_note = await _close_temp(p, s)
            if err is not None:
                if "未能关闭" in close_note:
                    raise RuntimeError(f"{err}; {close_note}") from err
                raise err
            temp_note = _temp_note(s, True)
            tail = "\n".join(x for x in (note, temp_note) if x)
            _job_record_out(out)
            return _fmt_result(s["name"], out, MAX_LINES) + (f"\n{tail}" if tail else "")

    async with Page() as p:
        tm = None
        out, note = None, ""
        async with _tag_lock(tag):
            if session is not None:
                s = await _resolve(p, session, strict=True, tag=tag)
            else:
                sessions = await p.call("sessions")
                _sweep_markers(sessions, tag=tag)
                s, _opened = await _tab_for_run(p, sessions, tag)
            tm = _read_tmux(s["id"], tag)
            if tm is None:
                async with _tab_lock(s):
                    _require_claim(s, tag)
                    out, note = await _run_bash_locked(p, s, command, timeout, sudo,
                                                       tag=tag)
                    _touch_claim(s, tag)
            else:
                _require_claim(s, tag)
        if tm is not None:
            out = await _tmux_exec(p, s, command, timeout, sudo=sudo, tag=tag)
            _touch_claim(s, tag)
    _job_record_out(out)
    return _fmt_result(s["name"], out, MAX_LINES) + (f"\n{note}" if note else "")


_JOB_TEXT_KINDS = {"run_on_host", "put_file", "get_file", "install_tmux"}


@mcp.tool(annotations=READ)
async def job_output(job: str, session_tag: str | None = None) -> str:
    """Poll a background job created when a long call returned
    `status=running job=<id>`. Covers run_command, run_bash, run_script, run_on_host,
    put_file, get_file and install_tmux.

    Returns only the output that appeared since the previous poll, whether the job has
    finished, and -- once it has -- its exit code (for run_on_host: 0 only when every
    host succeeded). For put_file/get_file it also reports bytes transferred / total /
    percentage, current and average speed, and the estimated time left. A job is kept
    for two hours. `session_tag` must match the tag that created the job; an untagged
    job can be polled without one."""
    tag = _sanitize_session_tag(session_tag)
    _prune_jobs()
    entry = _job_get(job, tag)
    if not entry.finished:
        captured = await _job_capture(entry)
        if captured is not None:
            entry.body = captured
    body = (entry.final_body
            if entry.finished and entry.final_body is not None else entry.body)
    delta = _job_delta(entry.emitted, body)
    entry.emitted = list(body)
    elapsed = entry.elapsed()
    if entry.finished:
        rc = "none" if entry.rc is None else str(entry.rc)
        head = (f"[{entry.id}] status={entry.exec_status} finished=yes exit={rc} "
                f"kind={entry.kind} (elapsed {elapsed:.1f}s)")
    else:
        head = (f"[{entry.id}] status=running finished=no kind={entry.kind} "
                f"(elapsed {elapsed:.1f}s)")
    lines = [head]
    if entry.direction:
        done, total = await _job_transfer_progress(entry)
        lines.append(_job_progress_line(done, total, entry.direction))
        lines.append(_transfer_status_line(entry, done, total))
    if delta:
        lines.append(_cap(delta, MAX_LINES))
    elif entry.finished:
        lines.append("(自上次查询以来没有新输出；作业已结束)")
    else:
        lines.append("(自上次查询以来没有新输出)")
    if entry.finished and entry.error:
        lines.append(f"error: {entry.error}")
    if (entry.finished and entry.text and not entry.text_emitted
            and entry.kind in _JOB_TEXT_KINDS):
        lines.append(f"结果：{entry.text}")
        entry.text_emitted = True
    return "\n".join(lines)


@mcp.tool(annotations=READ)
async def shell_info(session: str | None = None,
                     session_tag: str | None = None) -> str:
    """Show which shell this tab was identified as (posix/bash/zsh/sh, powershell, cmd or
    fish), when it was detected, and the line the shell itself produced as evidence. The
    identification is cached per tab; use reset_shell to forget and probe again.
    `session_tag` is required so another tag's tabs cannot be inspected."""
    tag = _require_tag(_sanitize_session_tag(session_tag), "shell_info")
    async with Page() as p:
        s = await _resolve(p, session, tag=tag)
    info = _read_shell(s["id"])
    if info is None:
        return (f"[{s['name']}] shell not identified yet. The first command typed into this "
                f"tab probes it; reset_shell(session='{s['id'][:8]}') probes now.")
    if info.get("kind") == "unknown":
        return (f"[{s['name']}] shell NOT identified: {info.get('reason')}. "
                f"Evidence: {info.get('evidence') or '(none)'}. The next command will fail "
                f"without typing; fix the tab, then call reset_shell(session='{s['id'][:8]}').")
    return (f"[{s['name']}] shell={_shell_name(info)} (kind={info['kind']}); "
            f"detected {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(info.get('at', 0)))}; "
            f"evidence: {info.get('evidence') or '(none)'}")


@mcp.tool(annotations=EXEC)
async def reset_shell(session: str | None = None, detect: bool = True,
                      session_tag: str | None = None) -> str:
    """Forget a tab's cached shell identification and (default) probe it again now.
    detect=true types the probe, so the tab must be claimed by this tag; detect=false
    only forgets the answer, and the next command probes it. `session_tag` is required.

    In tmux mode detect=true is refused: the probe would be typed into whichever window
    the human is looking at. The cached answer from before attach is still valid;
    detach / reconnect the tab if it really must be re-probed."""
    tag = _require_tag(_sanitize_session_tag(session_tag), "reset_shell")
    async with _tag_lock(tag):
        async with Page() as p:
            s = await _resolve(p, session, strict=True, tag=tag)
            tm = _read_tmux(s["id"], tag)
            if tm and detect:
                raise RuntimeError(
                    "tab 在 tmux 模式下，不能直接重新探测 shell：探测命令可能打进"
                    "用户正在看的任务 pane。缓存的 shell 识别仍然有效；如确需重测，"
                    "请先在该 tab 里 detach tmux，或关闭后重新 connect_host。"
                    "detect=false 仍然可以只清除缓存。")
            if not detect:
                _clear_shell(s["id"])
                return (f"[{s['name']}] shell identification forgotten; it will be probed "
                        "again by the next command.")
            async with _tab_lock(s):
                _require_claim(s, tag)
                _raise_if_dirty(s)
                _clear_shell(s["id"])
                info = await _detect_shell(p, s)
                _write_shell(s["id"], info)
                _touch_claim(s, tag)
    if info.get("kind") == "unknown":
        return (f"[{s['name']}] shell NOT identified: {info.get('reason')}. "
                f"Evidence: {info.get('evidence') or '(none)'}")
    return (f"[{s['name']}] shell={_shell_name(info)} (kind={info['kind']}); cached; "
            f"evidence: {info.get('evidence') or '(none)'}")


def _tmux_package_install_cmd(path: str) -> str:
    """离线安装包对应的安装命令（在目标主机上以 root 运行）。"""
    q = shlex.quote(path)
    low = path.lower()
    if low.endswith(".deb"):
        return f"apt-get install -y {q} || dpkg -i {q}"
    if low.endswith(".rpm"):
        return f"rpm -Uvh {q} || dnf install -y {q}"
    if low.endswith((".tar.gz", ".tgz", ".tar.xz")):
        flag = "xJf" if low.endswith(".tar.xz") else "xzf"
        # 不出现双引号：这段最终会进 cmd 的外层双引号命令。
        return (f"d=$(mktemp -d); tar {flag} {q} -C $d; "
                "cd $d/*; "
                "if [ -x ./configure ]; then ./configure && make && make install; "
                "else make && make install; fi")
    return f"dpkg -i {q} || rpm -Uvh {q}"


def _tmux_reap_run_cmd(run_path: str) -> str:
    """只跑安装器里的旧 tmux 清理（REAP_ONLY 模式），不进入任何安装层。"""
    return f"KC_TMUX_REAP_ONLY=1 sh {shlex.quote(run_path)}"


def _tmux_reap_then(install: str, run_path: str) -> str:
    """把清理排在安装命令之前：离线包路径同样先清旧 server，再替换二进制。"""
    return f"{_tmux_reap_run_cmd(run_path)}; {install}"


def _tmux_reap_failed_mark(exc: BaseException) -> str:
    """清理这一步自身失败（例如清理脚本投递不了）时的摘要标记；安装照常继续。"""
    reason = " ".join(str(exc).split()).replace("|", "/")[:120]
    return f"KCSTAGE|reap|failed|清理脚本无法投递：{reason or type(exc).__name__}"


async def _tmux_install_script(p: Page, s: dict, skind: str, script: str,
                               timeout: int, wsl: bool = False) -> dict:
    """在普通 shell 里跑安装脚本。Windows 走 WSL（不装原生 tmux）。

    与 tmux 配置脚本同一条投递路径：PowerShell / cmd 下安装脚本同样含双引号，
    内联会被 PowerShell 5.1 截断，所以先落盘再按路径执行。其他 shell 的契约不变。"""
    if skind in ("powershell", "cmd"):
        async with _tmux_staged_script(p, s, skind, script, timeout) as cmd:
            return await _exec(p, s, cmd, timeout, sudo=False, tag=None)
    cmd = _tmux_host_cmd(skind, script, wsl)
    return await _exec(p, s, cmd, timeout, sudo=False, tag=None)


@mcp.tool(annotations=READ)
async def tmux_status(session: str | None = None,
                      session_tag: str | None = None) -> str:
    """Show this tab's tmux hosting state: session name, control mode, and every
    window / pane with its state (control / dashboard / idle / busy), foreground
    command, idle time and last exit code. `control-mode` is one of
    `borrowed-dashboard` (the degraded screen path is using this identity's dashboard
    pane as its control pane), `independent-window` (the fallback `kcctl-*` window),
    or `none` (out-of-band orchestration, no control pane). Exactly one work window
    holds this identity's dashboard (reported as `dashboard-window`/`dashboard-pane`,
    and marked on its window line); every other work window is marked `[no dashboard]`.
    Each work window holds up to 3 task panes. Use it to see whether a timed-out task
    is still running and whether the pane pool converged (no leaked panes). A plain
    tab reports that it has no tmux state.
    `session_tag` is required so another tag's tab cannot be inspected."""
    tag = _require_tag(_sanitize_session_tag(session_tag), "tmux_status")
    async with Page() as p:
        s = await _resolve(p, session, tag=tag)
        tm = _read_tmux(s["id"], tag)
        if tm is None:
            data = await p.call("read", s["id"])
            if _tmux_status_line(data):
                return (f"[{s['name']}] tab 在一个不由本服务器管理的 tmux client 里；"
                        "没有可报告的 pane 池。\n" + _tmux_ask_status_line(s))
            return (f"[{s['name']}] plain 模式：该 tab 没有 tmux 承载。\n"
                    + _tmux_ask_status_line(s))
        try:
            tm = await _tmux_ensure_attached(p, s, tm)
            windows, panes = await _tmux_live(p, s, tm)
            kind, _why = await _tmux_oob_ready(p, s, tm)
            if kind:
                q = shlex.quote(tm["session"])
                out = await _tmux_control(
                    p, s, tm,
                    f"tmux display-message -p -t {q} '#{{pane_id}}|#{{window_name}}'",
                    readonly=True)
                line = (out["body"][-1] if out["body"] else "").strip()
                active_pane, _, active = line.partition("|")
                on_control = bool(active_pane) and active_pane == tm.get("control_pane")
            else:
                data = await p.call("read", s["id"])
                active = _tmux_active_window(data)
                active_pane = _tmux_active_pane(data)
                on_control = _tmux_on_control(data, tm)
        except Exception as e:
            deg = _tmux_degraded_note(tm)
            return (f"[{s['name']}] tmux 状态无法读取：{e}\n"
                    + (f"{deg}\n" if deg else "")
                    + _tmux_ask_status_line(s))
    cwin = tm.get("control_window")
    owner = tm.get("owner") or _tmux_owner(tm.get("tag"), bool(tm.get("temp")))
    ctl_mode = _tmux_control_mode(tm, windows, panes)
    found_dash = _tmux_find_dashboard(windows, panes, owner,
                                      tm.get("work_base") or tm.get("work_name"))
    dash_window = found_dash[0] if found_dash else None
    dash_pane = found_dash[1] if found_dash else None
    # 会话是共享的：只报告本客户端的窗口，以及这些窗口里的 pane（用户可能在里面
    # 手工 split 过一格，它没有 owner，但值得显示为 foreign）。
    shown_windows = [w for w in windows if w.get("owner") == owner]
    shown_ids = {w["id"] for w in shown_windows}
    # 会话是共享的：兄弟客户端的 window 不属于本视图，隐藏它们本身没错，但必须
    # 明说，否则会被误判成「别人的 window 被删了」。没有 owner 的窗口是用户手开
    # 的，不是客户端 window，不计入。
    foreign_windows = [w for w in windows
                       if w.get("owner") and w.get("owner") != owner]
    shown_panes = [x for x in panes
                   if x.get("owner") == owner or x["window"] in shown_ids]
    lines = [f"[{s['name']}] tmux={tm.get('version') or '?'} session={tm['session']} "
             f"control-mode={ctl_mode} control-window={cwin or 'none'}"
             + (f" (index {tm.get('control_index')})" if cwin else "")
             + f" control-pane={tm.get('control_pane') or 'none'} "
             f"dashboard-window={dash_window['id'] if dash_window else 'none'} "
             f"dashboard-pane={dash_pane['id'] if dash_pane else 'none'} "
             f"active-window={active or '?'} active-pane={active_pane or '?'}"
             + (" [on control pane]" if on_control else "")]
    for w in shown_windows:
        kind = w.get("kind") or "other"
        mark = ""
        if w.get("kind") == TMUX_WORK_KIND:
            mark = (" [dashboard]" if dash_window is not None
                    and w["id"] == dash_window["id"] else " [no dashboard]")
        lines.append(f"  window {w['id']} #{w['index']} {w['name']} ({kind}){mark}")
    if foreign_windows:
        lines.append(
            f"  另有 {len(foreign_windows)} 个其它客户端的 window 不在本视图"
            "（它们仍在同一个 tmux 会话里，没有被删除）；查看全局："
            f"tmux list-windows -t {shlex.quote(tm['session'])}")
    if not shown_panes:
        lines.append("  (no panes)")
    for x in shown_panes:
        idle = (f"{int(time.time() - x['since'])}s"
                if x["state"] == "idle" and x["since"] else "-")
        copy_mode = "yes" if x["mode"] == "1" else "no"
        bits = [f"  pane {x['id']} win={x['window']} state={x['state'] or 'foreign'}",
                f"cmd={x['cmd'] or '?'}", f"copy-mode={copy_mode}"]
        if x["id"] == tm.get("control_pane"):
            bits.append("(dashboard borrowed as control)"
                        if ctl_mode == "borrowed-dashboard" else "(control pane)")
        if x["state"] == TMUX_DASHBOARD_STATE:
            bits.append("(dashboard)")
        if idle != "-":
            bits.append(f"idle={idle}")
        if x.get("task"):
            bits.append(f"task={x['task']}")
        lines.append(" ".join(bits))
    deg = _tmux_degraded_note(tm)
    if deg:
        lines.append(deg)
    lines.append(_tmux_ask_status_line(s))
    return "\n".join(lines)


@mcp.tool(annotations=EXEC)
async def tmux_reclaim(session: str | None = None,
                       session_tag: str | None = None,
                       close_session: bool = False) -> str:
    """Reclaim idle task panes now: kill panes idle longer than TERMIUS_TMUX_IDLE_TTL
    and surplus idle panes above 3 per window. Dashboard panes are never task panes
    and are never killed. A secondary work window whose task panes are all idle is
    closed as a whole; the first work window is never closed. A control window created
    by the degraded path is independent and is not touched here. Busy panes, panes in
    copy-mode and panes a human opened are never killed.
    `close_session=true` also kills the tmux session when nothing is running (and no
    foreign pane remains)."""
    tag = _require_tag(_sanitize_session_tag(session_tag), "tmux_reclaim")
    async with _tag_lock(tag):
        async with Page() as p:
            s = await _resolve(p, session, strict=True, tag=tag)
            tm = _read_tmux(s["id"], tag)
            if tm is None:
                return f"[{s['name']}] plain 模式：没有可回收的 tmux pane。"
            tm = await _tmux_ensure_attached(p, s, tm)
            rec = await _tmux_cleanup(p, s, tm, kill_session=close_session)
    if rec.get("error"):
        return f"[{s['name']}] tmux 回收失败：{rec['error']}"
    killed = ", ".join(rec["killed"]) or "none"
    busy = ", ".join(rec["busy"]) or "none"
    text = f"[{s['name']}] reclaimed {len(rec['killed'])} pane(s): {killed}; busy left: {busy}"
    if rec.get("closed"):
        text += "; closed work window(s): " + ", ".join(rec["closed"])
    if rec["foreign"]:
        text += "; foreign panes left: " + ", ".join(rec["foreign"])
    if close_session:
        text += "; session killed" if rec["session_killed"] else \
            "; session kept (busy or foreign panes remain)"
    return text


async def _tmux_dash_read(p: Page, s: dict, tm: dict, dash: dict,
                          owner: str,
                          window_name: str | None = None) -> str | None:
    """Read the panel currently in the dashboard's state file.

    Returns the text, "" when nothing was ever rendered there (or this tab can never
    own one), and None when the panel exists but cannot be read. A caller must not
    overwrite on None: that panel may show a task list it cannot see, and replacing it
    with a preliminary render is exactly the regression this read exists to stop."""
    expr = dash.get("dash") or _tmux_dash_expr(s, tm, owner, window_name)
    if _tmux_oob_kind(s) is None:
        return ""
    local = (s.get("protocol") or "").strip().lower() == "local" \
        and not tm.get("wsl")
    if local:
        try:
            return Path(expr).read_text(encoding="utf-8")
        except FileNotFoundError:
            return ""
        except OSError:
            return None
    script = f"{_tmux_dash_assign(expr)}; cat \"$kcdash\" 2>/dev/null"
    try:
        out = await _tmux_oob_run(p, s, tm, script, TMUX_SHELL_TIMEOUT)
    except (TmuxOobUnavailable, TmuxOobUnknown):
        return None
    if out.get("rc") not in (0, None):
        return ""                       # cat 失败：文件还不存在，从没渲染过
    body = out.get("body") or []
    return "\n".join(body) + "\n" if body else ""


async def _tmux_dash_write(p: Page, s: dict, tm: dict, dash: dict,
                           text: str, owner: str,
                           window_name: str | None = None) -> tuple[bool, str]:
    """Write the rendered panel to the dashboard's state file on the tmux host.

    A local tab (not WSL) shares this machine with the server, so the file is written
    directly and atomically. Everything else is written through the out-of-band
    channel, which executes on the same host the dashboard loop runs on. No pane is
    ever typed into here."""
    expr = dash.get("dash") or _tmux_dash_expr(s, tm, owner, window_name)
    local = (s.get("protocol") or "").strip().lower() == "local" \
        and not tm.get("wsl")
    if local:
        try:
            path = Path(expr)
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            tmp = path.with_name(path.name + f".{uuid.uuid4().hex[:8]}.tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(text)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
                raise
            os.replace(tmp, path)
            return True, ""
        except OSError as e:
            return False, f"无法写入本机状态文件：{e}"
    kind, why = await _tmux_oob_ready(p, s, tm)
    if not kind:
        return False, "带外通道不可用" + (f"（{why[:OOB_DIAG_LIMIT]}）" if why else "")
    script = (f"{_tmux_dash_assign(expr)}; umask 077; "
              "tmp=$(mktemp \"${kcdash}.XXXXXX\" 2>/dev/null) || tmp=\"$kcdash.$$\"; "
              f"printf '%s' {shlex.quote(text)} > \"$tmp\" "
              "&& mv -f \"$tmp\" \"$kcdash\" || rm -f \"$tmp\"")
    try:
        out = await _tmux_oob_run(p, s, tm, script, TMUX_SHELL_TIMEOUT)
    except (TmuxOobUnavailable, TmuxOobUnknown) as e:
        return False, str(e)
    if out.get("rc") not in (0, None):
        return False, "写入远程状态文件失败"
    return True, ""


async def _tmux_dash_resume(p: Page, s: dict, tm: dict, dash: dict,
                            now: int) -> tuple[bool, str]:
    """Re-take the dashboard pane after a finished loop handed it back to the shell.

    The render loop exits on purpose once every subtask is done, so the pane is the
    human's again. A later `progress` has to bring the loop back. Only a pane whose
    foreground is a shell is taken over — a program the human started there is never
    interrupted — and its pending input line is cleared with C-u rather than C-c, so a
    half-typed command is neither executed nor left glued to the loop.

    Only after the `Enter` send succeeds are the pane markers brought back in line with
    `_tmux_dash_start`: the loop version is refreshed, `@agent_dash_paused` is cleared,
    and `@agent_since` is reset to `now`. A failed send leaves them untouched so the
    next live snapshot still sees the old (or paused) state and retries. The state-file
    path and the task/owner markers are not rewritten: this is a resume, not a fresh
    takeover, so those values still hold.

    A loop that is already running needs no typing: when its version is current this
    returns "not resumed" with no detail, and when it is stale it returns
    TMUX_DASH_RESTART_NEEDED so the caller can hand the pane to the live repair path
    (which interrupts our own loop with C-c before starting the new one)."""
    cmd = dash.get("cmd") or ""
    if cmd in TMUX_LOOP_CMDS:
        if (dash.get("dash_ver") or "") == TMUX_DASH_VER:
            return False, ""                # 版本已最新，改文件下一帧就能看到
        # 循环活着但版本落后：不能往正在跑的循环里再键一整套循环，交给 live 修复
        # 路径先 C-c 再重发（_tmux_dash_repairs 的 restart=True 分支）。
        return False, TMUX_DASH_RESTART_NEEDED
    if cmd not in TMUX_SHELLS:
        return False, f"pane 前台在跑 {cmd or '别的程序'}，没有重启刷新循环"
    expr = dash.get("dash") or ""
    if not expr:
        return False, "pane 上没有记录状态文件路径"
    kind, why = await _tmux_oob_ready(p, s, tm)
    if not kind:
        return False, "带外通道不可用" + (f"（{why[:OOB_DIAG_LIMIT]}）" if why else "")
    qp = shlex.quote(dash["id"])
    loop = _tmux_dash_loop(expr)
    script = (f"tmux send-keys -t {qp} C-u; "
              f"tmux send-keys -t {qp} -l -- {shlex.quote(loop)}; "
              f"tmux send-keys -t {qp} Enter "
              f"&& tmux set-option -p -t {qp} @agent_dash_ver {TMUX_DASH_VER} "
              f"&& tmux set-option -p -t {qp} -u @agent_dash_paused "
              f"&& tmux set-option -p -t {qp} @agent_since {now}")
    try:
        out = await _tmux_oob_run(p, s, tm, script, TMUX_SHELL_TIMEOUT)
    except (TmuxOobUnavailable, TmuxOobUnknown) as e:
        return False, str(e)
    if out.get("rc") not in (0, None):
        return False, "重启刷新循环失败"
    return True, ""


async def _tmux_focus_dashboard(p: Page, s: dict, tm: dict, pane: str,
                                window: str, panes: list[dict]) -> tuple[bool, str]:
    """Move the client's focus to the dashboard when the safety rules allow it.

    One out-of-band round trip lists every client attached to this session together
    with its last-input timestamp and active pane. `_dashboard_focus_blocker` makes
    the decision; only when it returns None is select-window/select-pane sent."""
    kind, why = await _tmux_oob_ready(p, s, tm)
    if not kind:
        return False, "带外通道不可用" + (f"（{why[:OOB_DIAG_LIMIT]}）" if why else "")
    q = shlex.quote(tm["session"])
    script = ("now=$(date +%s 2>/dev/null); "
              "tmux list-clients -t " + q
              + " -F '#{client_name}|#{client_activity}' "
              "| while IFS='|' read -r n a; do "
              "p=$(tmux display-message -c \"$n\" -p '#{pane_id}' 2>/dev/null); "
              "printf 'KCCLIENT|%s|%s|%s|%s\\n' \"$n\" \"$a\" \"$now\" \"$p\"; done")
    try:
        out = await _tmux_oob_run(p, s, tm, script, TMUX_SHELL_TIMEOUT)
    except (TmuxOobUnavailable, TmuxOobUnknown) as e:
        return False, str(e)
    if out.get("rc") not in (0, None):
        return False, "tmux list-clients 失败"
    clients = []
    remote_now = None
    for line in out.get("body") or []:
        text = ANSI.sub("", line).strip()
        if not text.startswith("KCCLIENT|"):
            continue
        parts = text.split("|", 4)
        if len(parts) < 5:
            continue
        clients.append({"name": parts[1], "activity": parts[2], "pane": parts[4]})
        try:
            remote_now = float(parts[3])
        except (TypeError, ValueError):
            pass
    blocker = _dashboard_focus_blocker(clients, panes,
                                       remote_now if remote_now else time.time())
    if blocker:
        return False, blocker
    if all(c.get("pane") == pane for c in clients):
        return False, "焦点已在 dashboard"
    try:
        out = await _tmux_oob_run(
            p, s, tm,
            f"tmux select-window -t {shlex.quote(window)} && "
            f"tmux select-pane -t {shlex.quote(pane)}", TMUX_SHELL_TIMEOUT)
    except (TmuxOobUnavailable, TmuxOobUnknown) as e:
        return False, str(e)
    if out.get("rc") not in (0, None):
        return False, "tmux select-pane 失败"
    return True, ""


async def _tmux_work_window_ensure(p: Page, s: dict, tm: dict,
                                   owner: str) -> tuple[list[dict], list[dict]]:
    """Return the live snapshot, creating this identity's first work window (with its
    dashboard) when there is none yet. A shared-tab joiner has no work window until
    its first command; `progress` must still be able to install a panel before that."""
    windows, panes = await _tmux_live(p, s, tm)
    if _tmux_work_windows(windows, owner):
        return windows, panes
    q = shlex.quote(tm["session"])
    base = tm.get("work_base") or tm.get("work_name") \
        or _tmux_work_name(tm.get("tag"), bool(tm.get("temp")))
    name = _tmux_next_work_name(windows, base)
    dash_expr = _tmux_dash_expr(s, tm, owner, name)
    now = int(time.time())
    out = await _tmux_control(
        p, s, tm,
        f"wp=$(tmux new-window -d -t {q}: -n {shlex.quote(name)} "
        "-P -F '#{window_id}|#{pane_id}'); "
        "w=${wp%%|*}; d=${wp#*|}; "
        "if [ -n \"$w\" ] && [ -n \"$d\" ]; then "
        "tmux set-option -w -t \"$w\" automatic-rename off; "
        f"tmux set-option -w -t \"$w\" @agent_window {TMUX_WORK_KIND}; "
        f"tmux set-option -w -t \"$w\" @agent_owner {shlex.quote(owner)}; "
        + _tmux_dash_start('"$d"', dash_expr, owner, now)
        + "; printf 'KCWIN=%s KCPANE=%s\\n' \"$w\" \"$d\"; fi")
    if not any(ln.startswith("KCWIN=") for ln in out["body"]):
        return windows, panes
    tm["work_name"] = name
    _tmux_write_state(s, tm)
    return await _tmux_live(p, s, tm)


async def _dash_target(p: Page, session: str | None,
                       tag: str) -> tuple[dict | None, str]:
    """The tab a panel tool writes to, chosen without guessing from "active".

    A human's tab is never a dashboard target. With no `session`, this tag's own tabs
    are the only candidates: exactly one tab in tmux mode is used (the single-host case
    stays unchanged); with several, only a unique recorded dashboard is accepted, and
    anything else is an error that lists every candidate with its dashboard state."""
    sessions = await p.call("sessions")
    if session is not None:
        s = await _resolve(p, session, tag=tag)
        if _is_user_tab(s):
            return None, (f"[{s['name']}] 用户自己开的 tab 不能作为面板目标；"
                          "请用本 session_tag 打开的 tab，或先 connect_host/open_local_tab。")
        return s, ""
    own = [x for x in sessions
           if not _is_user_tab(x)
           and (_owns_tab(x, tag) or _read_tmux(x["id"], tag) is not None)]
    tmux = [x for x in own if _read_tmux(x["id"], tag) is not None]
    if not own:
        return None, (f"session_tag {tag!r} 下没有可用的 tab：没有 dashboard 可更新。")
    if len(own) == 1:
        # 单主机（含 plain tab）保持原语义：progress 自己报告 plain / off / 建面板。
        return own[0], ""
    if not tmux:
        lines = [f"session_tag {tag!r} 下有多个 tab，且都没有 tmux dashboard；"
                 "请用 session= 指定："]
        lines += [f"  - {x['name']} ({x['id'][:8]})：无 dashboard（plain 模式）"
                  for x in own]
        return None, "\n".join(lines)
    with_dash = [x for x in tmux
                 if (_read_tmux(x["id"], tag) or {}).get("dashboard_pane")]
    if len(with_dash) == 1:
        return with_dash[0], ""
    reason = ("有多个 tab 都有自己的 dashboard，无法确定要更新哪一个"
              if with_dash else
              "有多个 tmux tab，且都没有可用的 dashboard 记录，无法确定在哪台创建")
    lines = [f"session_tag {tag!r} {reason}；请用 session= 指定："]
    for x in own:
        tm = _read_tmux(x["id"], tag)
        if tm is None:
            mark = "无 dashboard（plain 模式）"
        elif tm.get("dashboard_pane"):
            mark = "有 dashboard"
        else:
            mark = "无 dashboard"
        lines.append(f"  - {x['name']} ({x['id'][:8]})：{mark}")
    return None, "\n".join(lines)


@mcp.tool(annotations=PANEL)
async def progress(title: str | None = None, steps: list[dict] | None = None,
                   note: str | None = None, tasks: list[dict] | None = None,
                   goal: str | None = None, session: str | None = None,
                   session_tag: str | None = None, focus: bool = True,
                   stage: str | None = None,
                   activity: list[str] | None = None) -> str:
    """Update the work window's dashboard panel: the subtask list of the whole job, the
    steps of whatever is running right now, and one recent note.

    Decompose the job into subtasks up front and pass them as `tasks`; do not batch the
    panel into one final update. The panel exists so the human watching the Termius tab
    can see which subtasks are pending, which are running (in parallel when they are),
    and what each finished one amounted to.

    `tasks` is a list of objects: `{"title": "...", "status": "todo|doing|done",
    "summary": "...", "steps": [...]}`.
      - a `done` subtask renders as one line: its `summary` is the takeaway, its steps
        are dropped, so finished work never crowds the panel;
      - a `doing` subtask renders its numbered `steps` (same shape as below) — several
        may be `doing` at once for parallel work;
      - a `todo` subtask renders its title only; its steps appear once it starts.
    `goal` is the one-line overall objective shown above the list.

    When `tasks` is omitted (and there is no `title`+`steps` short form), the panel
    reads the DSH todo file for this `session_tag` — the DeepSeek Harness plugin
    writes it from `todo_write` — and labels the section
    `子任务 (DSH todo · 3 分钟前)`. An explicit `tasks` argument always wins and is
    left unmarked. A missing, expired, unreadable or malformed DSH file never clears
    an existing panel; the task list already on screen stays as it was. Claude Code
    and bare MCP callers have no such file, so their behaviour is unchanged.

    Before the task list exists, use `stage` (one line: what the agent is investigating
    right now) and optionally `activity` (a short list of recent actions). With no
    `tasks` that renders a preliminary panel — goal, stage, action feed and a "task list
    not ready" footer, with no subtask section — so the dashboard is useful while the
    work is still being scoped. The preliminary content is dropped entirely as soon as
    a call carries a non-empty `tasks`; it is never folded into a task summary or left
    in the recent line. A preliminary panel never trips the all-done stop.

    `steps` is a list of objects: `{"text": "...", "status": "done|doing|todo",
    "note": "..."}` (a plain string is accepted as a todo step; `note` is optional).
    Passing `title` + `steps` without `tasks` is the short form: it adds a `正在做:`
    section under the existing goal and subtask list (replacing any previous section),
    and removes that section once every step is done. On the first call, when no panel
    exists, the historical single doing-subtask form is kept. It takes precedence over
    `stage`/`activity`.
    `note` is one short recent-information line, e.g. `699 passed / 7 failed`.

    When every subtask is `done` the render loop stops on purpose and the pane returns
    to a shell prompt: nothing keeps redrawing and the human can type in it. A later
    call resumes the loop automatically, as long as the pane is still at a prompt.

    `session_tag` is required and selects the tab/window. The panel is rendered
    server-side with East-Asian display widths and wrapped to the dashboard pane, so
    Chinese text and narrow terminals stay aligned.

    The state file is rewritten in place; nothing is typed into any pane, so running
    tasks are never disturbed. After the update the server tries to move the client's
    focus to the dashboard, but only while every attached client is on an agent-owned
    pane (not the user's own pane) and none of them typed in the last ~3 seconds;
    otherwise the file is refreshed and the focus is left alone. The result says
    which pane was updated and whether the focus moved, with the reason when it did
    not. `focus=false` skips the focus attempt entirely.

    In a tab without tmux (plain mode, or TERMIUS_TMUX=off) there is no dashboard and
    the call reports that; it is a no-op, never an error.

    Target selection: `session=` names the tab explicitly. Without it only this
    identity's tabs are candidates (a tab a human opened is never used, even when it is
    the active one): a single tab is used directly; with several, the one tab whose
    dashboard is recorded is used, and any other combination is refused with a list of
    every candidate — `name (id prefix)：有/无 dashboard` — so the caller can pass
    `session=`. This deliberately does not follow the "active tab" fallback that the
    input tools use."""
    tag = _require_tag(_sanitize_session_tag(session_tag), "progress")
    goal_text = _progress_text(goal, 300)
    stage_text = _progress_text(stage, 300)
    activity_lines = _progress_activity(activity)
    # §3.5 的优先级：显式 tasks（包括显式空数组）与 title+steps 都不读 DSH，
    # 只有「什么都没显式给」时才回落到 dsh-todo-<tag>.json。manual 不标来源，
    # 以保持既有 `子任务:` 标题和测试断言不变。
    parsed = _progress_tasks(tasks) if tasks is not None else []
    source = ""
    dsh_note = ""
    clean_title = _progress_text(title, 300)
    short_form = tasks is None and bool(clean_title)
    short_steps = _progress_steps(steps) if short_form else []
    if tasks is None and not clean_title:
        dsh_tasks, dsh_label = _read_dsh_todos(tag)
        if dsh_tasks:
            parsed = dsh_tasks
            source = dsh_label
        else:
            dsh_note = dsh_label
    if parsed:
        # A task list ends the preliminary phase: never carry stage/activity into it.
        stage_text, activity_lines = "", []
    else:
        if short_form:
            # 短格式优先于预备期；如果面板上已有总目标/清单，保留它们，只加段落。
            stage_text, activity_lines = "", []
        elif not (stage_text or activity_lines):
            raise ValueError("progress 需要 tasks 数组（子任务列表），或 title+steps，"
                             "或 stage/activity（预备期）"
                             + (f"（{dsh_note}）" if dsh_note else ""))
    prep_mode = not parsed and not short_form and bool(stage_text or activity_lines)
    async with _tag_lock(tag):
        async with Page() as p:
            s, target_err = await _dash_target(p, session, tag)
            if s is None:
                return target_err
            tm = _read_tmux(s["id"], tag)
            if tm is None:
                return f"[{s['name']}] plain 模式：没有 tmux dashboard 可更新。"
            if not _tmux_enabled():
                return f"[{s['name']}] TERMIUS_TMUX=off：没有 tmux dashboard 可更新。"
            owner = tm.get("owner") or _tmux_owner(tm.get("tag"),
                                                   bool(tm.get("temp")))
            try:
                tm = await _tmux_ensure_attached(p, s, tm)
                windows, panes = await _tmux_work_window_ensure(p, s, tm, owner)
            except Exception as e:
                return (f"[{s['name']}] 面板失效：{e}。任务不受影响，但这块 dashboard "
                        "本次没有更新；请把这一行报告给用户。")
            found = _tmux_find_dashboard(windows, panes, owner,
                                         tm.get("work_base") or tm.get("work_name"))
            dash = found[1] if found else None
            if dash is None:
                return (f"[{s['name']}] 面板失效：工作窗口里没有可用的 dashboard"
                        "（创建可能失败）。任务不受影响；请把这一行报告给用户。")
            borrowed = dash["state"] == TMUX_CONTROL_STATE
            width = max(1, int(dash.get("width") or 80) - 1)
            height = int(dash.get("height") or 24)
            dash_window = next((w for w in windows if w["id"] == dash["window"]), None)
            window_name = dash_window["name"] if dash_window else None
            if short_form:
                existing = await _tmux_dash_read(
                    p, s, tm, dash, owner, window_name)
                text = _short_form_panel(existing, clean_title, short_steps,
                                         goal_text, note, width=width,
                                         height=height, who=owner)
            else:
                text = _dashboard_render(goal_text, parsed, note, width=width,
                                         height=height, who=owner,
                                         stage=stage_text,
                                         activity=activity_lines, source=source)
            wrote, why = await _tmux_dash_write(
                p, s, tm, dash, text, owner, window_name)
            if not wrote:
                return (f"[{s['name']}] 面板失效：{why}。任务不受影响，但这块 dashboard "
                        "已经不会再更新了；请把这一行报告给用户。最可能的原因是带外通道"
                        "不可用，或 dashboard 状态文件所在目录不可写。")
            resume_note = ""
            cmd = dash.get("cmd") or ""
            # 交还态 → 复活；paused 标记还在但前台是用户自己的程序 → 让 resume
            # 报「被占用」（它不会键入）。活循环不进来：版本问题由 live 修复路径
            # 处理，避免误报「无需重启」。
            if (_tmux_dash_handed_back(dash)
                    or (_tmux_dash_paused_marker(dash)
                        and cmd not in TMUX_SHELLS
                        and cmd not in TMUX_LOOP_CMDS)):
                resumed, why_resume = await _tmux_dash_resume(
                    p, s, tm, dash, int(time.time()))
                if resumed:
                    resume_note = "刷新循环已重启"
                elif why_resume == TMUX_DASH_RESTART_NEEDED:
                    # 快照时还是 shell，调用时旧循环已经活了：交给 live 修复路径
                    # 统一重启（先 C-c 再重发），这里不复制 send-keys。
                    windows, panes = await _tmux_live(p, s, tm)
                    fresh = next((x for x in panes
                                  if x["window"] == dash["window"]
                                  and x["id"] == dash["id"]), None)
                    if fresh is not None and \
                            fresh.get("dash_ver") == TMUX_DASH_VER:
                        resume_note = "刷新循环无需重启"
                    elif fresh is not None and \
                            fresh.get("cmd") in TMUX_LOOP_CMDS and \
                            fresh.get("mode") == "0":
                        resume_note = "旧刷新循环已重启"
                    else:
                        resume_note = "旧刷新循环未能重启"
                elif why_resume:
                    resume_note = f"刷新循环未重启：{why_resume}"
                else:
                    resume_note = "刷新循环无需重启"
            focus_note = "焦点未切换（未请求）"
            # 焦点只由这里移动：一次 progress 写文件，紧接着做一次焦点判断。循环
            # 检测到文件变化重绘时绝不自己 select-pane —— 否则同一次更新会有两次
            # 抢焦点，第二次还可能把刚移开的人拽回来。
            if focus:
                switched, reason = await _tmux_focus_dashboard(
                    p, s, tm, dash["id"], dash["window"], panes)
                focus_note = ("焦点已切到 dashboard" if switched else
                              "焦点未切换（" + (reason or "条件不满足") + "）")
    window = next((w for w in windows if w["id"] == dash["window"]), None)
    where = f"{dash['window']} {window['name']}" if window else dash["window"]
    lent = "（该 pane 正借作控制 pane，恢复 dashboard 后立即显示）" if borrowed else ""
    extra = f"；{resume_note}" if resume_note else ""
    mode_tag = "（预备期）" if prep_mode else ""
    dsh_suffix = f" {dsh_note}。" if dsh_note else ""
    return (f"[{s['name']}] 面板已更新{mode_tag}：pane {dash['id']}（窗口 {where}）；"
            f"{focus_note}{extra}{lent}。{dsh_suffix}")


# ---------- stopping every dashboard -----------------------------------------
# The render loop stops itself when the job is done or when it has been idle for
# TERMIUS_TMUX_DASH_IDLE, but a human or an agent may want every panel stopped *now*,
# on every host, without visiting each tab. The stop marker reuses the loop's own
# finish sequence: a v10 loop prints the panel once without the marker, sets
# @agent_dash_paused and exits; the next `progress` overwrites the file and resumes it.
# A live snapshot restarts any pre-v10 loop to the current version before the marker is
# written; a targeted C-c is the fallback when the state file cannot be written (no
# out-of-band channel). No pane is ever interrupted while a user program owns it.

def _dash_tab_ids_for_tag(tag: str) -> list[str]:
    """Tab ids whose persisted tmux state carries this identity's work section.

    The state file name is the sanitized tab id; Termius tab ids are UUIDs, which the
    sanitizer leaves untouched. Legacy flat records are accepted when they name this
    exact owner/tag."""
    owner = _tmux_owner(tag, False)
    ids: list[str] = []
    try:
        files = list(LOCK_DIR.glob("*.tmux"))
    except OSError:
        return ids
    for path in files:
        try:
            info = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(info, dict):
            continue
        work = info.get("work")
        if isinstance(work, dict):
            if owner in work:
                ids.append(path.stem)
        elif info.get("owner") == owner and info.get("tag") == tag:
            ids.append(path.stem)
    return ids


async def _tmux_dash_pause(p: Page, s: dict, tm: dict, pane: str) -> None:
    """Make `_tmux_dash_handed_back` recognise the pane as stopped. Best effort: the
    pane's foreground command is the fact, this marker only backs it up."""
    qp = shlex.quote(pane)
    with contextlib.suppress(Exception):
        await _tmux_control(p, s, tm,
                            f"tmux set-option -p -t {qp} @agent_dash_paused 1")


async def _tmux_dash_wait_shell(p: Page, s: dict, tm: dict, pane: str,
                                timeout: float) -> bool:
    """Wait until the pane's foreground is a shell again (the loop really exited)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    qp = shlex.quote(pane)
    while loop.time() < deadline:
        try:
            out = await _tmux_control(
                p, s, tm,
                f"tmux display-message -p -t {qp} '#{{pane_current_command}}'",
                readonly=True)
        except Exception:
            return False
        cmd = (out["body"][-1] if out["body"] else "").strip()
        if cmd in TMUX_SHELLS:
            return True
        await asyncio.sleep(0.2)
    return False


async def _stop_one_dashboard(p: Page, s: dict, tag: str) -> str:
    """Stop this tab's dashboard loop. Returns one result line; never raises."""
    name = s.get("name") or s["id"][:8]
    tm = _read_tmux(s["id"], tag)
    if tm is None:
        return f"[{name}] plain 模式无 dashboard"
    if not s.get("connected"):
        return f"[{name}] tab 未连接，无法停止"
    try:
        tm = await _tmux_ensure_attached(p, s, tm)
        owner = tm.get("owner") or _tmux_owner(tm.get("tag"),
                                                bool(tm.get("temp")))
        windows, panes = await _tmux_live(p, s, tm)
    except Exception as e:
        return f"[{name}] 停止失败：{e}"
    found = _tmux_find_dashboard(windows, panes, owner,
                                 tm.get("work_base") or tm.get("work_name"))
    dash = found[1] if found else None
    if dash is None:
        return f"[{name}] 没有 dashboard（无需停止）"
    dash_window = next((w for w in windows if w["id"] == dash["window"]), None)
    window_name = dash_window["name"] if dash_window else None
    width = max(1, int(dash.get("width") or 80) - 1)
    height = int(dash.get("height") or 24)
    text = (_dashboard_render(
        None, [], "stop_dashboards：刷新循环已停止", width=width, height=height,
        who=owner, stage="面板已交还给 shell；再次调用 progress 会重新接管")
        + DASH_STOP_MARK + "\n")
    if dash["state"] == TMUX_CONTROL_STATE:
        # Lent out as the degraded control pane: the loop is already stopped, so a
        # stop marker is all that is needed to keep the restore path from restarting
        # it. Do not send C-c here: the pane may be executing a control command.
        wrote, why = await _tmux_dash_write(p, s, tm, dash, text, owner,
                                            window_name)
        if not wrote:
            return (f"[{name}] dashboard 正借作控制 pane，刷新循环已停；"
                    f"停止标记未写入：{why}，控制窗回收后循环会重新接管")
        return (f"[{name}] dashboard 正借作控制 pane，刷新循环已停；已写入停止标记，"
                "恢复后不会自动重启")
    cmd = dash.get("cmd") or ""
    if cmd in TMUX_SHELLS:
        await _tmux_dash_pause(p, s, tm, dash["id"])
        return f"[{name}] 刷新循环已停止（pane 是 shell），已确保 paused 标记"
    if cmd not in TMUX_LOOP_CMDS:
        return f"[{name}] dashboard pane 正被 {cmd or '用户程序'} 占用，未停止"
    qp = shlex.quote(dash["id"])
    wrote, why = await _tmux_dash_write(p, s, tm, dash, text, owner, window_name)
    if wrote and await _tmux_dash_wait_shell(p, s, tm, dash["id"], 5.0):
        await _tmux_dash_pause(p, s, tm, dash["id"])
        return f"[{name}] dashboard 已停止，pane 已交还 shell"
    # Old loop (ignores @@STOP@@) or no out-of-band channel: interrupt our own loop.
    try:
        await _tmux_control(p, s, tm, f"tmux send-keys -t {qp} C-c")
    except Exception as e:
        return f"[{name}] 停止失败：{e if wrote else (why or e)}"
    if await _tmux_dash_wait_shell(p, s, tm, dash["id"], 5.0):
        await _tmux_dash_pause(p, s, tm, dash["id"])
        return f"[{name}] dashboard 已停止，pane 已交还 shell"
    return f"[{name}] 停止失败：刷新循环仍在运行"


@mcp.tool(annotations=EXEC)
async def stop_dashboards(session_tag: str | None = None) -> str:
    """Stop every dashboard render loop this session_tag has, on every host it has a
    tab on, and hand each dashboard pane back to its shell.

    This is the explicit "stop them all now" switch. It looks at every tab whose tmux
    state carries this identity's work section, plus plain tabs this identity still
    owns, and stops the dashboard in each: a running loop gets a stop marker in its
    state file, prints one final "stopped" panel, sets `@agent_dash_paused=1` and
    exits, so the pane is an ordinary shell again. A pane whose foreground is a user's
    program is never interrupted. When the state file cannot be written (no
    out-of-band channel) the loop is interrupted with a targeted C-c instead and the
    result says so.

    It does NOT change what `progress` means: an ordinary update still only refreshes
    the panel. A later `progress` writes the file without the marker and resumes a
    stopped loop.

    Failed hosts do not abort the sweep: every tab gets its own line -- stopped,
    already stopped, nothing to stop, plain mode, tab closed, or the reason it failed.
    `session_tag` is required so one identity cannot stop another's panels."""
    tag = _require_tag(_sanitize_session_tag(session_tag), "stop_dashboards")
    async with _tag_lock(tag):
        async with Page() as p:
            sessions = await p.call("sessions")
            by_id = {x["id"]: x for x in sessions}
            ids = set(_dash_tab_ids_for_tag(tag))
            for x in sessions:
                if _owns_tab(x, tag):
                    ids.add(x["id"])
            if not ids:
                return "没有找到该 session_tag 涉及的主机或面板。"
            lines: list[str] = []
            for tab_id in sorted(ids):
                s = by_id.get(tab_id)
                if s is None:
                    lines.append(f"[{tab_id[:8]}] tab 已关闭，无法停止（状态文件保留）")
                    continue
                if _is_user_tab(s) and _read_tmux(s["id"], tag) is None:
                    lines.append(f"[{s.get('name') or tab_id[:8]}] 用户自己开的 tab，跳过")
                    continue
                try:
                    lines.append(await _stop_one_dashboard(p, s, tag))
                except Exception as e:
                    lines.append(f"[{s.get('name') or tab_id[:8]}] 停止失败：{e}")
    return "dashboard 全停：\n" + "\n".join(lines)


@mcp.tool(annotations=EXEC)
async def install_tmux(host: str | None = None, session: str | None = None,
                       package_path: str | None = None,
                       package_url: str | None = None,
                       session_tag: str | None = None,
                       timeout: int = 300) -> str:
    """Install tmux on a host or a local tab -- ONLY when the human has agreed first.
    This tool never installs by itself without being called.

    Default is a layered installer run as root: the distro package manager first; if it
    cannot provide tmux >= 3.0, the build dependencies are installed and tmux is built
    from source (tmux 3.8a), compiling libevent 2.1.13-stable and/or ncurses 6.5 as well
    when the distro has no development headers for them. Every layer re-probes the real
    `tmux -V`, and the install only counts as successful when the probed version is
    >= 3.0 -- an installer that exits 0 while tmux is still 2.9 is reported as a failure
    with the stage it got stuck at and what to do next. The saved Termius password is
    used for `sudo`; without a saved password or with passwordless sudo unavailable the
    failure is reported, not hidden. On Windows the install runs inside WSL, never
    natively.
    The source tarballs are downloaded and cached on THIS machine first (see
    KC_TMUX_CACHE_DIR; delete that directory to clear it), then delivered over Termius'
    SFTP channel -- so a target with no outside network still installs. Only when this
    machine cannot fetch them either does the target download for itself.
    Environment overrides are read on this machine and forwarded to the installer:
    KC_TMUX_SRC_VERSION / KC_TMUX_LIBEVENT_VERSION / KC_TMUX_NCURSES_VERSION (and the
    matching _URL / _SHA256), KC_TMUX_MIRROR, KC_TMUX_HEARTBEAT and KC_TMUX_VERBOSE=1
    (full raw build log).
    Offline: pass `package_path` (a local .deb/.rpm/.tar.gz) or `package_url` (fetched on
    the host), and it is uploaded/installed instead of the layered installer; it is held
    to the same >= 3.0 check afterwards.
    Every path first cleans up the old tmux processes: on upgrade the tmux server started
    from the previous binary keeps running the replaced (often deleted) executable, and a
    new client attaching to it fails with a misleading "open terminal failed: not a
    terminal". Before the binary is replaced, servers and clients of the installing
    identity and of the pre-sudo user are terminated and their leftover sockets removed;
    other users' sessions are never touched by name. If the installer itself runs inside
    tmux, that one server (and its clients/sockets) is skipped and reported, so the
    cleanup can never kill the installation mid-way. A cleanup failure is a warning in
    the summary, never a failed install.
    Target: `host=` a saved host, or `session=` a claimed tab; with a tag and neither,
    this tag's idle tab is used. After a successful install tmux is probed again, the
    session is created/attached, and the tab continues in tmux mode without a reconnect.

    Long install: the foreground block lasts TERMIUS_TOOL_WAIT_SECONDS (default 45 s,
    capped at 100 s). A build still running then returns `status=running job=<id>`;
    poll `job_output(job=<id>)` for new output and the final install summary.
    `timeout` still bounds the installer itself."""
    if _JOB_CURRENT.get() is None:
        return await _dispatch_job(
            "install_tmux", _sanitize_session_tag(session_tag),
            install_tmux(host=host, session=session, package_path=package_path,
                         package_url=package_url, session_tag=session_tag,
                         timeout=timeout),
            None)
    _one_line(package_path, "package_path")
    _one_line(package_url, "package_url")
    if package_path and package_url:
        raise ValueError("pass at most one of package_path= / package_url=")
    tag = _sanitize_session_tag(session_tag)
    if session is not None and not tag:
        raise RuntimeError("install_tmux 的 session= 需要 session_tag。")
    if host is None and session is None and not tag:
        raise ValueError("pass host=, session=, or session_tag=")
    timeout = max(60, min(int(timeout), JOB_TIMEOUT_MAX_SECONDS))
    temp = host is not None and not tag
    created_claim: str | None = None
    temp_tab: dict | None = None
    result = ""
    try:
        async with Page() as p:
            # 解析 / 创建 / 认领 tab 是 tag 锁的职责。`_connect_tab` 自己按主机串行
            # 化 tab 创建，等待提示符 / probe / tmux attach 可能持续 CONNECT_WAIT_MAX
            # 秒，所以它不放在 tag 锁里；源码编译安装本身同样不能持 tag 锁，否则同 tag
            # 在别的 tab 上的任何调用（包括只读工具）都会报 busy。
            r = None
            if host is not None:
                r = await _connect_tab(host, probe=False, tag=tag, temp=temp,
                                       ready=True)
                s = r["s"]
                if not s["connected"]:
                    raise RuntimeError(
                        f"tab {s['id'][:8]} opened but never connected: "
                        + (r.get("trouble") or "read_terminal to see why"))
                if temp:
                    temp_tab = s
                elif r.get("new_claim"):
                    created_claim = s["id"]
            else:
                async with _tag_lock(tag):
                    if session is not None:
                        s = await _resolve(p, session, strict=True, tag=tag)
                    else:
                        sessions = await p.call("sessions")
                        s, _opened = await _tab_for_run(p, sessions, tag)
                    _require_claim(s, tag)
            # 执行段出 tag 锁，但仍持有这个 tab 自己的锁：一块屏不能接受两路输入，
            # 而别的 tab 上的调用不必等安装结束。`_tab_lock` 对同一任务可重入，
            # _install_tmux_apply / _tmux_after_connect 内部的加锁不会自锁。
            async with _tab_lock(s):
                tm = _read_tmux(s["id"], tag)
                if tm:
                    gate = _tmux_host_gate(tm.get("version"))
                    if gate["ok"]:
                        result = (f"[{s['name']}] 已经是 tmux 模式（"
                                  f"{tm.get('version') or '?'}），没有重复安装。")
                    else:
                        why = (gate["note"] if gate["kind"] != "missing"
                               else "该 tab 的 tmux 状态没有记录版本")
                        result = (
                            f"[{s['name']}] {why}\n"
                            "该 tab 仍记录为旧版 tmux 承载；为避免把安装命令键入一个"
                            "可能仍 attach 的旧会话，没有在这里升级。请先 detach/关闭"
                            "该 tab，再对未承载的 tab 调用 install_tmux 完成升级。")
                else:
                    data = await p.call("read", s["id"])
                    if _tmux_status_line(data):
                        result = (f"[{s['name']}] tab 已在一个不由本服务器管理的 tmux "
                                  "client 里；没有安装，也没有接管。")
                    else:
                        shell = await _ensure_shell(p, s)
                        probe = await _tmux_plain_run(p, s, shell, _tmux_probe_script(),
                                                      TMUX_PROBE_TIMEOUT)
                        info = _tmux_parse_probe(probe["body"])
                        gate = _tmux_host_gate(info.get("version") if info else None)
                        if gate["ok"]:
                            attach = await _tmux_after_connect(p, s, tag, temp=temp)
                            result = (f"[{s['name']}] tmux {info['version']} 已经存在，"
                                      "没有重复安装。" + _tmux_note(attach))
                        else:
                            # 旧版本不能当「已经存在」跳过：走既有安装/升级流程，
                            # 并把版本门控的升级指引放在结果最前面。
                            prefix = ""
                            if gate["kind"] in ("old", "unknown"):
                                prefix = (f"[{s['name']}] {gate['note']}\n"
                                          "不复用旧版，进入安装/升级流程。\n")
                            result = prefix + await _install_tmux_now(
                                p, s, shell, tag, temp, package_path, package_url,
                                timeout)
    finally:
        if temp_tab is not None:
            async with Page() as p:
                note = await _close_temp(p, temp_tab)
            if note:
                result += "\n" + note
        if created_claim:
            with _claims_mutex():
                if _mine(_read_claim(created_claim), tag):
                    _claim_path(created_claim).unlink(missing_ok=True)
    _job_record_rc(0)
    return result


async def _tmux_needs_wsl(p: Page, s: dict, skind: str) -> bool:
    """这个 tab 的 tmux 是不是只可能在 WSL 里。

    PowerShell / cmd 显然只有 WSL 可走。麻烦的是 POSIX：SSH 连 Windows 时 Termius 给
    的是 Git Bash，`kind` 就报 posix，可 tmux 并不在 Git Bash 里。所以对 posix 再问一次
    `uname -s`，只有它说自己在 MINGW/MSYS/CYGWIN 才算 Windows。"""
    if skind in ("powershell", "cmd"):
        return True
    if skind != "posix":
        return False
    out = await _tmux_plain_run(p, s, {"kind": "posix"},
                                "uname -s 2>/dev/null || echo none",
                                TMUX_PROBE_TIMEOUT)
    first = (out["body"][0] if out["body"] else "").strip().upper()
    return first.startswith(("MINGW", "MSYS", "CYGWIN"))


# 安装器脚本模板：Python 只负责投递和最终判定，分层决策全部在目标机上完成，
# 每一层之后都重新探测真实版本。用 @NAME@ 占位而不是 str.format / f-string：
# 脚本里全是 ${VAR}，format 会把花括号吃掉。
_TMUX_INSTALLER_TEMPLATE = r'''#!/bin/sh
# termius-mcp tmux 分层安装器（由 server.py 生成，勿手改）。
# 目标：tmux >= @MIN_MAJOR@.@MIN_MINOR@。
# 分层：包管理器 -> 构建依赖 -> libevent -> ncurses -> 源码编译 tmux；每层后重探版本。
set -u
MIN_MAJOR=@MIN_MAJOR@
MIN_MINOR=@MIN_MINOR@
# 版本 / URL / 校验和都可以用环境变量覆盖；只覆盖版本时按上游命名规则推导 URL，
# 并且因为内置 SHA256 不再适用而默认跳过校验（显式传 _SHA256 才校验）。
TMUX_SRC_VER="${KC_TMUX_SRC_VERSION:-@TMUX_SRC_VER@}"
if [ -n "${KC_TMUX_SRC_URL:-}" ]; then
  TMUX_SRC_URL=$KC_TMUX_SRC_URL
elif [ "$TMUX_SRC_VER" = '@TMUX_SRC_VER@' ]; then
  TMUX_SRC_URL='@TMUX_SRC_URL@'
else
  TMUX_SRC_URL="https://github.com/tmux/tmux/releases/download/$TMUX_SRC_VER/tmux-$TMUX_SRC_VER.tar.gz"
fi
LIBEVENT_VER="${KC_TMUX_LIBEVENT_VERSION:-@LIBEVENT_VER@}"
if [ -n "${KC_TMUX_LIBEVENT_URL:-}" ]; then
  LIBEVENT_URL=$KC_TMUX_LIBEVENT_URL
elif [ "$LIBEVENT_VER" = '@LIBEVENT_VER@' ]; then
  LIBEVENT_URL='@LIBEVENT_URL@'
else
  LIBEVENT_URL="https://github.com/libevent/libevent/releases/download/release-$LIBEVENT_VER/libevent-$LIBEVENT_VER.tar.gz"
fi
LIBEVENT_MIN='@LIBEVENT_MIN@'
NCURSES_VER="${KC_TMUX_NCURSES_VERSION:-@NCURSES_VER@}"
if [ -n "${KC_TMUX_NCURSES_URL:-}" ]; then
  NCURSES_URL=$KC_TMUX_NCURSES_URL
elif [ "$NCURSES_VER" = '@NCURSES_VER@' ]; then
  NCURSES_URL='@NCURSES_URL@'
else
  NCURSES_URL="https://ftp.gnu.org/gnu/ncurses/ncurses-$NCURSES_VER.tar.gz"
fi
MIRROR='@MIRROR@'
LIBEVENT_SHA="${KC_TMUX_LIBEVENT_SHA256-@LIBEVENT_SHA@}"
TMUX_SHA="${KC_TMUX_SRC_SHA256-@TMUX_SHA@}"
NCURSES_SHA="${KC_TMUX_NCURSES_SHA256-@NCURSES_SHA@}"
[ "$TMUX_SRC_VER" != '@TMUX_SRC_VER@' ] && [ -z "${KC_TMUX_SRC_SHA256+x}" ] && TMUX_SHA=''
[ "$LIBEVENT_VER" != '@LIBEVENT_VER@' ] && [ -z "${KC_TMUX_LIBEVENT_SHA256+x}" ] && LIBEVENT_SHA=''
[ "$NCURSES_VER" != '@NCURSES_VER@' ] && [ -z "${KC_TMUX_NCURSES_SHA256+x}" ] && NCURSES_SHA=''
PREFIX="${KC_TMUX_PREFIX:-@PREFIX@}"
BD="${KC_TMUX_BUILD_DIR:-@BUILD_DIR@}"
SRC_DIR="${KC_TMUX_SRC_DIR:-}"
MIRROR="${KC_TMUX_MIRROR-$MIRROR}"
# KC_TMUX_VERBOSE=1 输出全量原始构建日志（默认只显示编译单元摘要 + 心跳）。
VERBOSE="${KC_TMUX_VERBOSE:-0}"
# 源码包已由 MCP server 投递时置 1：目标机不允许再联网下载，离线安装因此可验证。
FORCE_OFFLINE="${KC_TMUX_FORCE_OFFLINE:-0}"
# 只跑下面的旧 tmux 清理就退出；离线包等安装路径先单独跑一遍它，再执行真正的安装。
REAP_ONLY="${KC_TMUX_REAP_ONLY:-0}"
# 连续无输出超过这么多秒就打印一行心跳（验收要求 <= 20 秒，默认 10）。
HEARTBEAT="${KC_TMUX_HEARTBEAT:-10}"
case $HEARTBEAT in ''|*[!0-9]*) HEARTBEAT=10 ;; esac
[ "$HEARTBEAT" -lt 1 ] && HEARTBEAT=1
say() { printf '[termius-mcp] %s\n' "$*"; }
mark() { printf 'KCSTAGE|%s\n' "$*"; }
have() { command -v "$1" >/dev/null 2>&1; }
now() { date +%s 2>/dev/null || echo 0; }
fmt_dur() {
  _s=${1:-0}
  case $_s in ''|*[!0-9]*) _s=0 ;; esac
  if [ "$_s" -ge 60 ]; then printf '%dm%02ds' $((_s / 60)) $((_s % 60))
  else printf '%ds' "$_s"; fi
}
human_size() {
  _b=${1:-0}
  case $_b in ''|*[!0-9]*) _b=0 ;; esac
  if have awk; then
    awk -v b="$_b" 'BEGIN { if (b >= 1048576) printf "%.1f MB", b / 1048576;
      else if (b >= 1024) printf "%.1f KB", b / 1024; else printf "%d B", b }'
  else printf '%s B' "$_b"; fi
}
pct() {
  _g=${1:-0}; _t=${2:-0}
  case $_g in ''|*[!0-9]*) _g=0 ;; esac
  case $_t in ''|*[!0-9]*) _t=0 ;; esac
  if [ "$_t" -gt 0 ]; then printf '%s' $((_g * 100 / _t)); else printf '?'; fi
}
JOBS=$(getconf _NPROCESSORS_ONLN 2>/dev/null || echo 2)
case $JOBS in ''|*[!0-9]*) JOBS=2 ;; esac
[ "$JOBS" -gt 8 ] && JOBS=8
TO=''
have timeout && TO='timeout 300'
BUILD_PID=''
cleanup() {
  [ -n "$BUILD_PID" ] && kill "$BUILD_PID" 2>/dev/null
  rm -rf "$BD"
}
# ---- 升级前清理旧 tmux -------------------------------------------------------
# 事故：安装器把 tmux 二进制换掉之后，升级前启动的 server 仍在内存里运行已被删除
# 的旧二进制；此后所有新 client 连上它都报 "open terminal failed: not a terminal"。
# 那个报错与 tty / TERM / ncurses 毫无关系。所以清理必须在替换二进制之前做，不能
# 改成每次启动时再去探测。
#
# 只清理两个身份：当前执行身份（经 sudo 时是 root）和 sudo 提权前的原始用户
# （SUDO_USER）。按 uid 过滤，不按进程名全局匹配，别人的会话不会被误杀。
#
# 安装器自己可能就跑在 tmux 里：祖先链上的 server 不能杀（杀了会把安装本身一起
# 带走），它连同该 uid 的 client / socket 一并跳过，并在摘要里说明。
reap_tmux_uids() {
  _rp_u=$(id -u 2>/dev/null) || return 1
  printf '%s' "$_rp_u"
  if [ -n "${SUDO_USER:-}" ]; then
    _rp_u2=$(id -u "$SUDO_USER" 2>/dev/null) || _rp_u2=''
    [ -n "$_rp_u2" ] && [ "$_rp_u2" != "$_rp_u" ] && printf ' %s' "$_rp_u2"
  fi
  return 0
}
reap_tmux_list() {
  # 每行 pid:uid:server|client。优先读 /proc；没有 /proc 的系统（macOS）退回 ps，
  # tmux 会把进程标题改成 tmux: server / tmux: client。
  if [ -d /proc ] && [ -r /proc/1/comm ]; then
    for _rp_d in /proc/[0-9]*; do
      _rp_pid=${_rp_d#/proc/}
      [ -r "$_rp_d/comm" ] || continue
      _rp_comm=$(cat "$_rp_d/comm" 2>/dev/null) || continue
      case $_rp_comm in
        'tmux: server') _rp_kind=server ;;
        'tmux: client') _rp_kind=client ;;
        *) continue ;;
      esac
      _rp_ou=$(awk '/^Uid:/ {print $2; exit}' "$_rp_d/status" 2>/dev/null)
      [ -n "$_rp_ou" ] || continue
      printf '%s:%s:%s\n' "$_rp_pid" "$_rp_ou" "$_rp_kind"
    done
    return 0
  fi
  command -v ps >/dev/null 2>&1 || return 1
  ps -axo pid=,uid=,command= 2>/dev/null | awk '
    $3 == "tmux:" && $4 == "server" { print $1 ":" $2 ":server"; next }
    $3 == "tmux:" && $4 == "client" { print $1 ":" $2 ":client" }'
  return 0
}
reap_tmux_ancestors() {
  # 本进程的祖先 pid 链。sudo 只是父子关系中的一环，所以提权前就在 tmux 里也认得出。
  _rp_a=' '
  _rp_p=$$
  _rp_n=0
  while [ -n "$_rp_p" ] && [ "$_rp_n" -lt 64 ]; do
    _rp_a="$_rp_a$_rp_p "
    [ "$_rp_p" = 1 ] && break
    if [ -r "/proc/$_rp_p/stat" ]; then
      # stat 的第二字段是 (comm)，tmux 的 comm 里带空格（"(tmux: server)"），
      # 直接 awk 取第 4 段会取到状态字符；先剥掉最后一个 ") " 再取 ppid。
      _rp_rest=$(sed 's/^.*) //' "/proc/$_rp_p/stat" 2>/dev/null)
      _rp_p=$(printf '%s' "$_rp_rest" | awk '{print $2}')
    else
      _rp_p=$(ps -o ppid= -p "$_rp_p" 2>/dev/null | tr -d ' ')
    fi
    _rp_n=$((_rp_n + 1))
  done
  printf '%s' "$_rp_a"
}
reap_tmux_kill() {
  # $1：pid 列表；$2：TERM 之后等几秒再补 KILL。被 KILL 的 server 不会自己删 socket，
  # 残留 socket 由调用方随后清掉。
  [ -n "$1" ] || return 0
  for _rp_p in $1; do
    kill -TERM "$_rp_p" 2>/dev/null || true
  done
  sleep "$2"
  for _rp_p in $1; do
    kill -0 "$_rp_p" 2>/dev/null && kill -KILL "$_rp_p" 2>/dev/null
    true
  done
  return 0
}
reap_old_tmux() {
  _rp_uids=$(reap_tmux_uids 2>/dev/null) || _rp_uids=''
  if [ -z "$_rp_uids" ]; then
    say "旧 tmux 清理失败：无法确定要清理的用户身份（id 不可用）；已降级为警告，继续安装"
    mark 'reap|failed|无法确定用户身份'
    return 0
  fi
  _rp_list=$(reap_tmux_list 2>/dev/null)
  _rp_list_rc=$?
  if [ "$_rp_list_rc" -ne 0 ]; then
    say "旧 tmux 清理失败：既没有可读的 /proc 也没有 ps，无法枚举进程；已降级为警告，继续安装"
    mark 'reap|failed|无法枚举进程'
    return 0
  fi
  _rp_anc=$(reap_tmux_ancestors 2>/dev/null)
  _rp_servers=''
  _rp_clients=''
  _rp_skip_uid=' '
  _rp_skipped=''
  # 先挑 server：跳过祖先链上的那个，并记下它的 uid —— 该 uid 的 client / socket
  # 也不能碰，否则用户正在看的 tab 会和这个 server 一起消失。
  for _rp_e in $_rp_list; do
    _rp_p=${_rp_e%%:*}
    _rp_rest=${_rp_e#*:}
    _rp_ou=${_rp_rest%%:*}
    _rp_k=${_rp_rest#*:}
    [ "$_rp_k" = server ] || continue
    _rp_hit=0
    for _rp_u in $_rp_uids; do
      [ "$_rp_ou" = "$_rp_u" ] && _rp_hit=1
    done
    [ "$_rp_hit" = 1 ] || continue
    case $_rp_anc in
      *" $_rp_p "*)
        _rp_skipped="$_rp_skipped $_rp_p"
        case $_rp_skip_uid in
          *" $_rp_ou "*) ;;
          *) _rp_skip_uid="$_rp_skip_uid$_rp_ou " ;;
        esac
        continue ;;
    esac
    _rp_servers="$_rp_servers $_rp_p"
  done
  for _rp_e in $_rp_list; do
    _rp_p=${_rp_e%%:*}
    _rp_rest=${_rp_e#*:}
    _rp_ou=${_rp_rest%%:*}
    _rp_k=${_rp_rest#*:}
    [ "$_rp_k" = client ] || continue
    _rp_hit=0
    for _rp_u in $_rp_uids; do
      [ "$_rp_ou" = "$_rp_u" ] && _rp_hit=1
    done
    [ "$_rp_hit" = 1 ] || continue
    case $_rp_skip_uid in
      *" $_rp_ou "*) continue ;;
    esac
    _rp_clients="$_rp_clients $_rp_p"
  done
  _rp_srv=0
  _rp_cli=0
  for _rp_p in $_rp_servers; do
    kill -0 "$_rp_p" 2>/dev/null && _rp_srv=$((_rp_srv + 1))
  done
  for _rp_p in $_rp_clients; do
    kill -0 "$_rp_p" 2>/dev/null && _rp_cli=$((_rp_cli + 1))
  done
  reap_tmux_kill "$_rp_servers" 2
  reap_tmux_kill "$_rp_clients" 1
  # 被 KILL 的 server 不会自己删 socket；残留 socket 不清，新 client 仍会去连一个
  # 已经死掉的 server。只删本轮清理过的 uid 的目录。
  _rp_sock=0
  _rp_tmp=${TMUX_TMPDIR:-/tmp}
  for _rp_u in $_rp_uids; do
    case $_rp_skip_uid in
      *" $_rp_u "*) continue ;;
    esac
    for _rp_f in "$_rp_tmp/tmux-$_rp_u"/*; do
      [ -e "$_rp_f" ] || continue
      if rm -f "$_rp_f" 2>/dev/null; then _rp_sock=$((_rp_sock + 1)); fi
    done
  done
  say "旧 tmux 清理：旧 server $_rp_srv 个、旧 client $_rp_cli 个、残留 socket $_rp_sock 个"
  mark "reap|done|$_rp_srv|$_rp_cli|$_rp_sock"
  for _rp_p in $_rp_skipped; do
    say "安装器自身运行在 tmux server $_rp_p 里：跳过该会话及其 client / socket，避免清理把安装中断；升级后请在该会话执行 tmux kill-server 再重开"
    mark "reap|skipped|$_rp_p"
  done
  return 0
}
if [ "$REAP_ONLY" = 1 ]; then
  reap_old_tmux
  exit 0
fi
T_START=$(now)
S_NAME=''
S_T0=$T_START
stage_begin() { S_NAME=$1; S_T0=$(now); }
stage_end() {
  S_SECS=$(( $(now) - S_T0 ))
  say "阶段完成：$S_NAME，耗时 $(fmt_dur "$S_SECS")"
  mark "time|$S_NAME|$S_SECS"
}
trap cleanup EXIT
trap 'exit 130' INT TERM
say "安装器启动：目标 tmux >= $MIN_MAJOR.$MIN_MINOR；构建目录 $BD"
[ -z "$TMUX_SHA" ] && say "tmux $TMUX_SRC_VER：没有内置/指定的 SHA256，跳过源码包校验"
[ -z "$LIBEVENT_SHA" ] && say "libevent $LIBEVENT_VER：没有内置/指定的 SHA256，跳过源码包校验"
[ -z "$NCURSES_SHA" ] && say "ncurses $NCURSES_VER：没有内置/指定的 SHA256，跳过源码包校验"
mkdir -p "$BD" || { say "无法创建构建目录 $BD"; mark 'result|failed|setup'; exit 1; }
# 清理必须发生在任何一条安装路径替换 tmux 二进制之前：包管理器（阶段 1）就会换
# 二进制，源码编译（阶段 5）也会，所以放在所有安装层之前。
stage_begin "阶段 0/5 清理旧 tmux 进程"
say "阶段 0/5：清理升级前的 tmux 进程与残留 socket（只针对当前执行身份与 sudo 前的原始用户）"
reap_old_tmux
stage_end

vraw() {
  # 同一 shell 里先跑过一次 `tmux -V` 就会把旧路径缓存进 hash 表；阶段 1 用包管理器
  # 换掉二进制后，裸 `tmux` 仍会命中缓存里的旧版本，检查因此失真。
  hash -r 2>/dev/null
  _v=$(tmux -V 2>/dev/null) || { printf 'none'; return 0; }
  _v=$(printf '%s' "$_v" | tr -d '\r')
  set -- $_v
  if [ $# -ge 2 ]; then printf '%s' "$2"; else printf 'none'; fi
}
vnum() {
  # 任意段数：2.1.13-stable / 6.5 / 3.8a / next-3.4 -> 2.1.13 / 6.5 / 3.8 / 3.4
  printf '%s\n' "$1" | sed -n 's/^[^0-9]*\([0-9][0-9]*\)\.\([0-9][0-9]*\)\(\.[0-9][0-9]*\)\?.*/\1.\2\3/p' | head -1
}
vge() {
  # 版本比较：$1 >= $2。缺字段按 0 处理；解析不出来一律当不满足。
  _a=$(vnum "$1")
  _b=$(vnum "$2")
  [ -n "$_a" ] && [ -n "$_b" ] || return 1
  awk -v a="$_a" -v b="$_b" 'BEGIN {
    split(a, A, "."); split(b, B, ".")
    for (i = 1; i <= 3; i++) {
      x = A[i] + 0; y = B[i] + 0
      if (x > y) exit 0
      if (x < y) exit 1
    }
    exit 0
  }'
}
vok() {
  vge "$1" "$MIN_MAJOR.$MIN_MINOR"
}
probe() { vraw; }

PM=none
for _c in apt-get dnf yum zypper apk pacman brew; do
  if have "$_c"; then PM=$_c; break; fi
done
mark "pm|$PM"

pm_tmux() {
  case $PM in
    apt-get) $TO apt-get update -qq >/dev/null 2>&1; $TO apt-get install -y tmux ;;
    dnf) $TO dnf install -y tmux ;;
    yum) $TO yum install -y tmux ;;
    zypper) $TO zypper -n install tmux ;;
    apk) $TO apk add --no-cache tmux ;;
    pacman) $TO pacman -Sy --noconfirm tmux ;;
    brew) $TO brew install tmux ;;
    *) return 127 ;;
  esac
}
pm_deps() {
  case $PM in
    apt-get)
      $TO apt-get update -qq >/dev/null 2>&1
      $TO apt-get install -y build-essential pkg-config autoconf automake bison >/dev/null 2>&1 || return 1
      $TO apt-get install -y libevent-dev libncurses-dev >/dev/null 2>&1 || true ;;
    dnf|yum)
      $TO $PM install -y gcc make pkgconfig autoconf automake bison xz >/dev/null 2>&1 || return 1
      $TO $PM install -y libevent-devel ncurses-devel >/dev/null 2>&1 || true ;;
    zypper)
      $TO zypper -n install gcc make pkg-config autoconf automake bison >/dev/null 2>&1 || return 1
      $TO zypper -n install libevent-devel ncurses-devel >/dev/null 2>&1 || true ;;
    apk)
      $TO apk add --no-cache build-base pkgconf autoconf automake bison >/dev/null 2>&1 || return 1
      $TO apk add --no-cache libevent-dev ncurses-dev >/dev/null 2>&1 || true ;;
    pacman)
      $TO pacman -Sy --noconfirm --needed base-devel pkgconf >/dev/null 2>&1 || return 1
      $TO pacman -Sy --noconfirm --needed libevent ncurses >/dev/null 2>&1 || true ;;
    brew)
      $TO brew install pkg-config autoconf automake >/dev/null 2>&1 || return 1
      $TO brew install libevent ncurses >/dev/null 2>&1 || true ;;
    *) return 127 ;;
  esac
}

content_length() {
  _url=$1
  if have curl; then
    _cl=$($TO curl -fsSIL --connect-timeout 10 "$_url" 2>/dev/null | tr -d '\r' |
          awk 'tolower($1) == "content-length:" { v = $2 } END { if (v != "") print v }')
  elif have wget; then
    _cl=$($TO wget -qS --spider --timeout=10 "$_url" 2>&1 | tr -d '\r' |
          awk 'tolower($1) == "content-length:" { v = $2 } END { if (v != "") print v }')
  else
    _cl=''
  fi
  case $_cl in ''|*[!0-9]*) _cl=0 ;; esac
  printf '%s' "$_cl"
}
monitor_download() {
  # $1 名字, $2 正在写的 .part 文件, $3 完成标记文件, $4 总字节, $5 开始时间
  _label=$1; _file=$2; _rcf=$3; _total=$4; _t0=$5
  _last=0; _lt=$_t0
  while [ ! -s "$_rcf" ]; do
    sleep 1
    # 重定向失败由 shell 报错，`2>/dev/null` 挡不住；先确认文件存在再读。
    _cur=0
    [ -f "$_file" ] && _cur=$(wc -c < "$_file" 2>/dev/null | tr -d ' ')
    case $_cur in ''|*[!0-9]*) _cur=0 ;; esac
    _tn=$(now)
    _dt=$((_tn - _lt))
    if [ "$_dt" -ge 2 ]; then
      _rate=$(( (_cur - _last) / _dt ))
      [ "$_rate" -lt 0 ] && _rate=0
      if [ "$_total" -gt 0 ]; then
        say "下载 $_label：$(human_size "$_cur")/$(human_size "$_total")（$(pct "$_cur" "$_total")%），$(human_size "$_rate")/s"
      else
        say "下载 $_label：已下载 $(human_size "$_cur")，$(human_size "$_rate")/s"
      fi
      _last=$_cur; _lt=$_tn
    fi
  done
}
dl() {
  # $1 url, $2 目标文件, $3 显示名。下载过程每秒看一次文件大小，至少每两秒
  # 打印一行「已下载/总量（百分比），速度」；换镜像由 fetch 负责提示。
  _url=$1; _dst=$2; _label=$3
  if [ "$FORCE_OFFLINE" = 1 ]; then
    say "目标机下载已禁用（KC_TMUX_FORCE_OFFLINE=1），而 $SRC_DIR 里没有 $_label"
    return 1
  fi
  _total=$(content_length "$_url")
  _t0=$(now)
  _rcf="$_dst.rc"
  rm -f "$_dst.part" "$_rcf"
  if have curl; then
    ( $TO curl -fL --retry 1 --connect-timeout 20 --max-time 600 \
        --speed-limit 1024 --speed-time 20 -o "$_dst.part" "$_url" \
        >"$BD/download.log" 2>&1; printf '%s\n' "$?" > "$_rcf" ) &
  elif have wget; then
    ( $TO wget -O "$_dst.part" "$_url" >"$BD/download.log" 2>&1
      printf '%s\n' "$?" > "$_rcf" ) &
  else
    say "没有 curl / wget，无法下载 $_url"
    return 1
  fi
  BUILD_PID=$!
  monitor_download "$_label" "$_dst.part" "$_rcf" "$_total" "$_t0"
  wait "$BUILD_PID" 2>/dev/null || true
  BUILD_PID=''
  _rc=$(cat "$_rcf" 2>/dev/null || echo 1)
  rm -f "$_rcf"
  if [ "$_rc" -ne 0 ]; then
    _why=$(tail -n 1 "$BD/download.log" 2>/dev/null | tr -d '\r' | cut -c1-120)
    say "下载失败（rc=$_rc）：${_why:-没有输出}"
    rm -f "$_dst.part"
    return 1
  fi
  _got=0
  [ -f "$_dst.part" ] && _got=$(wc -c < "$_dst.part" 2>/dev/null | tr -d ' ')
  case $_got in ''|*[!0-9]*) _got=0 ;; esac
  if [ "$_total" -gt 0 ] && [ "$_got" -ne "$_total" ]; then
    say "下载不完整：$_got/$_total 字节"
    rm -f "$_dst.part"
    return 1
  fi
  mv "$_dst.part" "$_dst" || return 1
  _secs=$(( $(now) - _t0 ))
  [ "$_secs" -lt 1 ] && _secs=1
  say "下载完成：$_label，$(human_size "$_got")，用时 $(fmt_dur "$_secs")，平均 $(human_size $((_got / _secs)))/s"
  return 0
}
fetch() {
  # $1 url, $2 规范文件名（安装器在 SRC_DIR 里找的名字）, $3 版本化文件名
  # （本机缓存用的名字）, $4 目标文件, $5 SHA256
  _url=$1; _name=$2; _alt=$3; _dst=$4; _sha=$5
  if [ -n "$SRC_DIR" ]; then
    _src=''
    if [ -f "$SRC_DIR/$_name" ]; then _src="$SRC_DIR/$_name"
    elif [ -n "$_alt" ] && [ -f "$SRC_DIR/$_alt" ]; then _src="$SRC_DIR/$_alt"; fi
    if [ -n "$_src" ]; then
      say "使用预置源码 $_src（$(human_size $(wc -c < "$_src" 2>/dev/null | tr -d ' '))）"
      cp "$_src" "$_dst" || return 1
    fi
  fi
  if [ ! -f "$_dst" ]; then
    say "目标机下载 $_url"
    if ! dl "$_url" "$_dst" "$_name"; then
      case $_url in
        https://github.com/*)
          if [ -n "$MIRROR" ] && [ "$FORCE_OFFLINE" != 1 ]; then
            say "直连下载失败，改用镜像 $MIRROR"
            dl "$MIRROR$_url" "$_dst" "$_name" || return 1
          else
            return 1
          fi ;;
        *) return 1 ;;
      esac
    fi
  fi
  if sha_ok "$_dst" "$_sha"; then return 0; fi
  say "SHA256 校验失败：下载到的文件与官方校验和不符，已删除"
  rm -f "$_dst"
  return 1
}
sha_ok() {
  [ -n "$2" ] || return 0
  if have sha256sum; then
    _got=$(sha256sum "$1" 2>/dev/null | cut -d' ' -f1)
  elif have shasum; then
    _got=$(shasum -a 256 "$1" 2>/dev/null | cut -d' ' -f1)
  else
    say "主机没有 sha256sum，跳过源码包校验"
    return 0
  fi
  [ "$_got" = "$2" ]
}
SRCDIR=''
unpack() {
  _pkg=$1
  say "解压 $_pkg（$(human_size $(wc -c < "$_pkg" 2>/dev/null | tr -d ' '))）"
  rm -rf "$BD/src"
  mkdir -p "$BD/src" || return 1
  case $1 in
    *.tar.xz) tar xJf "$1" -C "$BD/src" ;;
    *.tar.gz|*.tgz) tar xzf "$1" -C "$BD/src" ;;
    *) tar xf "$1" -C "$BD/src" ;;
  esac || { say "解压 $1 失败"; return 1; }
  SRCDIR=$(ls -d "$BD"/src/*/ 2>/dev/null | head -1)
  [ -n "$SRCDIR" ] || { say "$1 里没有源码目录"; return 1; }
  say "解压完成：$(basename "$SRCDIR")"
  return 0
}

libevent_version_at() {
  # $1 前缀；空串表示编译器/链接器的默认搜索路径。优先编译并运行一个打印
  # event_get_version() 的小程序，拿不到再退回 pkg-config；两条都失败就返回 1
  # （调用方按「不可用」处理，宁可多编一次也不误判为够新）。
  _pfx=${1:-}
  if [ -n "$_pfx" ]; then
    { [ -f "$_pfx/include/event.h" ] || [ -f "$_pfx/include/event2/event.h" ]; } || return 1
    ls "$_pfx"/lib/libevent* >/dev/null 2>&1 || return 1
    _inc="-I$_pfx/include"
    _lib="-L$_pfx/lib -Wl,-rpath,$_pfx/lib -levent"
  else
    _inc=''
    _lib='-levent'
  fi
  printf '#include <event.h>\n#include <stdio.h>\nint main(void){puts(event_get_version());return 0;}\n' > "$BD/lv.c" || return 1
  _v=$($CC $_inc "$BD/lv.c" -o "$BD/lv" $_lib >/dev/null 2>&1 && "$BD/lv" 2>/dev/null)
  if [ -n "$_v" ]; then printf '%s' "$_v"; return 0; fi
  if [ -n "$PC" ]; then
    if [ -n "$_pfx" ]; then
      [ -f "$_pfx/lib/pkgconfig/libevent.pc" ] || return 1
      _v=$(PKG_CONFIG_LIBDIR="$_pfx/lib/pkgconfig" "$PC" --modversion libevent 2>/dev/null)
    else
      _v=$("$PC" --modversion libevent 2>/dev/null)
    fi
    if [ -n "$_v" ]; then printf '%s' "$_v"; return 0; fi
  fi
  return 1
}
ncurses_version_at() {
  # 同 libevent_version_at：编译并运行一个打印 NCURSES_VERSION 的小程序，覆盖
  # 系统与 $PREFIX 两条来源；库链接方式沿用发行版常见的几种组合。
  _pfx=${1:-}
  if [ -n "$_pfx" ]; then
    [ -f "$_pfx/include/curses.h" ] || return 1
    ls "$_pfx"/lib/libncurses* >/dev/null 2>&1 || return 1
    _inc="-I$_pfx/include"
    _base="-L$_pfx/lib -Wl,-rpath,$_pfx/lib"
  else
    _inc=''
    _base=''
  fi
  printf '#include <curses.h>\n#include <stdio.h>\nint main(void){\n#ifdef NCURSES_VERSION\nputs(NCURSES_VERSION);\n#else\nputs("unknown");\n#endif\nreturn 0;}\n' > "$BD/nv.c" || return 1
  for _link in "$_base -lncurses -ltinfo" "$_base -ltinfo" "$_base -lncurses"; do
    _v=$($CC $_inc "$BD/nv.c" -o "$BD/nv" $_link >/dev/null 2>&1 && "$BD/nv" 2>/dev/null)
    if [ -n "$_v" ] && [ "$_v" != unknown ]; then printf '%s' "$_v"; return 0; fi
  done
  if [ -n "$PC" ]; then
    if [ -n "$_pfx" ]; then
      _v=''
      for _pcname in ncurses ncursesw; do
        [ -f "$_pfx/lib/pkgconfig/$_pcname.pc" ] || continue
        _v=$(PKG_CONFIG_LIBDIR="$_pfx/lib/pkgconfig" "$PC" --modversion "$_pcname" 2>/dev/null)
        [ -n "$_v" ] && break
      done
    else
      _v=$("$PC" --modversion ncurses 2>/dev/null)
      [ -n "$_v" ] || _v=$("$PC" --modversion ncursesw 2>/dev/null)
    fi
    if [ -n "$_v" ]; then printf '%s' "$_v"; return 0; fi
  fi
  return 1
}
fail_libevent() {
  mark 'libevent|failed'
  say "libevent 需要 >= $(vnum "$LIBEVENT_VER")；当前检测到：${LEV_PFX:-${LEV_SYS:-未检测到}}"
  say "下一步：装 libevent 开发包（yum/dnf install -y libevent-devel，apt-get install -y libevent-dev），或把官方源码包预置到 \$KC_TMUX_SRC_DIR（文件名 libevent.tar.gz）。下载地址 $LIBEVENT_URL"
  return 1
}
fail_ncurses() {
  mark 'ncurses|failed'
  say "ncurses 需要 >= $(vnum "$NCURSES_VER")；当前检测到：${NCV_PFX:-${NCV_SYS:-未检测到}}"
  say "下一步：装 ncurses 开发包（yum/dnf install -y ncurses-devel，apt-get install -y libncurses-dev），或把官方源码包预置到 \$KC_TMUX_SRC_DIR（文件名 ncurses.tar.gz）。下载地址 $NCURSES_URL"
  return 1
}
fail_tmux() {
  mark 'tmux|failed'
  say "下一步：确认能访问 $TMUX_SRC_URL（或把 tmux.tar.gz 预置到 \$KC_TMUX_SRC_DIR）；也可以改用 package_path 传离线包。"
  return 1
}

_interesting_build_line() {
  # 只挑编译单元级摘要，避免几千行原始编译命令糊屏。libevent / tmux 的 automake
  # 输出是 `  CC foo.o`、`  CCLD ...`；ncurses 自己那套会直接打印 gcc 命令行，
  # 这里把它压成 `CC ../foo/bar.c`。
  awk '
    /^[[:space:]]*(CC|CCLD|CXX|CXXLD|AR|RANLIB|GEN|SHLIB|LINK|INSTALL)[[:space:]]/ { print; next }
    /(^|[[:space:]/])(cc|gcc|clang|ccache|g\+\+)([[:space:]]|$)/ {
      if ($0 ~ /(^|[[:space:]])-c([[:space:]]|$)/) {
        for (i = NF; i > 0; i--) if ($i ~ /\.[cC]$/) { print "  CC       " $i; next }
      }
      if ($0 ~ /(^|[[:space:]])-o[[:space:]]/) {
        for (i = 1; i < NF; i++) if ($i == "-o") { print "  CCLD     " $(i + 1); next }
      }
    }
    /(^|[[:space:]])-c[[:space:]]+[^ ]+\.[cC]([[:space:]]|$)/ {
      line = $0
      sub(/.*[[:space:]]-c[[:space:]]+/, "", line)
      sub(/[[:space:]].*/, "", line)
      print "  CC       " line
      next
    }
    /^(making|building|compiling)[[:space:]]/ { print; next }
  ' | head -n 6
}
watch_build() {
  # $1 标签（组件 + 当前阶段）, $2 日志, $3 完成标记, $4 开始时间
  _label=$1; _clog=$2; _rcf=$3; _bt0=$4
  _seen=0; _last=$(now)
  while [ ! -s "$_rcf" ]; do
    sleep 1
    _lines=$(wc -l < "$_clog" 2>/dev/null | tr -d ' ')
    case $_lines in ''|*[!0-9]*) _lines=0 ;; esac
    if [ "$_lines" -gt "$_seen" ]; then
      _new=$(tail -n +$((_seen + 1)) "$_clog" 2>/dev/null)
      _seen=$_lines
      if [ "$VERBOSE" = 1 ]; then
        printf '%s\n' "$_new"
      else
        _shown=$(printf '%s\n' "$_new" | _interesting_build_line)
        [ -n "$_shown" ] && printf '%s\n' "$_shown"
      fi
      _last=$(now)
    fi
    if [ $(( $(now) - _last )) -ge "$HEARTBEAT" ]; then
      _tail=$(tail -n 1 "$_clog" 2>/dev/null | tr -d '\r' | cut -c1-80)
      say "$_label 进行中：已用 $(fmt_dur $(( $(now) - _bt0 )))，最近输出：${_tail:-（暂无）}"
      _last=$(now)
    fi
  done
  # 构建可能正好在最后一次 sleep 里结束：把剩下的输出补完，别丢最后几行。
  _lines=$(wc -l < "$_clog" 2>/dev/null | tr -d ' ')
  case $_lines in ''|*[!0-9]*) _lines=0 ;; esac
  if [ "$_lines" -gt "$_seen" ]; then
    _new=$(tail -n +$((_seen + 1)) "$_clog" 2>/dev/null)
    if [ "$VERBOSE" = 1 ]; then
      printf '%s\n' "$_new"
    else
      _shown=$(printf '%s\n' "$_new" | _interesting_build_line)
      [ -n "$_shown" ] && printf '%s\n' "$_shown"
    fi
  fi
}
run_watched() {
  # $1 标签, $2 日志, $3 完成标记, $4 要运行的函数
  _label=$1; _log=$2; _rcf=$3; _fn=$4
  : > "$_log"; rm -f "$_rcf"
  _bt0=$(now)
  (
    "$_fn"
    printf '%s\n' "$?" > "$_rcf"
  ) >"$_log" 2>&1 &
  BUILD_PID=$!
  watch_build "$_label" "$_log" "$_rcf" "$_bt0"
  wait "$BUILD_PID" 2>/dev/null || true
  BUILD_PID=''
  _rc=$(cat "$_rcf" 2>/dev/null || echo 1)
  case $_rc in ''|*[!0-9]*) _rc=1 ;; esac
  return "$_rc"
}

libevent_configure() {
  cd "$SRCDIR" && ./configure --prefix="$PREFIX" --disable-openssl \
    --disable-samples --disable-libevent-regress
}
libevent_make() {
  cd "$SRCDIR" && $MAKE -j"$JOBS" && $MAKE install
}
build_libevent() {
  say "阶段 3/5：源码编译 libevent $LIBEVENT_VER（发行版没有可用的开发包）"
  _t=$(now)
  fetch "$LIBEVENT_URL" libevent.tar.gz "libevent-$LIBEVENT_VER.tar.gz" \
    "$BD/libevent.tar.gz" "$LIBEVENT_SHA" || { fail_libevent; return 1; }
  say "libevent 源码包准备完成，耗时 $(fmt_dur $(( $(now) - _t )))"
  unpack "$BD/libevent.tar.gz" || { fail_libevent; return 1; }
  _c0=$(now)
  run_watched "libevent 配置" "$BD/build-libevent-configure.log" \
        "$BD/libevent-configure.rc" libevent_configure
  _rc=$?
  if [ "$_rc" -ne 0 ]; then
    say "libevent configure 失败；日志最后 12 行："
    tail -12 "$BD/build-libevent-configure.log" 2>/dev/null
    fail_libevent
    return 1
  fi
  say "libevent 配置完成，耗时 $(fmt_dur $(( $(now) - _c0 )))"
  _m0=$(now)
  run_watched "libevent 编译" "$BD/build-libevent.log" \
        "$BD/libevent-make.rc" libevent_make
  _rc=$?
  if [ "$_rc" -ne 0 ]; then
    say "libevent 编译/安装失败；日志最后 12 行："
    tail -12 "$BD/build-libevent.log" 2>/dev/null
    fail_libevent
    return 1
  fi
  say "libevent 编译安装完成，耗时 $(fmt_dur $(( $(now) - _m0 )))"
  _v=$(libevent_version_at "$PREFIX" || true)
  if [ -n "$_v" ] && vge "$_v" "$LIBEVENT_VER"; then
    mark 'libevent|built'
    mark "dver|libevent|$_v"
    say "libevent $_v 编译安装完成（$PREFIX，要求 >= $(vnum "$LIBEVENT_VER")）"
    return 0
  fi
  say "libevent 安装后版本检测：${_v:-不可用}，仍低于目标 $(vnum "$LIBEVENT_VER")"
  fail_libevent
  return 1
}
ncurses_configure() {
  # tmux 只需要 ncurses 的 C 接口；C++ 绑定在 GCC 15 上编译不过（type_traits 里
  # __is_integral_helper 重复定义），而且编它纯属浪费，所以显式关掉。
  cd "$SRCDIR" && ./configure --prefix="$PREFIX" --disable-widec --with-shared \
    --without-debug --without-ada --without-manpages --with-termlib \
    --without-cxx --without-cxx-binding --enable-overwrite
}
ncurses_make() {
  cd "$SRCDIR" && $MAKE -j"$JOBS" && $MAKE install
}
build_ncurses() {
  say "阶段 4/5：源码编译 ncurses $NCURSES_VER（缺少 curses.h / -lncurses）"
  _t=$(now)
  fetch "$NCURSES_URL" ncurses.tar.gz "ncurses-$NCURSES_VER.tar.gz" \
    "$BD/ncurses.tar.gz" "$NCURSES_SHA" || { fail_ncurses; return 1; }
  say "ncurses 源码包准备完成，耗时 $(fmt_dur $(( $(now) - _t )))"
  unpack "$BD/ncurses.tar.gz" || { fail_ncurses; return 1; }
  _c0=$(now)
  run_watched "ncurses 配置" "$BD/build-ncurses-configure.log" \
        "$BD/ncurses-configure.rc" ncurses_configure
  _rc=$?
  if [ "$_rc" -ne 0 ]; then
    say "ncurses configure 失败；日志最后 12 行："
    tail -12 "$BD/build-ncurses-configure.log" 2>/dev/null
    fail_ncurses
    return 1
  fi
  say "ncurses 配置完成，耗时 $(fmt_dur $(( $(now) - _c0 )))"
  _m0=$(now)
  run_watched "ncurses 编译" "$BD/build-ncurses.log" \
        "$BD/ncurses-make.rc" ncurses_make
  _rc=$?
  if [ "$_rc" -ne 0 ]; then
    say "ncurses 编译/安装失败；日志最后 12 行："
    tail -12 "$BD/build-ncurses.log" 2>/dev/null
    fail_ncurses
    return 1
  fi
  say "ncurses 编译安装完成，耗时 $(fmt_dur $(( $(now) - _m0 )))"
  _v=$(ncurses_version_at "$PREFIX" || true)
  if [ -n "$_v" ] && vge "$_v" "$NCURSES_VER"; then
    mark 'ncurses|built'
    mark "dver|ncurses|$_v"
    say "ncurses $_v 编译安装完成（$PREFIX，要求 >= $(vnum "$NCURSES_VER")）"
    return 0
  fi
  say "ncurses 安装后版本检测：${_v:-不可用}，仍低于目标 $(vnum "$NCURSES_VER")"
  fail_ncurses
  return 1
}
tmux_configure() {
  cd "$SRCDIR" && ./configure --prefix="$PREFIX" \
    CPPFLAGS="-I$PREFIX/include ${CPPFLAGS:-}" \
    LDFLAGS="-L$PREFIX/lib -Wl,-rpath,$PREFIX/lib ${LDFLAGS:-}" \
    LIBEVENT_CFLAGS="$_le_cf" LIBEVENT_LIBS="$_le_libs" \
    PKG_CONFIG_PATH="$PREFIX/lib/pkgconfig:${PKG_CONFIG_PATH:-}"
}
tmux_make() {
  cd "$SRCDIR" && $MAKE -j"$JOBS" && $MAKE install
}
build_tmux() {
  say "阶段 5/5：源码编译 tmux $TMUX_SRC_VER（目标 $PREFIX）"
  _t=$(now)
  fetch "$TMUX_SRC_URL" tmux.tar.gz "tmux-$TMUX_SRC_VER.tar.gz" \
    "$BD/tmux.tar.gz" "$TMUX_SHA" || { fail_tmux; return 1; }
  say "tmux 源码包准备完成，耗时 $(fmt_dur $(( $(now) - _t )))"
  unpack "$BD/tmux.tar.gz" || { fail_tmux; return 1; }
  _le_cf="-I$PREFIX/include -I/usr/include"
  _le_libs="-L$PREFIX/lib -L/usr/lib64 -L/usr/lib -levent"
  if [ -n "$PC" ] && "$PC" --atleast-version="$LIBEVENT_MIN" libevent >/dev/null 2>&1; then
    _le_cf=''
    _le_libs=''
  fi
  _c0=$(now)
  run_watched "tmux 配置" "$BD/build-tmux-configure.log" \
        "$BD/tmux-configure.rc" tmux_configure
  _rc=$?
  if [ "$_rc" -ne 0 ]; then
    say "tmux configure 失败；日志最后 12 行："
    tail -12 "$BD/build-tmux-configure.log" 2>/dev/null
    fail_tmux
    return 1
  fi
  say "tmux 配置完成，耗时 $(fmt_dur $(( $(now) - _c0 )))"
  _m0=$(now)
  run_watched "tmux 编译" "$BD/build-tmux.log" "$BD/tmux-make.rc" tmux_make
  _rc=$?
  if [ "$_rc" -ne 0 ]; then
    say "tmux 编译/安装失败；日志最后 12 行："
    tail -12 "$BD/build-tmux.log" 2>/dev/null
    fail_tmux
    return 1
  fi
  say "tmux 编译安装完成，耗时 $(fmt_dur $(( $(now) - _m0 )))"
  mark 'tmux|built'
  say "tmux $TMUX_SRC_VER 编译安装完成（$PREFIX/bin/tmux）"
  return 0
}

stage_begin "阶段 1/5 包管理器（$PM）"
say "阶段 1/5：用包管理器（$PM）安装 tmux"
if [ "$PM" = none ]; then
  mark 'pkg|127'
  say "没有可用的包管理器，跳过这一层"
else
  pm_tmux >/dev/null 2>&1
  _rc=$?
  mark "pkg|$_rc"
  [ "$_rc" -eq 0 ] || say "包管理器安装 tmux 没有成功（rc=$_rc），继续下一层"
fi
stage_end
V=$(probe)
mark "ver|$V"
if vok "$V"; then
  say "当前 tmux 已是 $V（>= $MIN_MAJOR.$MIN_MINOR），不需要源码编译"
  mark "result|ok|$V"
  exit 0
fi
if [ "$V" = none ]; then say "当前没有 tmux，继续"; else say "当前 tmux $V 未达标，继续"; fi

stage_begin "阶段 2/5 构建依赖（$PM）"
say "阶段 2/5：安装构建依赖（$PM）"
if [ "$PM" = none ]; then
  mark 'deps|127'
else
  pm_deps >/dev/null 2>&1
  _rc=$?
  mark "deps|$_rc"
  [ "$_rc" -eq 0 ] || say "依赖安装失败或部分缺失（rc=$_rc），继续检查实际可用的工具与头文件"
fi
stage_end
# 依赖装完再探一次：某些发行版的元包会顺带把 tmux 拉进来，不能只看阶段一的结果。
V=$(probe)
mark "ver|$V"
if vok "$V"; then
  say "依赖装完后 tmux 已是 $V（>= $MIN_MAJOR.$MIN_MINOR），不需要源码编译"
  mark "result|ok|$V"
  exit 0
fi

stage_begin "阶段 3/5 检查工具链与 libevent"
say "阶段 3/5：检查编译工具链与 libevent / ncurses"
CC=$(command -v cc 2>/dev/null || command -v gcc 2>/dev/null || true)
MAKE=$(command -v make 2>/dev/null || true)
PC=$(command -v pkg-config 2>/dev/null || command -v pkgconf 2>/dev/null || true)
_miss=''
[ -n "$CC" ] || _miss="$_miss cc"
[ -n "$MAKE" ] || _miss="$_miss make"
if [ -n "$_miss" ]; then
  mark "tool|missing:$_miss"
  say "缺少编译工具：$_miss；没有工具无法从源码编译 tmux"
  say "下一步：装编译器与 make（yum/dnf install -y gcc make，apt-get install -y build-essential），再重试"
  mark 'result|failed|toolchain'
  exit 1
fi
mark 'tool|ok'
if [ -n "$PC" ]; then
  mark 'pc|ok'
else
  mark 'pc|missing'
  say "没有 pkg-config：tmux 配置时改用显式 LIBEVENT_CFLAGS / LIBEVENT_LIBS"
fi

LEV_PFX=$(libevent_version_at "$PREFIX" || true)
LEV_SYS=$(libevent_version_at '' || true)
if [ -n "$LEV_PFX" ] && vge "$LEV_PFX" "$LIBEVENT_VER"; then
  mark 'libevent|have'
  mark "dver|libevent|$LEV_PFX"
  say "libevent $LEV_PFX（$PREFIX）满足 >= $(vnum "$LIBEVENT_VER")，跳过编译"
elif [ -z "$LEV_PFX" ] && [ -n "$LEV_SYS" ] && vge "$LEV_SYS" "$LIBEVENT_VER"; then
  mark 'libevent|have'
  mark "dver|libevent|$LEV_SYS"
  say "libevent $LEV_SYS（系统）满足 >= $(vnum "$LIBEVENT_VER")，跳过编译"
else
  if [ -n "$LEV_PFX" ]; then
    say "libevent $LEV_PFX（$PREFIX）低于目标 $(vnum "$LIBEVENT_VER")，重新编译升级"
  elif [ -n "$LEV_SYS" ]; then
    say "libevent $LEV_SYS（系统）低于目标 $(vnum "$LIBEVENT_VER")，源码编译到 $PREFIX"
  else
    say "libevent 开发包不可用或版本无法识别（要求 >= $(vnum "$LIBEVENT_VER")），源码编译到 $PREFIX"
  fi
  build_libevent || { mark 'result|failed|libevent'; exit 1; }
fi
stage_end
stage_begin "阶段 4/5 ncurses"
NCV_PFX=$(ncurses_version_at "$PREFIX" || true)
NCV_SYS=$(ncurses_version_at '' || true)
if [ -n "$NCV_PFX" ] && vge "$NCV_PFX" "$NCURSES_VER"; then
  mark 'ncurses|have'
  mark "dver|ncurses|$NCV_PFX"
  say "ncurses $NCV_PFX（$PREFIX）满足 >= $(vnum "$NCURSES_VER")，跳过编译"
elif [ -z "$NCV_PFX" ] && [ -n "$NCV_SYS" ] && vge "$NCV_SYS" "$NCURSES_VER"; then
  mark 'ncurses|have'
  mark "dver|ncurses|$NCV_SYS"
  say "ncurses $NCV_SYS（系统）满足 >= $(vnum "$NCURSES_VER")，跳过编译"
else
  if [ -n "$NCV_PFX" ]; then
    say "ncurses $NCV_PFX（$PREFIX）低于目标 $(vnum "$NCURSES_VER")，重新编译升级"
  elif [ -n "$NCV_SYS" ]; then
    say "ncurses $NCV_SYS（系统）低于目标 $(vnum "$NCURSES_VER")，源码编译到 $PREFIX"
  else
    say "ncurses 开发包不可用或版本无法识别（要求 >= $(vnum "$NCURSES_VER")），源码编译到 $PREFIX"
  fi
  build_ncurses || { mark 'result|failed|ncurses'; exit 1; }
fi
stage_end
stage_begin "阶段 5/5 tmux"
if ! build_tmux; then
  if [ ! -f "$PREFIX/include/event.h" ] && grep -qi 'libevent' "$BD/build-tmux.log" 2>/dev/null; then
    say "tmux 配置报告 libevent 不可用；改为源码编译 libevent 后重试一次"
    if build_libevent; then
      build_tmux || { mark 'result|failed|tmux-src'; exit 1; }
    else
      mark 'result|failed|libevent'
      exit 1
    fi
  else
    mark 'result|failed|tmux-src'
    exit 1
  fi
fi
stage_end

_nv=none
if [ -x "$PREFIX/bin/tmux" ]; then
  _nv=$("$PREFIX/bin/tmux" -V 2>/dev/null | tr -d '\r')
  set -- $_nv
  if [ $# -ge 2 ]; then _nv=$2; else _nv=none; fi
  mark "ver|$_nv"
  V=$_nv
else
  V=$(probe)
  mark "ver|$V"
fi
if vok "$V"; then
  say "安装完成：tmux $V（>= $MIN_MAJOR.$MIN_MINOR），总耗时 $(fmt_dur $(( $(now) - T_START )))"
  mark "result|ok|$V"
  exit 0
fi
if [ -x "$PREFIX/bin/tmux" ]; then
  _real=$(command -v tmux 2>/dev/null || true)
  if [ -n "$_real" ] && [ "$_real" != "$PREFIX/bin/tmux" ] && vok "$_nv"; then
    say "PATH 里先找到的是 $_real（$V），$PREFIX/bin/tmux 是新版（$_nv）；把前者链接到新版"
    ln -sf "$PREFIX/bin/tmux" "$_real" 2>/dev/null || true
    V=$(probe)
    mark "ver|$V"
    if vok "$V"; then
      say "链接后 tmux -V = $V，总耗时 $(fmt_dur $(( $(now) - T_START )))"
      mark "result|ok|$V"
      exit 0
    fi
  fi
fi
say "安装流程结束，但 tmux -V 仍是 $V（< $MIN_MAJOR.$MIN_MINOR），判定失败"
say "下一步：用 command -v tmux 看 PATH 里先找到的是哪个，把 $PREFIX/bin 放到 PATH 前面，或把 $PREFIX/bin/tmux 链接到旧路径"
mark 'result|failed|verify'
exit 1
'''


def _tmux_installer_script() -> str:
    """把常量填进安装器模板，得到一段可直接在目标机执行的 POSIX 脚本。"""
    pairs = {
        "@MIN_MAJOR@": str(TMUX_HOST_MIN_VERSION[0]),
        "@MIN_MINOR@": str(TMUX_HOST_MIN_VERSION[1]),
        "@TMUX_SRC_VER@": TMUX_SRC_VERSION,
        "@TMUX_SRC_URL@": TMUX_SRC_URL,
        "@LIBEVENT_VER@": LIBEVENT_SRC_VERSION,
        "@LIBEVENT_URL@": LIBEVENT_SRC_URL,
        "@LIBEVENT_MIN@": TMUX_LIBEVENT_MIN_TEXT,
        "@NCURSES_VER@": NCURSES_SRC_VERSION,
        "@NCURSES_URL@": NCURSES_SRC_URL,
        "@MIRROR@": TMUX_SRC_MIRROR,
        "@LIBEVENT_SHA@": LIBEVENT_SRC_SHA256,
        "@TMUX_SHA@": TMUX_SRC_SHA256,
        "@NCURSES_SHA@": NCURSES_SRC_SHA256,
        "@PREFIX@": TMUX_SRC_PREFIX,
        "@BUILD_DIR@": TMUX_SRC_BUILD_DIR,
    }
    script = _TMUX_INSTALLER_TEMPLATE
    for key, value in pairs.items():
        script = script.replace(key, value)
    return script


def _tmux_installer_run_cmd(run_path: str, env: dict[str, str] | None = None) -> str:
    """在目标机上按路径执行已落盘的安装器，结束后删掉脚本。

    安装器正文已增长到 20 KB 以上，不再适合用一行 base64 灌进终端：SSH 目标经
    SFTP 落盘，本机 / WSL 目标写本机临时文件（WSL 路径由调用方转换）。`env` 里的
    变量以赋值前缀挂在 `sh <脚本>` 前面，`sudo -n -- sh -c '...'` 下同样生效。"""
    q = shlex.quote(run_path)
    assigns = ""
    if env:
        assigns = " ".join(f"{key}={shlex.quote(value)}"
                           for key, value in env.items()) + " "
    return f"{assigns}sh {q}; rc=$?; rm -f {q}; exit $rc"


async def _tmux_stage_installer_target(p: Page, s: dict, skind: str,
                                       timeout: int, wsl: bool
                                       ) -> tuple[str, Path, str | None]:
    """把安装器放到目标机可读的位置，返回 (执行路径, 本机文件, 远端文件)。

    - 本机 tab（含本机 WSL）：写本机临时文件，按路径执行；
    - SSH 目标：经 SFTP 上传；Windows + WSL 目标上传到 Windows 临时目录，返回
      WSL 侧 /mnt/... 路径。
    """
    local = _tmux_stage_script(_tmux_installer_script())
    remote: str | None = None
    try:
        if (s.get("protocol") or "").lower() != "ssh":
            run_path = _wsl_path(local) if wsl else str(local.resolve())
            return run_path, local, remote
        if wsl:
            spots = await _tmux_windows_temp_dirs(p, s, skind, timeout)
            if spots is None:
                raise RuntimeError(
                    "这台 Windows 主机的 WSL 临时目录没能确定，安装器无处落盘；"
                    "没有执行安装。")
            win_dir, wsl_dir = spots
            remote = f"{win_dir}/{local.name}"
            run_path = f"{wsl_dir}/{local.name}"
        else:
            remote = f"/tmp/.kc-tmux-install-{uuid.uuid4().hex[:8]}.sh"
            run_path = remote
        size = local.stat().st_size
        got = await _sftp_call(
            p, s, "sftpPut", (str(local.resolve()), remote, 0o700, size, timeout),
            timeout, "SFTP upload of the tmux installer")
        if got.get("size") != size:
            raise RuntimeError("安装器上传不完整；没有执行安装。")
        return run_path, local, remote
    except BaseException:
        with contextlib.suppress(OSError):
            local.unlink(missing_ok=True)
        raise


# ---------- 源码包：本机缓存 + SFTP 投递 ------------------------------------
# 目标机常是离线或连不上 GitHub 的。三个 tar 包优先在 MCP server 所在机器下载
# （纯 Python urllib，不依赖任何 shell，Windows / Linux / macOS 同一套代码），
# 校验 SHA256 后缓存；安装某台主机时经 Termius 的 SFTP 通道投递过去。本机也拿
# 不到包时才回退到目标机自行下载（安装器里保留了直连 + 镜像 + 进度显示）。
def _tmux_env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def _tmux_src_specs() -> list[dict]:
    """三个源码包的版本 / URL / SHA256；与安装器读的是同一组环境变量。

    只覆盖版本时按上游命名规则推导 URL；没有显式 SHA256 时留空（安装器会跳过
    校验并明确提示），避免拿旧版本的内置校验和去卡新下载的包。
    """
    tmux_ver = _tmux_env("KC_TMUX_SRC_VERSION") or TMUX_SRC_VERSION
    lib_ver = (_tmux_env("KC_TMUX_LIBEVENT_VERSION")
               or LIBEVENT_SRC_VERSION)
    nc_ver = _tmux_env("KC_TMUX_NCURSES_VERSION") or NCURSES_SRC_VERSION
    tmux_url = _tmux_env("KC_TMUX_SRC_URL") or (
        TMUX_SRC_URL if tmux_ver == TMUX_SRC_VERSION else
        "https://github.com/tmux/tmux/releases/download/"
        f"{tmux_ver}/tmux-{tmux_ver}.tar.gz")
    lib_url = _tmux_env("KC_TMUX_LIBEVENT_URL") or (
        LIBEVENT_SRC_URL if lib_ver == LIBEVENT_SRC_VERSION else
        "https://github.com/libevent/libevent/releases/download/"
        f"release-{lib_ver}/libevent-{lib_ver}.tar.gz")
    nc_url = _tmux_env("KC_TMUX_NCURSES_URL") or (
        NCURSES_SRC_URL if nc_ver == NCURSES_SRC_VERSION else
        "https://ftp.gnu.org/gnu/ncurses/ncurses-"
        f"{nc_ver}.tar.gz")
    tmux_sha = _tmux_env("KC_TMUX_SRC_SHA256").lower() or (
        TMUX_SRC_SHA256 if tmux_ver == TMUX_SRC_VERSION else "")
    lib_sha = _tmux_env("KC_TMUX_LIBEVENT_SHA256").lower() or (
        LIBEVENT_SRC_SHA256 if lib_ver == LIBEVENT_SRC_VERSION else "")
    nc_sha = _tmux_env("KC_TMUX_NCURSES_SHA256").lower() or (
        NCURSES_SRC_SHA256 if nc_ver == NCURSES_SRC_VERSION else "")
    return [
        {"key": "tmux", "file": "tmux.tar.gz", "version": tmux_ver,
         "url": tmux_url, "sha256": tmux_sha, "mirror": True},
        {"key": "libevent", "file": "libevent.tar.gz",
         "version": lib_ver, "url": lib_url, "sha256": lib_sha,
         "mirror": True},
        {"key": "ncurses", "file": "ncurses.tar.gz",
         "version": nc_ver, "url": nc_url, "sha256": nc_sha,
         "mirror": False},
    ]


# 这些变量从 MCP server 的环境透传给目标机上的安装器。sudo -n sh -c 会重置
# 环境，所以不能指望目标 shell 里 export 过就自动生效；这里的值显式写在命令行上。
_TMUX_FORWARD_ENV = (
    "KC_TMUX_SRC_VERSION", "KC_TMUX_LIBEVENT_VERSION",
    "KC_TMUX_NCURSES_VERSION", "KC_TMUX_SRC_URL", "KC_TMUX_LIBEVENT_URL",
    "KC_TMUX_NCURSES_URL", "KC_TMUX_SRC_SHA256", "KC_TMUX_LIBEVENT_SHA256",
    "KC_TMUX_NCURSES_SHA256", "KC_TMUX_VERBOSE", "KC_TMUX_MIRROR",
    "KC_TMUX_HEARTBEAT",
)


def _tmux_forward_env() -> dict[str, str]:
    return {name: os.environ[name] for name in _TMUX_FORWARD_ENV
            if name in os.environ}


def _tmux_src_cache_dir() -> Path:
    """可见、可复用、可清理的本机缓存目录；KC_TMUX_CACHE_DIR 可整体重定向。"""
    custom = os.environ.get(TMUX_SRC_CACHE_ENV)
    if custom:
        return Path(custom).expanduser()
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA")
        root = Path(base) if base else Path.home() / "AppData" / "Local"
        return root / "termius-mcp" / "tmux-src"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "termius-mcp" / "tmux-src"
    base = os.environ.get("XDG_CACHE_HOME")
    root = Path(base) if base else Path.home() / ".cache"
    return root / "termius-mcp" / "tmux-src"


def _tmux_cached_name(spec: dict) -> str:
    return f"{spec['key']}-{spec['version']}.tar.gz"


def _tmux_fmt_size(n: int | float) -> str:
    n = int(max(n, 0))
    if n >= 1024 * 1024:
        return f"{n / (1024 * 1024):.1f} MB"
    if n >= 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n} B"


def _tmux_sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _tmux_download_sync(url: str, dest: Path, sha256: str, state: dict) -> dict:
    """下载到 `<dest>.part` 再原子改名；边写边算 SHA256，进度写进 state。"""
    part = dest.with_name(dest.name + ".part")
    digest = hashlib.sha256()
    got = max(state.get("got", 0), 0)
    total = max(state.get("total", 0), 0)
    started = time.time()
    req = urllib.request.Request(
        url, headers={"User-Agent": f"termius-mcp/{__version__}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            total = int(resp.headers.get("Content-Length") or 0)
            state["total"] = total
            with part.open("wb") as f:
                while True:
                    chunk = resp.read(64 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
                    digest.update(chunk)
                    got += len(chunk)
                    state["got"] = got
        if total and got != total:
            raise RuntimeError(f"下载不完整：{got}/{total} 字节")
        actual = digest.hexdigest()
        if sha256 and actual != sha256:
            raise RuntimeError(f"SHA256 不符（得到 {actual}）")
        os.replace(part, dest)
        secs = max(time.time() - started, 0.001)
        return {"bytes": got, "secs": secs, "rate": got / secs}
    finally:
        with contextlib.suppress(OSError):
            part.unlink()


async def _tmux_download_with_progress(url: str, dest: Path, spec: dict, notes) -> dict:
    """线程里下载，当前协程每两秒把「字节/总量（百分比）/速度」写进目标 tab。"""
    state = {"got": 0, "total": 0}
    loop = asyncio.get_running_loop()
    fut = loop.run_in_executor(
        None, _tmux_download_sync, url, dest, spec["sha256"], state)
    started = last_t = time.time()
    last_bytes = 0
    while True:
        done, _ = await asyncio.wait({fut}, timeout=1.0)
        if done:
            break
        now = time.time()
        if now - last_t >= 2.0:
            got, total = state["got"], state["total"]
            rate = int(max(got - last_bytes, 0) / max(now - last_t, 0.001))
            if total:
                await notes(f"本机下载 {dest.name}：{_tmux_fmt_size(got)}/"
                            f"{_tmux_fmt_size(total)}（{got * 100 // total}%），"
                            f"{_tmux_fmt_size(rate)}/s")
            else:
                await notes(f"本机下载 {dest.name}：已下载 {_tmux_fmt_size(got)}，"
                            f"{_tmux_fmt_size(rate)}/s")
            last_t, last_bytes = now, got
    return await fut


async def _tmux_download_source(spec: dict, dest: Path, notes) -> None:
    """直连 -> 直连重试 -> 镜像 -> 镜像重试；每次失败都写成一行可见提示。"""
    attempts: list[tuple[str, str, bool]] = [
        ("直连第 1 次", spec["url"], False),
        ("直连重试", spec["url"], False),
    ]
    mirror = os.environ.get("KC_TMUX_MIRROR", TMUX_SRC_MIRROR)
    if spec.get("mirror") and mirror:
        mirrored = mirror + spec["url"]
        attempts.append(("镜像第 1 次", mirrored, True))
        attempts.append(("镜像重试", mirrored, True))
    last = ""
    for i, (label, url, via_mirror) in enumerate(attempts):
        try:
            info = await _tmux_download_with_progress(url, dest, spec, notes)
            await notes(f"本机下载完成：{dest.name}（{_tmux_fmt_size(info['bytes'])}，"
                        f"用时 {info['secs']:.1f}s，平均 "
                        f"{_tmux_fmt_size(int(info['rate']))}/s"
                        f"{'，来自镜像' if via_mirror else ''}）")
            return
        except Exception as e:
            last = f"{type(e).__name__}: {e}"
            if i + 1 >= len(attempts):
                break
            nxt = attempts[i + 1]
            if nxt[2] and not via_mirror:
                await notes(f"{label}失败（{last[:180]}）；改用镜像 {mirror}")
            else:
                await notes(f"{label}失败（{last[:180]}）；重试")
    raise RuntimeError(last or "下载失败")


async def _tmux_fetch_sources_local(notes) -> list[tuple[dict, Path]] | None:
    """本机下载/校验三个源码包；任何一个拿不到就整体返回 None，让调用方回退。"""
    try:
        cache = _tmux_src_cache_dir()
        cache.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        await notes(f"本机缓存目录不可用（{e}）；回退到目标机自行下载")
        return None
    out: list[tuple[dict, Path]] = []
    for spec in _tmux_src_specs():
        dest = cache / _tmux_cached_name(spec)
        if dest.is_file():
            if not spec["sha256"]:
                # 自定义版本没有官方校验和：只要有内容就复用，不再每次重下。
                good = dest.stat().st_size > 0
            else:
                try:
                    good = (await asyncio.to_thread(_tmux_sha256_file, dest)
                            == spec["sha256"])
                except OSError:
                    good = False
            if good:
                await notes(f"本机缓存命中 {dest.name}（"
                            f"{_tmux_fmt_size(dest.stat().st_size)}，"
                            + ("未提供校验和，跳过校验）" if not spec["sha256"]
                               else "SHA256 校验通过）"))
                out.append((spec, dest))
                continue
            await notes(f"本机缓存 {dest.name} 校验不符，重新下载")
            with contextlib.suppress(OSError):
                dest.unlink()
        try:
            await _tmux_download_source(spec, dest, notes)
        except Exception as e:
            await notes(f"本机下载 {spec['key']} 失败（{e}）；回退到目标机自行下载")
            return None
        out.append((spec, dest))
    return out


async def _tmux_tab_note(p: Page, s: dict, shell: dict | None, text: str) -> None:
    """把一行进度写进目标 tab。进度只给人看：写不进去也不影响安装本身。"""
    kind = (shell or {}).get("kind") or "posix"
    text = text.replace("\r", " ").replace("\n", " ")
    if kind == "powershell":
        cmd = "Write-Output " + _ps_quote(text)
    elif kind == "cmd":
        cmd = "echo " + re.sub(r"[&|<>^%]", "-", text)
    else:
        cmd = "printf '%s\\n' " + shlex.quote(text)
    try:
        await _run_one(p, s, cmd, 20, shell=shell)
    except Exception:
        return


async def _tmux_prepare_sources(p: Page, s: dict, shell: dict | None, tag: str | None,
                                timeout: int, wsl: bool) -> tuple[dict[str, str], str | None]:
    """准备好目标机的预置源码，返回 (环境变量, 需要清理的远端目录)。

    - SSH 目标：本机缓存 -> SFTP 投递到 /tmp/kc-tmux-src-*；
    - 本机 / WSL：直接把本机缓存目录交给安装器（路径按 WSL 语法转换），不复制。
    全部源码都就位时置 KC_TMUX_FORCE_OFFLINE=1：安装器里任何下载尝试都会失败，
    离线安装因此是可验证的。任何一个包拿不到就返回空，让安装器按老路自行下载。
    """
    async def notes(text: str) -> None:
        await _tmux_tab_note(p, s, shell, text)

    if wsl and (s.get("protocol") or "").lower() == "ssh":
        # SSH 到 Windows、tmux 在 WSL 里：本机缓存与目标机不在同一个文件系统，
        # 源码包没有可用的落点；让目标机按自己的网络能力下载（安装器里仍有进度）。
        await notes("目标机是 SSH 到的 Windows/WSL：本机缓存无法直接投递源码包，"
                    "改由目标机自行下载")
        return {}, None
    got = await _tmux_fetch_sources_local(notes)
    if not got:
        return {}, None
    if wsl or (s.get("protocol") or "").lower() != "ssh":
        cache = _tmux_src_cache_dir()
        src = _wsl_path(cache) if wsl else str(cache.resolve())
        await notes(f"源码包由本机缓存直接提供（{src}）；目标机不会再联网下载")
        return {"KC_TMUX_SRC_DIR": src, "KC_TMUX_FORCE_OFFLINE": "1"}, None
    remote = f"/tmp/kc-tmux-src-{uuid.uuid4().hex[:8]}"
    try:
        # 目录必须由 SFTP 的登录用户建：上传走的是这个身份，root 建的 0755 目录
        # 会直接拒绝写入。安装器以 root 读取，用户拥有的文件同样能读。
        await _exec(p, s, f"mkdir -p {shlex.quote(remote)}", 30, tag=tag)
        for i, (spec, path) in enumerate(got, 1):
            size = path.stat().st_size
            name = spec["file"]
            await notes(f"投递源码 {i}/{len(got)}：{path.name}（{_tmux_fmt_size(size)}）"
                        f" → {remote}/{name}")
            started = time.time()
            res = await _sftp_call(
                p, s, "sftpPut",
                (str(path.resolve()), f"{remote}/{name}", None, size, timeout),
                timeout, f"SFTP upload of {path.name}")
            if res.get("size") != size:
                raise RuntimeError(f"{name} 投递不完整：{res.get('size')} != {size} 字节")
            secs = max(time.time() - started, 0.001)
            await notes(f"投递完成：{name} {_tmux_fmt_size(size)}，用时 {secs:.1f}s，"
                        f"平均 {_tmux_fmt_size(int(size / secs))}/s")
    except Exception as e:
        await notes(f"源码包投递失败（{e}）；回退到目标机自行下载")
        with contextlib.suppress(Exception):
            await _exec(p, s, f"rm -rf {shlex.quote(remote)}", 20, tag=tag)
        return {}, None
    await notes(f"源码包已全部投递到 {remote}；安装器不会再访问网络")
    return {"KC_TMUX_SRC_DIR": remote, "KC_TMUX_FORCE_OFFLINE": "1"}, remote


def _tmux_install_marks(lines: list[str]) -> list[tuple[str, list[str]]]:
    """按出现顺序取出安装脚本的 KCSTAGE 标记。"""
    out: list[tuple[str, list[str]]] = []
    for raw in lines or []:
        text = ANSI.sub("", raw).strip()
        if not text.startswith("KCSTAGE|"):
            continue
        parts = text.split("|")[1:]
        if parts:
            out.append((parts[0], parts[1:]))
    return out


def _tmux_install_value(marks: list[tuple[str, list[str]]], key: str) -> list[str] | None:
    for name, rest in reversed(marks):
        if name == key:
            return rest
    return None


_TMUX_INSTALL_STAGE_LABELS = {
    "setup": "准备构建目录",
    "toolchain": "检查编译工具链",
    "libevent": f"编译 libevent {LIBEVENT_SRC_VERSION}",
    "ncurses": f"编译 ncurses {NCURSES_SRC_VERSION}",
    "tmux-src": f"编译 tmux {TMUX_SRC_VERSION}",
    "verify": "安装后版本校验",
}

_TMUX_INSTALL_STAGE_HINTS = {
    "setup": "检查 /tmp 是否可写、磁盘是否已满。",
    "toolchain": "先装编译器与 make（yum/dnf install -y gcc make，"
                 "apt-get install -y build-essential），再重试；没有工具链就无法源码编译。",
    "libevent": f"安装 libevent 开发包（yum/dnf install -y libevent-devel，"
                f"apt-get install -y libevent-dev），或确认主机能访问 {LIBEVENT_SRC_URL}。",
    "ncurses": f"安装 ncurses 开发包（yum/dnf install -y ncurses-devel，"
               f"apt-get install -y libncurses-dev），或确认主机能访问 {NCURSES_SRC_URL}。",
    "tmux-src": f"确认主机能访问 {TMUX_SRC_URL}；也可以在能联网的机器上下载 tmux "
                f"{TMUX_SRC_VERSION} 的 tar.gz，用 package_path 传离线包。",
    "verify": "编译完成但 tmux -V 仍不达标：用 `command -v tmux` 看 PATH 里先找到的是哪个，"
              "把 /usr/local/bin 放到 PATH 前面，或把 /usr/local/bin/tmux 链接到旧路径。",
}


def _tmux_version_ok(version: str | None) -> bool:
    parsed = _tmux_version_tuple(version)
    return parsed is not None and parsed >= TMUX_HOST_MIN_VERSION


def _tmux_install_summary(marks: list[tuple[str, list[str]]]) -> list[str]:
    """把阶段标记翻成几行给人看的过程摘要（成功、失败都用它）。"""
    def first(key, default=None):
        value = _tmux_install_value(marks, key)
        return value[0] if value else default

    def dep_version(name: str):
        for mark_name, rest in marks:
            if mark_name == "dver" and len(rest) >= 2 and rest[0] == name:
                return rest[1]
        return None

    versions = [rest[0] for name, rest in marks if name == "ver" and rest]
    pm, pkg, deps = first("pm"), first("pkg"), first("deps")
    libev, ncurs = first("libevent"), first("ncurses")
    levv, ncurv = dep_version("libevent"), dep_version("ncurses")
    out: list[str] = []
    if pm is not None:
        if pm == "none":
            out.append("包管理器：没有可用的包管理器")
        elif pkg == "0":
            out.append(f"包管理器（{pm}）安装 tmux：返回成功")
        else:
            seen = versions[0] if versions else "未知"
            out.append(f"包管理器（{pm}）安装 tmux：未提供 >= "
                       f"{TMUX_HOST_MIN_VERSION_TEXT}（当前 {seen}）")
    if deps is not None:
        out.append("构建依赖：安装完成" if deps == "0"
                   else "构建依赖：安装失败或部分缺失（继续用系统已有工具）")
    if libev is not None:
        out.append({"have": ("libevent：系统开发包可用"
                             + (f"（{levv}）" if levv else "")),
                    "built": (f"libevent：已从源码编译安装 "
                              f"{levv or LIBEVENT_SRC_VERSION}"),
                    "failed": "libevent：源码编译失败"}.get(libev,
                                                           f"libevent：{libev}"))
    if ncurs is not None:
        out.append({"have": ("ncurses：系统开发头文件可用"
                             + (f"（{ncurv}）" if ncurv else "")),
                    "built": (f"ncurses：已从源码编译安装 "
                              f"{ncurv or NCURSES_SRC_VERSION}"),
                    "failed": "ncurses：源码编译失败"}.get(ncurs,
                                                           f"ncurses：{ncurs}"))
    if first("tool") == "ok":
        out.append("编译工具链：可用（cc / make" +
                   ("/pkg-config）" if first("pc") == "ok" else "）"))
    tmux = first("tmux")
    if tmux is not None:
        final = versions[-1] if versions else TMUX_SRC_VERSION
        out.append(f"tmux：已从源码编译安装 {final}" if tmux == "built"
                   else f"tmux：{tmux}")
    # 旧 tmux 清理：done 是汇总，skipped 说明哪个 server 因为安装器自身在里面
    # 而被安全跳过，failed 说明清理失败但安装照常继续。
    for name, rest in marks:
        if name != "reap" or not rest:
            continue
        if rest[0] == "done":
            try:
                servers, clients, sockets = (int(rest[i]) for i in (1, 2, 3))
            except (IndexError, ValueError):
                servers = clients = sockets = 0
            if servers or clients or sockets:
                out.append(f"旧 tmux 清理：终止 {servers} 个旧 server、"
                           f"{clients} 个旧 client，删除 {sockets} 个残留 socket")
            else:
                out.append("旧 tmux 清理：没有发现需要清理的 tmux 进程或残留 socket")
        elif rest[0] == "skipped" and len(rest) > 1:
            out.append(f"旧 tmux 清理：安装器自身运行在 tmux server {rest[1]} 里，"
                       "已安全跳过该会话（升级后请在该会话执行 tmux kill-server 再重开）")
        elif rest[0] == "failed":
            reason = rest[1] if len(rest) > 1 else "未知原因"
            out.append(f"旧 tmux 清理失败：{reason}（已降级为警告，安装继续）")
    return out


def _tmux_install_failure(marks: list[tuple[str, list[str]]], rc: int,
                          version: str | None, body: list[str]) -> str:
    """失败时说清楚卡在哪一层、缺什么、下一步做什么——不是把日志原样甩出去。"""
    result = _tmux_install_value(marks, "result") or []
    stage = ""
    if len(result) > 1 and result[0] == "failed":
        stage = result[1]
    elif not _tmux_version_ok(version):
        # 脚本没报失败、可重新探测到的版本不达标：卡点就是最终校验。
        stage = "verify"
    label = _TMUX_INSTALL_STAGE_LABELS.get(stage, "安装流程")
    lines = [f"tmux 安装失败：卡在「{label}」（exit={rc}）。"]
    summary = _tmux_install_summary(marks)
    if summary:
        lines.append("已完成的分层：")
        lines.extend("  " + item for item in summary)
    tail = []
    for raw in body or []:
        text = ANSI.sub("", raw).strip()
        if text and not text.startswith("KCSTAGE|"):
            tail.append(text)
    if tail:
        lines.append("安装日志最后几行：")
        lines.extend("  " + item for item in tail[-8:])
    lines.append(f"安装后 tmux -V：{version or '不可用'}"
                 f"（要求 >= {TMUX_HOST_MIN_VERSION_TEXT}）。")
    hint = _TMUX_INSTALL_STAGE_HINTS.get(stage)
    if hint:
        lines.append(f"下一步：{hint}")
    return "\n".join(lines)


# install_tmux 成功后给人看的阶段摘要，按 tab 暂存；_install_tmux_now 读取后拼进结果。
_TMUX_INSTALL_SUMMARY: dict[str, list[str]] = {}


async def _install_tmux_apply(p: Page, s: dict, shell: dict, tag: str | None,
                              temp: bool, package_path: str | None,
                              package_url: str | None, timeout: int) -> str:
    """真正的安装/升级步骤，返回重新探测到的新版本号；失败抛异常（消息即原因）。

    默认路径把分层安装器（包管理器 → 构建依赖 → libevent → ncurses → 源码编译 tmux）
    整段投递到目标机执行；`package_path` / `package_url` 仍然只装离线包。
    无论走哪条路，最后都以“重新探测到的 tmux 版本 >= 3.0”为唯一验收标准。

    所有路径都先清理旧 tmux：默认路径由安装器的阶段 0 完成，离线包路径先用
    REAP_ONLY 模式跑同一段清理，再执行装包命令——清理一律在二进制被替换之前。
    清理失败只在摘要里降级为警告，不影响安装本身。

    与 `_install_tmux_now` 分开：门控询问确认后要在同一个 tab 里先安装、再回到
    `_tmux_enter_mode` 继续承载，不能再触发一次 `_tmux_after_connect`。"""
    skind = shell.get("kind") or "posix"
    _TMUX_INSTALL_SUMMARY.pop(s["id"], None)
    in_wsl = await _tmux_needs_wsl(p, s, skind)
    if in_wsl:
        return await _install_tmux_nosudo(p, s, skind, package_path, package_url,
                                          timeout, where="WSL", wsl=True, shell=shell)
    if skind == "fish":
        # fish 标签不能用 _exec(sudo=True)。走与 WSL 相同的 NOPASSWD 路径：
        # 脚本经 sh -c 执行，tmux 自己也支持 fish 作为控制 pane shell。
        return await _install_tmux_nosudo(p, s, skind, package_path, package_url,
                                          timeout, where="当前 fish shell", shell=shell)
    cleanup: list[str] = []
    reap_bad: list[str] = []
    remote_src: str | None = None
    inst_local: Path | None = None
    inst_remote: str | None = None
    try:
        async with _tab_lock(s, shared=True):
            if package_path:
                src = Path(package_path)
                if not src.is_file():
                    raise ValueError(f"package_path is not a file: {package_path}")
                suffix = "".join(src.suffixes) or ".bin"
                remote = f"/tmp/.kc-tmux-{uuid.uuid4().hex[:8]}{suffix}"
                if (s.get("protocol") or "").lower() == "ssh":
                    size = src.stat().st_size
                    got = await _sftp_call(
                        p, s, "sftpPut", (str(src.resolve()), remote, None, size, timeout),
                        timeout, "uploading the tmux package")
                    if got.get("size") != size:
                        raise RuntimeError("安装包上传不完整；没有执行安装。")
                else:
                    remote = str(src.resolve())
                cleanup.append(remote)
                # 离线包同样会替换 src 二进制：先把安装器落盘，用 REAP_ONLY 模式
                # 跑一遍旧 tmux 清理，再执行装包命令（同一条 root 命令里，顺序固定）。
                # 清理脚本投递不了只降级为警告，不能反过来阻断安装。
                pkg = _tmux_package_install_cmd(remote)
                try:
                    run_path, inst_local, inst_remote = await _tmux_stage_installer_target(
                        p, s, skind, timeout, wsl=False)
                except Exception as e:
                    reap_bad = [_tmux_reap_failed_mark(e)]
                    install = pkg
                else:
                    install = _tmux_reap_then(pkg, run_path)
                run_timeout = int(timeout)
            elif package_url:
                suffix = re.sub(r"[^A-Za-z0-9.]+", "", Path(package_url).suffix) or ".bin"
                remote = f"/tmp/.kc-tmux-{uuid.uuid4().hex[:8]}{suffix}"
                got = await _exec(p, s, f"curl -fsSL -o {shlex.quote(remote)} "
                                        f"{shlex.quote(package_url)}", timeout, tag=tag)
                if got["status"] != "done" or got["rc"] != 0:
                    raise RuntimeError("下载安装包失败："
                                       + (" / ".join(got["body"][-2:]) or "no output"))
                cleanup.append(remote)
                pkg = _tmux_package_install_cmd(remote)
                try:
                    run_path, inst_local, inst_remote = await _tmux_stage_installer_target(
                        p, s, skind, timeout, wsl=False)
                except Exception as e:
                    reap_bad = [_tmux_reap_failed_mark(e)]
                    install = pkg
                else:
                    install = _tmux_reap_then(pkg, run_path)
                run_timeout = int(timeout)
            else:
                # 源码包先在本机下载缓存，再经 SFTP 投递；目标机因此可以完全离线。
                env, remote_src = await _tmux_prepare_sources(
                    p, s, shell, tag, timeout, wsl=False)
                env = {**_tmux_forward_env(), **env}
                # 安装器本身也落盘执行：SSH 目标走 SFTP，本机 tab 用本机临时文件。
                run_path, inst_local, inst_remote = await _tmux_stage_installer_target(
                    p, s, skind, timeout, wsl=False)
                install = _tmux_installer_run_cmd(run_path, env)
                # 源码编译（可能连 libevent / ncurses 一起）比装包慢得多，给足时间。
                run_timeout = max(int(timeout), TMUX_SRC_BUILD_TIMEOUT)
            try:
                out = await _exec(p, s, install, run_timeout, sudo=True, tag=tag)
            except SudoRefused as e:
                raise RuntimeError(
                    f"安装需要 sudo，但无法用 Termius 保存的密码授权：{e}。"
                    "没有安装；请让用户配置 NOPASSWD 或人工执行安装。") from e
        marks = _tmux_install_marks(reap_bad + out["body"])
        if out["status"] != "done":
            tail = " / ".join(out["body"][-5:]) or "(no output)"
            raise RuntimeError(
                f"tmux 安装脚本没有正常结束（status={out['status']}，"
                f"已等待 {run_timeout} 秒）。构建可能仍在 tab 里进行，请查看 tab 输出。"
                f"最后几行：{tail}")
        probe = await _tmux_plain_run(p, s, shell, _tmux_probe_script(),
                                      TMUX_PROBE_TIMEOUT)
        info = _tmux_parse_probe(probe["body"])
        version = info["version"] if info else None
        # 脚本自己说成功不算数：只有重新探测到的真实版本 >= 门控版本才算装好。
        if not _tmux_version_ok(version):
            if marks:
                raise RuntimeError(_tmux_install_failure(marks, out["rc"], version,
                                                         out["body"]))
            tail = " / ".join(out["body"][-3:]) or "no output"
            raise RuntimeError(
                f"安装包执行完成，但重新探测到的 tmux 是 {version or '不可用'}"
                f"（要求 >= {TMUX_HOST_MIN_VERSION_TEXT}）；没有把它当成已安装。"
                f"安装输出：{tail}")
        _TMUX_INSTALL_SUMMARY[s["id"]] = _tmux_install_summary(marks)
        return version
    finally:
        if remote_src:
            with contextlib.suppress(Exception):
                # 目录和文件都是 SFTP 登录用户的，无需（也不应该）再触发一次 sudo。
                await _exec(p, s, f"rm -rf {shlex.quote(remote_src)}", 20, tag=tag)
        if inst_local is not None:
            with contextlib.suppress(OSError):
                inst_local.unlink(missing_ok=True)
        if inst_remote:
            with contextlib.suppress(Exception):
                await _sftp_call(p, s, "sftpUnlink", (inst_remote, 30), 30,
                                 "removing the tmux installer")
        for path in cleanup:
            with contextlib.suppress(Exception):
                await _exec(p, s, f"rm -f {shlex.quote(path)}", 20, tag=tag)


async def _install_tmux_now(p: Page, s: dict, shell: dict, tag: str | None,
                            temp: bool, package_path: str | None,
                            package_url: str | None, timeout: int) -> str:
    """install_tmux 工具的结果文案：安装后接着承载，并说明承载结果。"""
    ver = await _install_tmux_apply(p, s, shell, tag, temp, package_path,
                                    package_url, timeout)
    summary = _TMUX_INSTALL_SUMMARY.get(s["id"]) or []
    detail = ""
    if summary:
        detail = "\n分层过程：\n" + "\n".join("  " + item for item in summary)
    # 探测出来的版本本身带着 `tmux ` 前缀（`tmux_3.8a` → `tmux 3.8a`），别再拼一次。
    shown = ver if str(ver).lower().startswith("tmux") else f"tmux {ver}"
    if temp:
        return f"[{s['name']}] {shown} 安装完成；临时 tab 随后关闭。{detail}"
    attach = await _tmux_after_connect(p, s, tag, temp=temp)
    note = _tmux_note(attach)
    return f"[{s['name']}] {shown} 安装完成，重新探测成功。{note}{detail}"


async def _install_tmux_nosudo(p: Page, s: dict, skind: str, package_path: str | None,
                               package_url: str | None, timeout: int,
                               where: str, wsl: bool = False,
                               shell: dict | None = None) -> str:
    """没有 Termius sudo 预授权的目标（WSL、fish 标签）：要求 sudo 免密。
    Windows 只装进 WSL，不装原生 tmux。

    `wsl` 说的是「要装的东西在 WSL 里」，而不是「tab 是 PowerShell」：SSH 到 Windows
    时 Termius 的默认 shell 是 Git Bash，它是 POSIX，可 tmux 仍然只能装进 WSL。"""
    in_wsl = wsl or skind in ("powershell", "cmd")
    inst_local: Path | None = None
    inst_remote: str | None = None
    reap_bad: list[str] = []

    async def stage_reap(pkg: str) -> str:
        # 清理脚本投递不了只降级为警告：装包本身仍然要能继续。
        nonlocal inst_local, inst_remote
        try:
            run_path, inst_local, inst_remote = await _tmux_stage_installer_target(
                p, s, skind, timeout, wsl=in_wsl)
        except Exception as e:
            reap_bad.append(_tmux_reap_failed_mark(e))
            return pkg
        return _tmux_reap_then(pkg, run_path)

    if package_path:
        src = Path(package_path)
        if not src.is_file():
            raise ValueError(f"package_path is not a file: {package_path}")
        path = _wsl_path(src) if in_wsl else str(src.resolve())
        install = await stage_reap(_tmux_package_install_cmd(path))
    elif package_url:
        suffix = re.sub(r"[^A-Za-z0-9.]+", "", Path(package_url).suffix) or ".bin"
        remote = f"/tmp/.kc-tmux-{uuid.uuid4().hex[:8]}{suffix}"
        install = await stage_reap(
            f"curl -fsSL -o {shlex.quote(remote)} "
            f"{shlex.quote(package_url)} && "
            + _tmux_package_install_cmd(remote))
    else:
        env, _ = await _tmux_prepare_sources(p, s, shell, None, timeout, wsl=in_wsl)
        env = {**_tmux_forward_env(), **env}
        run_path, inst_local, inst_remote = await _tmux_stage_installer_target(
            p, s, skind, timeout, wsl=in_wsl)
        install = _tmux_installer_run_cmd(run_path, env)
        timeout = max(int(timeout), TMUX_SRC_BUILD_TIMEOUT)
    # 安装步骤统一以 root 运行（要求 NOPASSWD）；否则脚本内部再 sudo
    # 会在这里非交互地卡住。
    script = ("sudo -n true || { echo KCSUDOFAIL; exit 1; }; "
              "sudo -n -- sh -c " + shlex.quote(install))
    try:
        out = await _tmux_install_script(p, s, skind, script, timeout, wsl=in_wsl)
    finally:
        if inst_local is not None:
            with contextlib.suppress(OSError):
                inst_local.unlink(missing_ok=True)
        if inst_remote:
            with contextlib.suppress(Exception):
                await _sftp_call(p, s, "sftpUnlink", (inst_remote, 30), 30,
                                 "removing the tmux installer")
    body = "\n".join(out["body"])
    if "KCSUDOFAIL" in body:
        raise RuntimeError(f"{where} 里的 sudo 需要密码，安装器无法非交互运行；"
                           "没有安装。请配置 NOPASSWD 后重试。")
    marks = _tmux_install_marks(reap_bad + out["body"])
    if out["status"] != "done":
        raise RuntimeError(
            f"{where} 里 tmux 安装脚本没有正常结束（status={out['status']}，"
            f"已等待 {timeout} 秒）。构建可能仍在进行，请查看 tab 输出。最后几行："
            + (" / ".join(out["body"][-5:]) or "no output"))
    probe = await _tmux_plain_run(p, s,
                                  {"kind": skind, "family": skind,
                                   "version": "local", "tmux_wsl": in_wsl},
                                  _tmux_probe_script(), TMUX_PROBE_TIMEOUT)
    info = _tmux_parse_probe(probe["body"])
    version = info["version"] if info else None
    if not _tmux_version_ok(version):
        if marks:
            raise RuntimeError(_tmux_install_failure(marks, out["rc"], version,
                                                     out["body"]))
        raise RuntimeError(
            f"{where} 里安装命令结束，但重新探测到的 tmux 是 "
            f"{version or '不可用'}（要求 >= {TMUX_HOST_MIN_VERSION_TEXT}）。"
            + (" 安装输出：" + " / ".join(out["body"][-3:]) if out["body"] else ""))
    _TMUX_INSTALL_SUMMARY[s["id"]] = _tmux_install_summary(marks)
    return version


if __name__ == "__main__":
    mcp.run()
