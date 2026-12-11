"""tmux 承载层：探测分支、控制窗安全切换、pane 分配/回收、只认 marker 的完成判据。

真实的 2×2 / 第 5 个窗口 / 切窗后不误投 / 复用不泄漏由 tests/tmux_live.py 用真 tmux
验证；这里用纯函数和假 Page 把每条安全规则钉住。
"""
import asyncio
import re

import pytest

import server
from conftest import FakeBridge, FakeTerm, run

TAB = "aaaa1111-0000-0000-0000-0000000000aa"
TAG = "tmux-unit"


def tmux_state(index=1, prefix="C-b"):
    return {"session": "agent", "owner": "cc/" + TAG, "prefix": prefix,
            "control_name": "control", "control_window": "@0",
            "control_index": index, "version": "tmux 3.3a", "tag": TAG}


# ---- 探测 -------------------------------------------------------------------

@pytest.mark.parametrize("line,version,inside", [
    ("KCTMUX v=tmux_3.3a|in=", "tmux 3.3a", False),
    ("KCTMUX v=tmux_3.3a|in=1", "tmux 3.3a", True),
    ("KCTMUX v=none|in=", None, False),
])
def test_the_probe_line_reports_version_and_whether_it_is_inside_tmux(
        line, version, inside):
    info = server._tmux_parse_probe([line])
    assert info == {"version": version, "inside": inside}


def test_a_probe_without_the_marker_is_not_an_answer():
    assert server._tmux_parse_probe(["tmux 3.3a", "bash: tmux: not found"]) is None


def test_the_probe_script_is_one_line_and_does_not_depend_on_double_quotes():
    script = server._tmux_probe_script()
    assert "\n" not in script and '"' not in script
    assert "KCTMUX v=%s|in=%s" in script and "${TMUX:+1}" in script


def test_windows_goes_through_wsl_and_never_probes_native_tmux():
    script = server._tmux_probe_script()
    ps = server._tmux_host_cmd("powershell", script)
    cmd = server._tmux_host_cmd("cmd", script)
    assert ps.startswith("wsl.exe -e sh -c ") and cmd.startswith("wsl.exe -e sh -c ")
    assert server._tmux_host_cmd("posix", script) == script
    assert server._tmux_host_cmd("fish", script).startswith("sh -c ")


@pytest.mark.parametrize("key,raw", [("C-b", b"\x02"), ("C-a", b"\x01"),
                                     ("C-Space", b"\x00"), ("C-[", b"\x1b")])
def test_the_prefix_is_read_and_turned_into_bytes(key, raw):
    assert server._tmux_key_bytes(key) == raw


def test_an_unknown_prefix_is_refused_instead_of_assumed():
    assert server._tmux_parse_prefix(["prefix C-b"]) == "C-b"
    assert server._tmux_parse_prefix(["nothing here"]) is None
    assert server._tmux_key_bytes("S-Tab") is None


# ---- 控制窗切换：确认失败就报错，绝不盲打 -----------------------------------

class SwitchPage:
    """只模拟 client 所在窗口和键入通道。obey=False 时 tmux 不理会切换。"""

    def __init__(self, active="task", obey=True):
        self.active = active
        self.obey = obey
        self.windows = 1
        self.typed: list[str] = []
        self._prefix = False
        self._command = False
        self._buf = ""
        self.was_switched = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def _screen(self):
        lines = ["task output", "│ border │"]
        lines.append(f"{server.TMUX_STATUS_SENTINEL}>>KC:{self.active}<<")
        return {"lines": lines, "prompt_row": 0, "prompt_line": "me@box $",
                "before_cursor": "me@box $ ", "cursor_row": 0, "cols": 80}

    async def call(self, fn, *args):
        if fn == "read":
            return self._screen()
        if fn != "input":
            raise RuntimeError(f"unexpected bridge call {fn}")
        data = args[1]
        self.typed.append(data)
        if data == "\x02" or data == b"\x02":
            self._prefix = True
            return True
        if self._prefix:
            self._prefix = False
            if data == ":":
                self._command = True
            elif self.obey and str(data).isdigit():
                self.active = server.TMUX_CONTROL_NAME
                self.was_switched = True
            return True
        if self._command:
            if data == "\r":
                self._command = False
                if self.obey and "select-window" in self._buf:
                    self.active = server.TMUX_CONTROL_NAME
                    self.was_switched = True
                self._buf = ""
            else:
                self._buf += data
            return True
        return True


def test_switching_back_to_the_control_window_is_confirmed(monkeypatch, lockdir):
    page = SwitchPage(active="task", obey=True)
    s = {"id": TAB, "name": "itest"}
    run(server._tmux_enter_control(page, s, tmux_state()))
    assert page.active == server.TMUX_CONTROL_NAME
    # 只发了 prefix + 序号，没有把任何命令打进任务窗
    assert page.typed[0] == b"\x02" and page.typed[1] == "1"
    assert all("echo" not in str(x) for x in page.typed)


def test_an_unconfirmed_switch_raises_and_types_no_command(monkeypatch, lockdir):
    page = SwitchPage(active="task", obey=False)
    s = {"id": TAB, "name": "itest"}

    async def _bomb(*a, **kw):
        raise AssertionError("a command was typed after the switch failed")
    monkeypatch.setattr(server, "_run_locked", _bomb)

    with pytest.raises(RuntimeError, match="无法确认"):
        run(server._tmux_control_locked(page, s, tmux_state(), "echo SHOULD_NOT_RUN"))
    assert all("SHOULD_NOT_RUN" not in str(x) for x in page.typed)
    # 回退通道也只发了 tmux 命令行内容（prefix + ':' + select-window），不是 shell 命令
    assert "select-window" in "".join(str(x) for x in page.typed)


def test_a_tmux_tab_is_accepted_even_when_the_user_is_on_a_task_window(monkeypatch, lockdir):
    server._write_tmux(TAB, tmux_state())
    s = {"id": TAB, "name": "itest"}
    data = {"lines": ["│ border │",
                      f"{server.TMUX_STATUS_SENTINEL}>>KC:task<<"],
            "prompt_row": 0, "prompt_line": "│ border │",
            "before_cursor": "", "cursor_row": 0, "cols": 80}
    # 提示符认不出来（坑 B），但 tmux 状态栏在，就算可接命令
    assert server._at_prompt(data) is False
    assert server._tab_accepts_input(s, data) is True


# ---- pane 规划：顺序、4 个上限、第 5 个开新窗口 ------------------------------

def win(wid, index, name, kind):
    return {"id": wid, "index": str(index), "name": name, "kind": kind}


def pane(wid, pid, left=0, top=0, state="busy", cmd="bash", mode="0", since=1.0):
    return {"window": wid, "id": pid, "index": "1", "cmd": cmd, "mode": mode,
            "state": state, "since": since, "task": "", "left": left, "top": top,
            "width": 80, "height": 40}


CONTROL = win("@0", 1, "control", "control")
TASK = win("@1", 2, "task", "task")


def test_the_first_task_splits_left_and_right():
    plan = server._tmux_plan_pane([CONTROL, TASK],
                                  [pane("@0", "%0", state="control"),
                                   pane("@1", "%1")])
    assert plan == {"action": "split", "window": "@1", "target": "%1", "dir": "-h"}


def test_the_second_task_splits_the_right_pane_down():
    panes = [pane("@0", "%0", state="control"),
             pane("@1", "%1", left=0), pane("@1", "%2", left=81)]
    plan = server._tmux_plan_pane([CONTROL, TASK], panes)
    assert plan["action"] == "split" and plan["dir"] == "-v"
    assert plan["target"] == "%2"                 # 右侧那一格


def test_the_third_task_splits_the_left_pane_down():
    panes = [pane("@0", "%0", state="control"),
             pane("@1", "%1", left=0), pane("@1", "%2", left=81, top=0),
             pane("@1", "%3", left=81, top=41)]
    plan = server._tmux_plan_pane([CONTROL, TASK], panes)
    assert plan["action"] == "split" and plan["dir"] == "-v"
    assert plan["target"] == "%1"                 # 左侧那一格


def test_the_four_pane_limit_opens_a_new_window_for_the_fifth():
    panes = [pane("@0", "%0", state="control")] + [
        pane("@1", f"%{i}", left=(i - 1) % 2 * 81, top=(i - 1) // 2 * 41)
        for i in range(1, 5)]
    plan = server._tmux_plan_pane([CONTROL, TASK], panes)
    assert plan == {"action": "new-window"}


def test_an_idle_pane_is_reused_before_splitting():
    panes = [pane("@0", "%0", state="control"),
             pane("@1", "%1"), pane("@1", "%2", state="idle", since=5)]
    plan = server._tmux_plan_pane([CONTROL, TASK], panes)
    assert plan == {"action": "reuse", "pane": "%2", "window": "@1"}


def test_a_pane_a_human_opened_is_never_used_or_split_into():
    panes = [pane("@0", "%0", state="control"),
             pane("@1", "%1", state="")]          # 没有 @agent_state：不是我们的
    assert server._tmux_plan_pane([CONTROL, TASK], panes) == {"action": "new-window"}


def test_a_pane_running_a_program_or_in_copy_mode_is_not_idle():
    panes = [pane("@0", "%0", state="control"),
             pane("@1", "%1", state="idle", cmd="vim"),
             pane("@1", "%2", state="idle", mode="1")]
    # 这两个 pane 不能复用；但同窗口还能拆（拆本身不会往 pane 里键入）
    assert server._tmux_plan_pane([CONTROL, TASK], panes) == {
        "action": "split", "window": "@1", "target": "%2", "dir": "-v"}


# ---- 回收器 -----------------------------------------------------------------

def test_reclaim_kills_only_panes_past_their_idle_ttl():
    panes = [pane("@0", "%0", state="control"),
             pane("@1", "%1", state="idle", since=900),      # 100s 前
             pane("@1", "%2", state="idle", since=990),      # 10s 前
             pane("@1", "%3", state="busy", since=0)]
    assert server._tmux_reclaim_plan([CONTROL, TASK], panes, now=1000, ttl=60) == ["%1"]


def test_reclaim_never_touches_busy_or_copy_mode_panes_even_when_old():
    panes = [pane("@0", "%0", state="control"),
             pane("@1", "%1", state="busy", since=1),
             pane("@1", "%2", state="idle", mode="1", since=1)]
    assert server._tmux_reclaim_plan([CONTROL, TASK], panes, now=1000, ttl=60) == []


def test_reclaim_removes_the_surplus_idle_panes_above_four_per_window():
    panes = [pane("@0", "%0", state="control")] + [
        pane("@1", f"%{i}", state="idle", since=i) for i in range(1, 7)]
    killed = server._tmux_reclaim_plan([CONTROL, TASK], panes, now=1000, ttl=10 ** 9)
    assert killed == ["%1", "%2"]          # 6 个里多出的 2 个，最旧的先回收


def test_a_foreign_pane_is_never_reclaimed():
    panes = [pane("@0", "%0", state="control"),
             pane("@1", "%1", state="", since=1)]
    assert server._tmux_reclaim_plan([CONTROL, TASK], panes, now=1000, ttl=0) == []


# ---- 完成判据只认 marker，不认提示符 ----------------------------------------

def test_extraction_needs_only_the_end_marker_not_a_prompt():
    lines = ["│─ border ─│", "KCS-kcrc-abc", "hello", "kcrc-abc=0", "│─ border ─│"]
    got = server._tmux_extract(lines, "KCS-kcrc-abc", server._rc_re("kcrc-abc"))
    assert got == (["hello"], 0)


def test_extraction_returns_none_while_the_marker_is_absent():
    lines = ["│─ border ─│", "still working", "│─ border ─│"]
    assert server._tmux_extract(lines, "KCS-kcrc-abc",
                                server._rc_re("kcrc-abc")) is None


class BorderTerm(FakeTerm):
    """命令跑完后只画边框和 marker，不再出现提示符：tmux 分屏后的真实观感。"""

    def _finish(self, mark, rc):
        if mark:
            self.lines += ["", f"{mark}={rc}"]
        self.lines.append("│ " + "─" * 20 + " │")


def test_run_locked_marker_only_finishes_without_a_prompt(monkeypatch, lockdir):
    term = BorderTerm(TAB, prompt="me@box %")
    bridge = FakeBridge([term])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    term.outputs["echo hi"] = ["hi"]
    mark = server._rc_mark()
    status, last, _ = run(server._run_locked(
        bridge, {"id": TAB, "name": "itest", "connected": True},
        server._with_rc_posix("echo hi", mark), 2,
        rc_re=server._rc_re(mark), marker_only=True))
    assert status == "done"
    assert any(line.strip() == f"{mark}=0" for line in last)


def test_without_marker_only_the_same_screen_times_out(monkeypatch, lockdir):
    term = BorderTerm(TAB, prompt="me@box %")
    bridge = FakeBridge([term])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    term.outputs["echo hi"] = ["hi"]
    mark = server._rc_mark()
    status, _, _ = run(server._run_locked(
        bridge, {"id": TAB, "name": "itest", "connected": True},
        server._with_rc_posix("echo hi", mark), 1,
        rc_re=server._rc_re(mark), marker_only=False))
    assert status == "timeout"


# ---- 离线安装命令 -----------------------------------------------------------

@pytest.mark.parametrize("path,needle", [
    ("/tmp/tmux.deb", "apt-get install -y"),
    ("/tmp/tmux.rpm", "rpm -Uvh"),
    ("/tmp/tmux.tar.gz", "tar xzf"),
])
def test_offline_package_install_commands_are_chosen_by_suffix(path, needle):
    assert needle in server._tmux_package_install_cmd(path)


def test_tmux_note_tells_the_agent_plain_mode_is_still_usable():
    note = server._tmux_note({"enabled": True, "version": None, "state": None,
                              "note": "该主机没有 tmux"})
    assert "没有 tmux" in note and "plain" not in note
    note = server._tmux_note({"enabled": True, "version": None, "state": None,
                              "error": "探测失败"})
    assert "plain 模式继续" in note


# ---- 只读快路径 / 自适应轮询 / 批量轮询 ------------------------------------

class ControlPage:
    """控制窗的假屏：read 返回稳定提示符，input 到 Enter 时把开始/结束标记画上去。
    `change_on_read` 让第 N 次 read 返回另一块画面，用来验证写路径的 SETTLE 检查。"""

    def __init__(self, lines=None, prompt_line="me@box $", before="me@box $ ",
                 status=True, active="control", change_on_read=None):
        self.lines = list(lines or ["old output"])
        self.prompt_line = prompt_line
        self.before = before
        self.status = status
        self.active = active
        self.change_on_read = change_on_read or {}
        self.typed = []
        self.reads = 0
        self._buf = ""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def _screen(self):
        lines = list(self.lines)
        if self.status:
            lines.append(f"{server.TMUX_STATUS_SENTINEL}>>KC:{self.active}<<")
        return {"lines": lines, "prompt_row": 0, "prompt_line": self.prompt_line,
                "before_cursor": self.before, "cursor_row": 0, "cols": 120}

    async def call(self, fn, *args):
        if fn == "read":
            self.reads += 1
            if self.reads in self.change_on_read:
                self.lines = list(self.change_on_read[self.reads])
            return self._screen()
        if fn != "input":
            raise RuntimeError(f"unexpected bridge call {fn}")
        data = args[1]
        self.typed.append(data)
        if isinstance(data, bytes):
            return True
        if data == server.TMUX_CLEAR_INPUT:
            # 行编辑键只清输入行；没有提示符（有程序在跑）时清不出提示符。
            self._buf = ""
            if self.prompt_line.startswith("me@box $"):
                self.prompt_line, self.before = "me@box $", "me@box $ "
            return True
        self._buf += data
        while "\r" in self._buf:
            buf, self._buf = self._buf.split("\r", 1)
            m = re.search(r"KCS-(kcrc-[0-9a-f]+)", buf)
            if m:
                mark = m.group(1)
                self.lines += [f"KCS-{mark}", "control output", f"{mark}=0"]
        return True


def record_sleeps(monkeypatch):
    sleeps = []
    real = asyncio.sleep

    async def fake(delay, *a, **kw):
        sleeps.append(delay)
        await real(0)

    monkeypatch.setattr(server.asyncio, "sleep", fake)
    return sleeps


def test_a_readonly_control_command_does_not_pay_the_settle_wait(monkeypatch, lockdir):
    page = ControlPage()
    sleeps = record_sleeps(monkeypatch)
    out = run(server._tmux_control_locked(
        page, {"id": TAB, "name": "itest"}, tmux_state(), "tmux list-windows",
        readonly=True))
    assert out["status"] == "done" and out["rc"] == 0
    # 只读路径：进入控制窗一次 read + 第一次轮询一次 read，没有 SETTLE 双读。
    assert page.reads == 2
    assert all(d < server.SETTLE for d in sleeps)
    assert server.SETTLE not in sleeps
    assert sleeps == [server.TMUX_POLL_FAST]


def test_a_control_command_types_the_body_and_the_enter_in_one_input(monkeypatch, lockdir):
    page = ControlPage()
    record_sleeps(monkeypatch)
    out = run(server._tmux_control_locked(
        page, {"id": TAB, "name": "itest"}, tmux_state(), "tmux list-windows",
        readonly=True))
    assert out["status"] == "done"
    # 正文与回车同一次 input：中间没有可被外部 select-window 插进来的空档。
    assert len(page.typed) == 1
    assert "KCS-" in page.typed[0] and page.typed[0].endswith("\r")


def test_a_half_typed_command_on_the_control_line_is_cleared(monkeypatch, lockdir):
    page = ControlPage(prompt_line="me@box $ tmux list-",
                       before="me@box $ tmux list-")
    record_sleeps(monkeypatch)
    monkeypatch.setattr(server, "TMUX_PROMPT_WAIT", 0.01)
    out = run(server._tmux_control_locked(
        page, {"id": TAB, "name": "itest"}, tmux_state(), "tmux list-windows",
        readonly=True))
    assert out["status"] == "done"
    assert page.typed[0] == server.TMUX_CLEAR_INPUT
    assert any("KCS-" in str(x) and str(x).endswith("\r") for x in page.typed[1:])


def test_a_write_control_command_still_does_the_settle_stability_check(monkeypatch, lockdir):
    page = ControlPage()
    sleeps = record_sleeps(monkeypatch)
    out = run(server._tmux_control_locked(
        page, {"id": TAB, "name": "itest"}, tmux_state(),
        "tmux set-option -p -t %3 @agent_state idle"))
    assert out["status"] == "done"
    assert sleeps[0] == server.SETTLE
    assert page.reads == 3                 # 进入控制窗 + SETTLE 前 + SETTLE 后


def test_a_write_control_command_still_refuses_a_moving_screen(monkeypatch, lockdir):
    page = ControlPage(change_on_read={2: ["something changed"]})
    sleeps = record_sleeps(monkeypatch)
    with pytest.raises(RuntimeError, match="画面仍在变化"):
        run(server._tmux_control_locked(
            page, {"id": TAB, "name": "itest"}, tmux_state(),
            "tmux set-option -p -t %3 @agent_state idle"))
    assert server.SETTLE in sleeps
    assert all("KCS-" not in str(x) for x in page.typed)


def test_a_control_command_is_refused_when_the_control_pane_is_not_at_a_prompt(
        monkeypatch, lockdir):
    page = ControlPage(prompt_line="", before="")
    record_sleeps(monkeypatch)
    monkeypatch.setattr(server, "TMUX_PROMPT_WAIT", 0.01)
    for readonly in (True, False):
        with pytest.raises(RuntimeError, match="不在 shell 提示符"):
            run(server._tmux_control_locked(
                page, {"id": TAB, "name": "itest"}, tmux_state(),
                "tmux list-windows", readonly=readonly))
    # 只试行编辑键（清不掉说明真有程序占着），命令正文一个字都没发。
    assert page.typed == [server.TMUX_CLEAR_INPUT] * 2
    assert all("KCS-" not in str(x) for x in page.typed)


def test_a_control_command_is_refused_when_the_tab_left_tmux(monkeypatch, lockdir):
    page = ControlPage(status=False, active=None)
    record_sleeps(monkeypatch)
    with pytest.raises(RuntimeError, match="不在 tmux 界面"):
        run(server._tmux_control_locked(
            page, {"id": TAB, "name": "itest"}, tmux_state(),
            "tmux list-windows", readonly=True))
    assert page.typed == []


def test_a_readonly_command_still_confirms_the_active_window(monkeypatch, lockdir):
    page = ControlPage(active="task")
    record_sleeps(monkeypatch)
    monkeypatch.setattr(server, "TMUX_SWITCH_WAIT", 0.01)
    with pytest.raises(RuntimeError, match="无法确认"):
        run(server._tmux_control_locked(
            page, {"id": TAB, "name": "itest"}, tmux_state(),
            "tmux list-windows", readonly=True))
    assert all("list-windows" not in str(x) for x in page.typed)


def test_the_batch_poll_script_asks_once_per_pane_and_marks_only_the_end_marker():
    waiters = [server._TmuxPaneWaiter("%3", "KCS-kcrc-aaaa", "kcrc-aaaa", None),
               server._TmuxPaneWaiter("%4", "KCS-kcrc-bbbb", "kcrc-bbbb", None)]
    script = server._tmux_poll_script(waiters)
    assert script.count("tmux capture-pane") == 2
    assert "%3" in script and "%4" in script
    assert "KCS-kcrc-aaaa" in script and "KCS-kcrc-bbbb" in script
    assert "KCP|" in script
    assert server._tmux_parse_poll(
        ["noise", "KCP|%3|done", "KCP|%4|running"]) == {"%3"}


def test_the_hint_poll_reads_every_pane_with_one_list_panes():
    script = server._tmux_poll_hint_script({"session": "agent"})
    assert script.count("list-panes") == 1 and "capture-pane" not in script
    assert server._tmux_parse_hint(["%3|1", "%4|", "%5|1"],
                                   {"%3", "%4"}) == {"%3"}


def test_the_task_wrapper_sets_the_done_hint_after_the_rc_marker():
    start, wrapped = server._tmux_wrap("echo hi", "kcrc-abcdef12")
    assert start in wrapped
    assert wrapped.index("kcrc-abcdef12=") < wrapped.index("@agent_done 1")


def test_the_batch_finish_parser_distributes_bodies_and_marks_fallbacks():
    parsed = server._tmux_parse_finish([
        "KCBF-abcd1234|%3|0", "hello", "KCEF-abcd1234|%3",
        "KCBF-abcd1234|%4|!", "KCEF-abcd1234|%4",
    ], "abcd1234")
    assert parsed["%3"] == (["hello"], 0)
    assert parsed["%4"] is None


def test_poll_backoff_is_fast_first_and_capped(monkeypatch):
    monkeypatch.setattr(server, "TMUX_POLL", 0.5)
    monkeypatch.setattr(server, "TMUX_POLL_FAST", 0.05)
    assert server._tmux_next_poll(server.TMUX_POLL_FAST) == 0.1
    assert server._tmux_next_poll(0.1) == 0.2
    assert server._tmux_next_poll(0.2) == 0.4
    assert server._tmux_next_poll(0.4) == 0.5
    assert server._tmux_next_poll(0.5) == 0.5


def test_a_short_pane_command_is_decided_without_a_fixed_poll_wait(monkeypatch, lockdir):
    page = ControlPage()
    sleeps = record_sleeps(monkeypatch)
    mark = "kcrc-abcdef12"
    start = f"KCS-{mark}"

    async def done(p, s, tm, pane, start_mark, mark_arg, deadline):
        return ["hello"], 0

    async def idle(p, s, tm, pane, rc=None):
        return None

    monkeypatch.setattr(server, "_tmux_wait_pane_done", done)
    monkeypatch.setattr(server, "_tmux_mark_idle", idle)
    out = run(server._tmux_pane_exec(
        page, {"id": TAB, "name": "itest"}, tmux_state(), "%3", "echo hello", 5,
        mark=mark, start=start, sent=True))
    assert out["status"] == "done" and out["rc"] == 0
    assert out["body"] == ["hello"]
    assert sleeps == []                    # 判定完成不需要任何固定等待


# ---- 共享轮询器的生命周期：remove 不许 await、add 不许复活退场中的任务 ------

def test_remove_returns_even_when_the_poller_swallows_cancellation(monkeypatch):
    monkeypatch.setattr(server, "_TMUX_POLLERS", {})
    release = None

    async def swallow_cancels(self, stop):
        while not release.is_set():
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                continue

    monkeypatch.setattr(server._TmuxPanePoller, "_run", swallow_cancels)

    async def body():
        nonlocal release
        release = asyncio.Event()
        tab = "poller-tab"
        poller = server._TmuxPanePoller(tab, {}, {}, None)
        server._TMUX_POLLERS[tab] = poller
        waiter = server._TmuxPaneWaiter("%3", "KCS-m", "m", None)
        poller.add(waiter)
        # 旧实现会 await 这条吞掉取消、永不结束的任务，这里会超时。
        await asyncio.wait_for(poller.remove(waiter), timeout=0.5)
        assert tab not in server._TMUX_POLLERS
        assert poller.task.cancelling() >= 1
        release.set()
        poller.task.cancel()
        for _ in range(3):
            await asyncio.sleep(0)
        assert poller.task.done()

    run(body())


def test_a_poller_that_lost_its_cancellation_still_exits(monkeypatch, lockdir):
    monkeypatch.setattr(server, "_TMUX_POLLERS", {})

    async def body():
        poller = server._TmuxPanePoller("poller-tab", {"id": "poller-tab"}, {}, None)
        await asyncio.sleep(0)             # 停到 wake.wait()
        # 模拟 remove 已置 stop、cancel 被 3.11 的 wait_for 吞掉：只送达 stop。
        poller._stop.set()
        poller.wake.set()
        await asyncio.wait_for(poller.task, timeout=0.5)
        assert poller.task.done()

    run(body())


def test_remove_leaves_no_pending_poller_task(monkeypatch, lockdir):
    monkeypatch.setattr(server, "_TMUX_POLLERS", {})

    async def body():
        tab = "poller-tab"
        poller = server._TmuxPanePoller(tab, {"id": tab}, {}, None)
        server._TMUX_POLLERS[tab] = poller
        waiter = server._TmuxPaneWaiter("%3", "KCS-m", "m", None)
        poller.add(waiter)
        await asyncio.sleep(0)
        await poller.remove(waiter)
        await asyncio.wait_for(poller.task, timeout=0.5)
        assert poller.task.done()
        assert tab not in server._TMUX_POLLERS

    run(body())


def test_add_replaces_a_cancelling_poller_task(monkeypatch):
    monkeypatch.setattr(server, "_TMUX_POLLERS", {})

    async def wait_forever(self, stop):
        await asyncio.Event().wait()

    monkeypatch.setattr(server._TmuxPanePoller, "_run", wait_forever)

    async def body():
        tab = "poller-tab"
        poller = server._TmuxPanePoller(tab, {}, {}, None)
        old = poller.task
        old.cancel()
        assert old.cancelling() == 1 and not old.done()
        server._TMUX_POLLERS[tab] = poller
        poller.add(server._TmuxPaneWaiter("%3", "KCS-m", "m", None))
        assert poller.task is not old
        assert not poller.task.done() and poller.task.cancelling() == 0
        assert server._TMUX_POLLERS[tab] is poller
        poller.task.cancel()
        for _ in range(3):
            await asyncio.sleep(0)
        assert old.done() and poller.task.done()

    run(body())


def test_add_does_not_overwrite_another_pollers_registration(monkeypatch):
    monkeypatch.setattr(server, "_TMUX_POLLERS", {})

    async def wait_forever(self, stop):
        await asyncio.Event().wait()

    monkeypatch.setattr(server._TmuxPanePoller, "_run", wait_forever)

    async def body():
        tab = "poller-tab"
        stale = server._TmuxPanePoller(tab, {}, {}, None)
        stale.task.cancel()
        current = server._TmuxPanePoller(tab, {}, {}, None)
        server._TMUX_POLLERS[tab] = current
        stale.add(server._TmuxPaneWaiter("%3", "KCS-m", "m", None))
        assert stale.task is not current.task and not stale.task.done()
        assert server._TMUX_POLLERS[tab] is current
        stale.task.cancel()
        current.task.cancel()
        for _ in range(3):
            await asyncio.sleep(0)
        assert stale.task.done() and current.task.done()

    run(body())