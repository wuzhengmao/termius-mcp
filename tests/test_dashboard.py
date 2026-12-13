"""Work-window dashboard: allocation excludes it, the renderer is display-width
correct, the focus rules are the user's two conditions, and a killed dashboard is
rebuilt by the next live snapshot."""
import shutil
import subprocess
import time
from pathlib import Path

import re

import pytest

import server
from conftest import FakeBridge, FakeTerm, run

TAB = "dddd4444-0000-0000-0000-0000000000dd"
TAG = "dash-unit"
OWNER = "dsh/" + TAG
DASH = server.TMUX_DASHBOARD_STATE


@pytest.fixture(autouse=True)
def _stable_client_prefix(monkeypatch):
    monkeypatch.setenv("TERMIUS_CLIENT", "dsh")


def win(wid, index, name, kind=server.TMUX_WORK_KIND, owner=OWNER):
    return {"id": wid, "index": str(index), "name": name, "kind": kind,
            "owner": owner}


def pane(wid, pid, left=0, top=0, state="busy", cmd="bash", mode="0",
         since=1.0, owner=None, dash="", dash_ver="", borrowed=""):
    return {"window": wid, "id": pid, "index": "0",
            "cmd": cmd, "mode": mode, "state": state, "since": since,
            "task": "", "left": left, "top": top, "width": 80, "height": 40,
            "owner": ("" if state == "" else OWNER) if owner is None else owner,
            "dash": dash, "dash_ver": dash_ver, "borrowed": borrowed}


WORK = win("@0", 1, "dsh-dash-unit")


# ---- 分配：dashboard 永远不是任务槽 -----------------------------------------

def test_a_dashboard_pane_is_never_reused_as_a_task():
    panes = [pane("@0", "%0", state=DASH, cmd="bash"),
             pane("@0", "%1", state="idle", since=5)]
    assert server._tmux_plan_pane([WORK], panes, OWNER) == {
        "action": "reuse", "pane": "%1", "window": "@0"}


def test_dashboard_plus_three_tasks_opens_a_new_window():
    panes = [pane("@0", "%0", state=DASH, cmd="sh", left=0, top=0),
             pane("@0", "%1", left=41, top=0),
             pane("@0", "%2", left=41, top=21),
             pane("@0", "%3", left=0, top=21)]
    assert server._tmux_plan_pane([WORK], panes, OWNER) == {
        "action": "new-window"}


def test_the_third_task_splits_the_dashboard_side_down():
    """第 3 个任务拆左侧（dashboard 所在的列），但绝不会往 dashboard 里键入。"""
    panes = [pane("@0", "%0", state=DASH, cmd="sh"),
             pane("@0", "%1", left=41, top=0),
             pane("@0", "%2", left=41, top=21)]
    assert server._tmux_plan_pane([WORK], panes, OWNER) == {
        "action": "split", "window": "@0", "target": "%0", "dir": "-v"}


def test_a_dashboard_does_not_count_as_a_task_when_reclaiming_surplus():
    panes = [pane("@0", "%0", state=DASH, cmd="sh")] + [
        pane("@0", f"%{i}", state="idle", since=i) for i in range(1, 6)]
    plan = server._tmux_reclaim_plan([WORK], panes, now=1000, ttl=10 ** 9,
                                     owner=OWNER)
    assert plan == {"panes": ["%1", "%2"], "windows": []}


def test_reclaim_never_kills_a_dashboard_and_keeps_the_primary_window():
    panes = [pane("@0", "%0", state=DASH, cmd="sh"),
             pane("@0", "%1", state="idle", since=1)]
    assert server._tmux_reclaim_plan([WORK], panes, now=1000, ttl=60,
                                     owner=OWNER) == {
        "panes": ["%1"], "windows": []}


def test_a_secondary_window_with_only_a_dashboard_and_idle_tasks_is_closed():
    second = win("@2", 2, "dsh-dash-unit-2")
    panes = [pane("@0", "%0", state=DASH, cmd="sh"),
             pane("@2", "%10", state=DASH, cmd="sh"),
             pane("@2", "%11", state="idle", since=1)]
    assert server._tmux_reclaim_plan([WORK, second], panes, now=1000, ttl=60,
                                     owner=OWNER) == {
        "panes": [], "windows": ["@2"]}


def test_a_batch_third_request_splits_the_new_windows_dashboard_by_variable():
    """第 3 个并发请求要拆新窗口的 dashboard；批量脚本必须用 $dN，不能变成 $pdN。"""
    class Req:
        def __init__(self, send):
            self.send = send

    panes = [pane("@0", f"%{i}", left=(i % 2) * 41, top=(i // 2) * 21)
             for i in range(4)]
    reqs = [Req("a"), Req("b"), Req("c")]
    plans = server._tmux_batch_plans([WORK], panes, reqs, 100, "dsh-dash-unit",
                                     OWNER)
    assert plans[0]["plan"] == {"action": "new-window"}
    assert plans[1]["plan"] == {"action": "split", "window": "@batch0",
                                "target": "%batch0", "dir": "-v"}
    assert plans[2]["plan"] == {"action": "split", "window": "@batch0",
                                "target": "%batchd0", "dir": "-v"}
    script = server._tmux_batch_script(plans, "agent", 100, OWNER)
    assert 'split-window -d -v -t "$d0"' in script
    assert "$pd0" not in script
    assert server._tmux_batch_expr("%batchd2") == '"$d2"'
    assert server._tmux_batch_expr("%batch2") == '"$p2"'


def test_progress_text_is_one_line_and_has_no_control_characters():
    assert server._progress_text("a\nb\tc\x00d\x7f") == "a b c d"


# ---- 渲染：中文宽度、换行、备注 -------------------------------------------------

def test_display_width_counts_chinese_as_two_columns():
    assert server._disp_width("abc") == 3
    assert server._disp_width("中文") == 4
    assert server._disp_width("a中b") == 4
    assert server._disp_width("✅") == 2       # emoji presentation is wide


def test_every_rendered_line_fits_the_requested_width():
    text = server._dashboard_render(
        "实现 work window 的 dashboard 面板，并让它支持中文宽度对齐",
        [{"text": "读取 server.py 里 tmux 相关实现", "status": "done",
          "note": "已确认 pane 分配与回收逻辑"},
         {"text": "编写渲染循环", "status": "doing",
          "note": "正在补窄终端换行"},
         {"text": "更新文档", "status": "todo", "note": ""}],
        "699 passed / 7 failed", width=36,
        updated="2026-12-13 14:00:00", who=OWNER)
    assert all(server._disp_width(line) <= 36 for line in text.splitlines())
    assert "任务总览" in text and "699 passed / 7 failed" in text
    assert "✅" in text and "▶" in text and "⬜" in text


def test_note_alignment_uses_display_width_not_len():
    """两个步骤的文本长度按 len() 不同、按显示宽度相同：备注必须从同一列开始。"""
    text = server._dashboard_render(
        "对齐", [{"text": "中文", "status": "done", "note": "A"},
                 {"text": "abcd", "status": "done", "note": "B"}],
        None, width=80, updated="t", who=OWNER)
    lines = [ln for ln in text.splitlines() if "备注: " in ln]
    assert len(lines) == 2
    columns = [server._disp_width(ln.split("备注: ")[0]) for ln in lines]
    assert columns[0] == columns[1]


def test_every_step_line_starts_at_the_same_column():
    """实测抓到的回归：没有备注的步骤曾经丢掉行首缩进，序号贴到第 1 列。

    `_wrap_display` 会吃掉输入开头的空白，而步骤前缀是以 "  " 开头的，
    所以缩进必须在换行之后再加。备注续行（↳）同样要缩进。
    """
    text = server._dashboard_render(
        "缩进", [{"text": "有备注", "status": "done", "note": "A"},
                 {"text": "无备注", "status": "todo"}],
        None, width=80, updated="t", who=OWNER)
    step_lines = [ln for ln in text.splitlines() if re.match(r"\s*\d+\.", ln)]
    assert len(step_lines) == 2, step_lines
    leads = {len(ln) - len(ln.lstrip()) for ln in step_lines}
    assert leads == {2}, step_lines


def test_wide_index_padding_does_not_shift_the_step_text():
    """序号右对齐到两位时，前导空白不能被 _wrap_display 吃掉。"""
    text = server._dashboard_render(
        "多步骤", [{"text": f"第{i}步", "status": "todo"} for i in range(1, 12)],
        None, width=60, updated="t", who=OWNER)
    lines = [ln for ln in text.splitlines() if ln.lstrip().split(".")[0].isdigit()]
    assert len(lines) == 11
    columns = {server._disp_width(ln.split(".")[0] + ".") for ln in lines}
    # 每个序号的右边界（含点）必须落在同一列
    assert len(columns) == 1, columns
    assert all(server._disp_width(ln) <= 60 for ln in lines)


def test_note_continuation_line_is_indented_under_the_step():
    """放不进同一行的备注走 ↳ 续行，续行同样要缩进，不能贴第 1 列。"""
    text = server._dashboard_render(
        "续行", [{"text": "短", "status": "done", "note": "备" * 60}],
        None, width=50, updated="t", who=OWNER)
    arrow = [ln for ln in text.splitlines() if "↳" in ln]
    assert arrow and all(ln.startswith(" ") for ln in arrow), arrow
    assert all(server._disp_width(ln) <= 50 for ln in text.splitlines())


def test_a_narrow_pane_wraps_instead_of_overflowing():
    text = server._dashboard_render(
        "一个非常非常长的中文标题用来验证窄终端不会横向溢出",
        [{"text": "步骤文本也很长很长很长很长", "status": "doing"}],
        "最近信息同样很长很长很长", width=20, updated="t", who=OWNER)
    assert all(server._disp_width(line) <= 20 for line in text.splitlines())


# ---- 焦点策略 ---------------------------------------------------------------

def _client(name="c1", activity=None, pane="%1"):
    return {"name": name, "activity": str(activity if activity is not None else 1),
            "pane": pane}


def test_focus_moves_only_when_every_client_is_on_an_agent_pane_and_quiet():
    panes = [pane("@0", "%1", state="idle", owner=OWNER)]
    assert server._dashboard_focus_blocker(
        [_client(activity=100)], panes, now=200) is None


def test_a_user_pane_blocks_the_focus_switch():
    panes = [pane("@0", "%1", state="", owner="")]
    why = server._dashboard_focus_blocker([_client(activity=100)], panes, now=200)
    assert why and "用户自己的 pane" in why


def test_recent_keyboard_input_blocks_the_focus_switch():
    panes = [pane("@0", "%1", state="idle", owner=OWNER)]
    why = server._dashboard_focus_blocker([_client(activity=199)], panes, now=200,
                                          quiet=3)
    assert why and "键盘输入" in why
    # 恰好超过静默窗口就允许
    assert server._dashboard_focus_blocker(
        [_client(activity=196)], panes, now=200, quiet=3) is None


def test_one_client_on_a_user_pane_blocks_everyone():
    panes = [pane("@0", "%1", state="idle", owner=OWNER),
             pane("@0", "%2", state="", owner="")]
    why = server._dashboard_focus_blocker(
        [_client("a", activity=1, pane="%1"),
         _client("b", activity=1, pane="%2")], panes, now=200)
    assert why and "用户自己的 pane" in why


def test_an_unknown_or_zero_activity_is_treated_as_unsafe():
    panes = [pane("@0", "%1", state="idle", owner=OWNER)]
    assert server._dashboard_focus_blocker([_client(activity=0)], panes, now=200)
    assert server._dashboard_focus_blocker(
        [{"name": "c", "activity": "", "pane": "%1"}], panes, now=200)


def test_copy_mode_blocks_the_focus_switch():
    panes = [pane("@0", "%1", state="idle", mode="1", owner=OWNER)]
    why = server._dashboard_focus_blocker([_client(activity=100)], panes, now=200)
    assert why and "copy-mode" in why


# ---- 修复计划：缺失 / 被 kill / 重连换了文件 ---------------------------------

def test_a_lone_idle_pane_becomes_the_dashboard_without_a_split():
    repairs = server._tmux_dash_repairs(
        [WORK], [pane("@0", "%1", state="idle")], OWNER, "/tmp/dash")
    assert repairs == [{"window": "@0", "pane": "%1", "split": None,
                        "restart": False}]


def test_a_window_with_busy_tasks_gets_a_split_dashboard():
    panes = [pane("@0", "%1", state="busy", left=0),
             pane("@0", "%2", state="busy", left=41)]
    repairs = server._tmux_dash_repairs([WORK], panes, OWNER, "/tmp/dash")
    assert repairs == [{"window": "@0", "pane": None, "split": "%1",
                        "restart": False}]


def test_an_existing_dashboard_with_the_same_file_and_version_is_left_alone():
    panes = [pane("@0", "%1", state=DASH, cmd="sh", dash="/tmp/dash",
                  dash_ver=server.TMUX_DASH_VER)]
    assert server._tmux_dash_repairs([WORK], panes, OWNER, "/tmp/dash") == []


def test_a_reconnect_restarts_the_loop_against_the_new_file():
    panes = [pane("@0", "%1", state=DASH, cmd="sh", dash="/tmp/old",
                  dash_ver=server.TMUX_DASH_VER)]
    assert server._tmux_dash_repairs([WORK], panes, OWNER, "/tmp/new") == [
        {"window": "@0", "pane": "%1", "split": None, "restart": True}]


def test_an_old_render_loop_is_restarted_for_the_heartbeat_version():
    panes = [pane("@0", "%1", state=DASH, cmd="sh", dash="/tmp/dash",
                  dash_ver="")]
    assert server._tmux_dash_repairs([WORK], panes, OWNER, "/tmp/dash") == [
        {"window": "@0", "pane": "%1", "split": None, "restart": True}]


def test_a_dashboard_running_a_user_program_is_not_restarted():
    panes = [pane("@0", "%1", state=DASH, cmd="vim", dash="/tmp/old",
                  dash_ver="")]
    assert server._tmux_dash_repairs([WORK], panes, OWNER, "/tmp/new") == []
    panes = [pane("@0", "%1", state=DASH, cmd="sh", mode="1",
                  dash="/tmp/old", dash_ver="")]
    assert server._tmux_dash_repairs([WORK], panes, OWNER, "/tmp/new") == []


def test_a_window_with_only_user_panes_is_not_split():
    panes = [pane("@0", "%1", state="", owner="")]
    assert server._tmux_dash_repairs([WORK], panes, OWNER, "/tmp/dash") == []


# ---- progress 工具：写文件、不碰 pane、返回焦点原因 --------------------------

def _tmux_for_progress():
    return {"session": "agent", "owner": OWNER, "tag": TAG, "temp": False,
            "work_name": "dsh-dash-unit", "work_base": "dsh-dash-unit",
            "prefix": "C-b", "version": "tmux test"}


def _progress_env(monkeypatch, lockdir, focus_result=(False, "测试原因"),
                  lent=False):
    bridge = FakeBridge([FakeTerm(TAB)])
    tm = _tmux_for_progress()
    expr = server._tmux_dash_expr({"id": TAB, "protocol": "local"}, tm, OWNER)
    dash = pane("@0", "%1",
                state=server.TMUX_CONTROL_STATE if lent else DASH,
                cmd="sh", owner=OWNER, dash=expr,
                borrowed="1" if lent else "", left=0, top=0)
    dash["width"], dash["height"] = 60, 20
    task = pane("@0", "%2", state="idle", owner=OWNER, left=61, top=0)
    calls = {"focus": []}

    async def resolve(p, session, strict=False, tag=None):
        return {"id": TAB, "name": "itest", "protocol": "local"}

    async def attached(p, s, tm):
        return tm

    async def work_window(p, s, tm, owner):
        return [WORK], [dash, task]

    async def focus(p, s, tm, pane_id, window, panes):
        calls["focus"].append(pane_id)
        return focus_result

    monkeypatch.setenv("TERMIUS_TMUX", "auto")
    monkeypatch.setattr(server, "Page", lambda: bridge)
    monkeypatch.setattr(server, "_resolve", resolve)
    monkeypatch.setattr(server, "_read_tmux", lambda tab_id, tag=None: tm)
    monkeypatch.setattr(server, "_tmux_ensure_attached", attached)
    monkeypatch.setattr(server, "_tmux_work_window_ensure", work_window)
    monkeypatch.setattr(server, "_tmux_focus_dashboard", focus)
    return expr, calls


def test_progress_writes_the_rendered_panel_and_reports_the_focus(monkeypatch,
                                                                  lockdir):
    expr, calls = _progress_env(monkeypatch, lockdir)
    out = run(server.progress(
        "实现 dashboard", steps=[
            {"text": "读代码", "status": "done", "note": "已确认"},
            {"text": "写测试", "status": "doing"},
        ], note="699 passed / 7 failed", session_tag=TAG))
    content = open(expr, encoding="utf-8").read()
    assert "任务总览" in content and "实现 dashboard" in content
    assert "699 passed / 7 failed" in content and "✅" in content
    assert "面板已更新" in out and "pane %1" in out
    assert calls["focus"] == ["%1"]
    assert "焦点未切换（测试原因）" in out


def test_progress_updates_the_file_while_the_dashboard_is_lent(monkeypatch,
                                                              lockdir):
    expr, calls = _progress_env(monkeypatch, lockdir, lent=True)
    out = run(server.progress("借出期间", steps=["正在跑命令"], session_tag=TAG))
    assert "面板已更新" in out and "pane %1" in out
    assert "该 pane 正借作控制 pane" in out
    assert "正在跑命令" in open(expr, encoding="utf-8").read()
    assert calls["focus"] == ["%1"]


def test_progress_can_skip_the_focus_attempt(monkeypatch, lockdir):
    expr, calls = _progress_env(monkeypatch, lockdir)
    out = run(server.progress("标题", steps=["todo 1"], session_tag=TAG,
                              focus=False))
    assert calls["focus"] == []
    assert "焦点未切换（未请求）" in out
    assert "todo 1" in open(expr, encoding="utf-8").read()


def test_progress_reports_plain_mode_without_tmux(monkeypatch, lockdir):
    async def resolve(p, session, strict=False, tag=None):
        return {"id": TAB, "name": "itest", "protocol": "local"}

    monkeypatch.setenv("TERMIUS_TMUX", "auto")
    monkeypatch.setattr(server, "Page", lambda: FakeBridge([FakeTerm(TAB)]))
    monkeypatch.setattr(server, "_resolve", resolve)
    monkeypatch.setattr(server, "_read_tmux", lambda tab_id, tag=None: None)
    out = run(server.progress("标题", session_tag=TAG))
    assert "plain 模式" in out


# ---- 借用 dashboard 作为降级 control pane ----------------------------------

class _BorrowPage:
    """Termius Page stand-in: status bar + dashboard screen + tmux command mode."""

    def __init__(self, active_window="dsh-dash-unit", active_pane="%1",
                 heartbeat=True, static_heartbeat=False):
        self.active_window = active_window
        self.active_pane = active_pane
        self.heartbeat = heartbeat
        self.static_heartbeat = static_heartbeat
        self.loop_running = True
        self.prompt = False
        self.beat = 0
        self.commands = []
        self.options = {}
        self.window_names = {"@0": "dsh-dash-unit"}
        self._mode = False
        self._buf = ""

    async def call(self, fn, *args):
        if fn == "read":
            return self._read()
        if fn == "input":
            self._input(str(args[-1]))
            return True
        raise AssertionError(fn)

    def _read(self):
        if self.loop_running and self.heartbeat and not self.static_heartbeat:
            self.beat += 1
        lines = [""] * 39
        if self.loop_running and self.heartbeat:
            lines[38] = f"刷新: 12:00:{self.beat % 60:02d}"
        if self.prompt:
            lines[38] = "me@box % "
        status = (f"{server.TMUX_STATUS_SENTINEL}>>KC:{self.active_window}<<"
                  f">>KCP:{self.active_pane}<<")
        lines.append(status)
        prompt = "me@box % " if self.prompt else ""
        return {"lines": list(lines), "raw_lines": list(lines),
                "prompt_line": prompt, "before_cursor": prompt,
                "cursor_x": len(prompt), "cursor_row": 39, "cols": 120}

    def _input(self, data):
        if data == ":" and not self._mode:
            self._mode = True
            self._buf = ""
            return
        if data == "\r" and self._mode:
            cmd, self._buf = self._buf, ""
            self._mode = False
            self._command(cmd)
            return
        if self._mode:
            self._buf += data

    def _command(self, cmd):
        self.commands.append(cmd)
        m = re.search(r"select-pane -t ([-%\w@]+)", cmd)
        if m:
            self.active_pane = m.group(1)
        m = re.search(r"select-window -t ([-%\w@]+)", cmd)
        if m:
            self.active_window = self.window_names.get(m.group(1), m.group(1))
        if "send-keys" in cmd and "C-c" in cmd:
            self.loop_running = False
            self.prompt = True
        for part in cmd.split(" ; "):
            m = re.search(r"set-option -p -t \S+ (-u )?(@agent_\w+)(?: (\S+))?",
                          part)
            if not m:
                continue
            unset, key, value = m.group(1), m.group(2), m.group(3)
            if unset:
                self.options.pop(key, None)
            elif value:
                self.options[key] = value


def _borrow_tm():
    return {"session": "agent", "owner": OWNER, "tag": TAG, "temp": False,
            "prefix": "C-b", "work_name": "dsh-dash-unit",
            "work_base": "dsh-dash-unit",
            "dashboard_window": "@0", "dashboard_pane": "%1",
            "dashboard_name": "dsh-dash-unit", "dashboard_index": 1,
            "dashboard_rect": [0, 0, 80, 40], "dashboard_dash": "/tmp/dash"}


def test_borrow_stops_the_loop_and_marks_the_dashboard_as_control(monkeypatch):
    monkeypatch.setenv("TERMIUS_TMUX", "auto")
    monkeypatch.setattr(server, "TMUX_DASH_BEAT_WAIT", 0)
    monkeypatch.setattr(server, "TMUX_PROMPT_WAIT", 0.01)
    page = _BorrowPage()
    tm = _borrow_tm()
    out = run(server._tmux_borrow_dashboard(page, {"id": TAB}, tm))
    assert out is not None
    assert tm["control_pane"] == "%1"
    assert tm["control_window"] == "@0"
    assert tm["control_name"] == "dsh-dash-unit"
    assert tm["control_borrowed"] is True
    assert page.options["@agent_state"] == "control"
    assert page.options["@agent_ctrl_borrowed"] == "1"
    assert page.loop_running is False
    assert any("send-keys" in c and "C-c" in c for c in page.commands)
    assert not any("new-window" in c for c in page.commands)


def test_a_dashboard_without_a_heartbeat_is_not_interrupted(monkeypatch):
    monkeypatch.setenv("TERMIUS_TMUX", "auto")
    monkeypatch.setattr(server, "TMUX_DASH_BEAT_WAIT", 0)
    page = _BorrowPage(heartbeat=False)
    tm = _borrow_tm()
    assert run(server._tmux_borrow_dashboard(page, {"id": TAB}, tm)) is None
    assert not any("C-c" in c for c in page.commands)
    assert page.loop_running is True
    assert "control_pane" not in tm and "control_borrowed" not in tm


def test_a_stuck_heartbeat_is_not_interrupted(monkeypatch):
    monkeypatch.setenv("TERMIUS_TMUX", "auto")
    monkeypatch.setattr(server, "TMUX_DASH_BEAT_WAIT", 0)
    page = _BorrowPage(static_heartbeat=True)
    tm = _borrow_tm()
    assert run(server._tmux_borrow_dashboard(page, {"id": TAB}, tm)) is None
    assert not any("C-c" in c for c in page.commands)
    assert page.loop_running is True


def test_borrow_is_not_attempted_when_tmux_is_disabled(monkeypatch):
    monkeypatch.setenv("TERMIUS_TMUX", "off")
    page = _BorrowPage()
    tm = _borrow_tm()
    assert run(server._tmux_borrow_dashboard(page, {"id": TAB}, tm)) is None
    assert page.commands == []


def test_borrow_is_not_attempted_without_a_recorded_dashboard(monkeypatch):
    monkeypatch.setenv("TERMIUS_TMUX", "auto")
    page = _BorrowPage()
    tm = {"session": "agent", "owner": OWNER, "tag": TAG, "temp": False,
          "prefix": "C-b", "work_name": "dsh-dash-unit",
          "work_base": "dsh-dash-unit"}
    assert run(server._tmux_borrow_dashboard(page, {"id": TAB}, tm)) is None
    assert page.commands == []


def test_enter_control_prefers_borrowing_over_creating_a_window(monkeypatch):
    page = _BorrowPage()
    tm = _borrow_tm()
    sentinel = {"lines": ["borrowed"]}

    async def borrow(p, s, tm):
        return sentinel

    async def create(p, s, tm):
        raise AssertionError("a borrowable dashboard must not create a control window")

    monkeypatch.setattr(server, "_tmux_borrow_dashboard", borrow)
    monkeypatch.setattr(server, "_tmux_create_control", create)
    assert run(server._tmux_enter_control(page, {"id": TAB}, tm)) is sentinel


def test_enter_control_falls_back_to_a_new_window_when_borrow_fails(monkeypatch):
    page = _BorrowPage()
    tm = {"session": "agent", "owner": OWNER, "tag": TAG, "temp": False,
          "prefix": "C-b", "work_name": "dsh-dash-unit",
          "work_base": "dsh-dash-unit"}

    async def no_borrow(p, s, tm):
        return None

    async def create(p, s, tm):
        tm.update({"control_name": "kcctl-abc", "control_window": None,
                   "control_index": None, "control_pane": "%9",
                   "control_rect": [0, 0, 80, 40], "control_borrowed": False})
        page.active_window = "kcctl-abc"
        page.active_pane = "%9"
        return page._read()

    monkeypatch.setattr(server, "_tmux_borrow_dashboard", no_borrow)
    monkeypatch.setattr(server, "_tmux_create_control", create)
    out = run(server._tmux_enter_control(page, {"id": TAB}, tm))
    assert out is not None
    assert tm["control_pane"] == "%9"
    assert tm["control_borrowed"] is False


def test_apply_control_recognizes_a_borrowed_work_window_dashboard():
    tm = {}
    borrowed = pane("@0", "%1", state=server.TMUX_CONTROL_STATE, cmd="sh",
                    dash="/tmp/dash", borrowed="1", owner=OWNER)
    assert server._tmux_apply_control(tm, [WORK], [borrowed], OWNER) is True
    assert tm["control_pane"] == "%1" and tm["control_window"] == "@0"
    assert tm["control_name"] == "dsh-dash-unit"
    assert tm["control_borrowed"] is True


def test_apply_control_prefers_a_borrowed_dashboard_over_an_independent_window():
    tm = {}
    borrowed = pane("@0", "%1", state=server.TMUX_CONTROL_STATE, cmd="sh",
                    dash="/tmp/dash", borrowed="1", owner=OWNER)
    ctl_win = win("@7", 2, "kcctl-x", kind=server.TMUX_CONTROL_KIND)
    ctl = pane("@7", "%9", state=server.TMUX_CONTROL_STATE, cmd="sh",
               owner=OWNER)
    assert server._tmux_apply_control(tm, [WORK, ctl_win], [ctl, borrowed],
                                      OWNER) is True
    assert tm["control_pane"] == "%1" and tm["control_borrowed"] is True


def test_control_mode_distinguishes_all_three_states():
    borrowed = pane("@0", "%1", state=server.TMUX_CONTROL_STATE, cmd="sh",
                    dash="/tmp/dash", borrowed="1", owner=OWNER)
    assert server._tmux_control_mode({"control_pane": "%1"}, [WORK],
                                     [borrowed]) == "borrowed-dashboard"
    ctl_win = win("@7", 2, "kcctl-x", kind=server.TMUX_CONTROL_KIND)
    ctl = pane("@7", "%9", state=server.TMUX_CONTROL_STATE, cmd="sh",
               owner=OWNER)
    assert server._tmux_control_mode({"control_pane": "%9"}, [ctl_win],
                                     [ctl]) == "independent-window"
    assert server._tmux_control_mode(
        {}, [WORK], [pane("@0", "%2", state=DASH)]) == "none"


def test_reattach_preserves_a_borrowed_control_and_its_dashboard(monkeypatch,
                                                                  lockdir):
    class PromptPage:
        async def call(self, fn, *args):
            assert fn == "read"
            return {"lines": ["me@box % "], "prompt_line": "me@box % ",
                    "before_cursor": "me@box % ", "cursor_x": 9,
                    "cursor_row": 0}

    tm = {"session": "agent", "owner": OWNER, "tag": TAG, "temp": False,
          "prefix": "C-b", "work_name": "dsh-dash-unit",
          "work_base": "dsh-dash-unit",
          "control_window": "@0", "control_pane": "%1",
          "control_name": "dsh-dash-unit", "control_index": 1,
          "control_rect": [0, 0, 80, 40], "control_borrowed": True,
          "dashboard_window": "@0", "dashboard_pane": "%2",
          "dashboard_name": "dsh-dash-unit", "dashboard_index": 1,
          "dashboard_rect": [0, 0, 40, 20], "dashboard_dash": "/tmp/dash"}

    async def oob(p, s, tm):
        return None, "down"

    async def shell(p, s):
        return {"kind": "posix"}

    async def pick(p, s, shell, tag, temp):
        return "agent", True, OWNER

    async def configure(p, s, shell, sess, owner, exists, tag, temp):
        return {"session": "agent", "owner": OWNER, "prefix": "C-b",
                "work_name": "dsh-dash-unit", "work_base": "dsh-dash-unit",
                "control_name": None, "control_window": None,
                "control_index": None, "control_pane": None,
                "control_rect": None, "control_borrowed": False}

    async def attach(p, s, shell, tm):
        return True

    monkeypatch.setattr(server, "_tmux_oob_ready", oob)
    monkeypatch.setattr(server, "_ensure_shell", shell)
    monkeypatch.setattr(server, "_tmux_pick_session", pick)
    monkeypatch.setattr(server, "_tmux_configure", configure)
    monkeypatch.setattr(server, "_tmux_attach", attach)
    run(server._tmux_ensure_attached(PromptPage(),
                                     {"id": TAB, "name": "itest",
                                      "protocol": "local"}, tm))
    assert tm["control_borrowed"] is True
    assert tm["control_pane"] == "%1"
    assert tm["dashboard_pane"] == "%2"
    assert tm["dashboard_dash"] == "/tmp/dash"


def test_live_keeps_a_borrowed_dashboard_as_control(monkeypatch, lockdir):
    scripts = []

    async def fake(p, s, tm, script, timeout=server.TMUX_SHELL_TIMEOUT,
                   readonly=False, retire=True):
        scripts.append(script)
        if "list-windows" in script:
            return {"status": "done", "rc": 0, "body": [
                f"@0|1|dsh-dash-unit|work|{OWNER}", "KCLIST",
                f"@0|%1|0|sh|0|control|1||0|0|80|40||{OWNER}|/tmp/dash|2|1"]}
        return {"status": "done", "rc": 0, "body": []}

    monkeypatch.setattr(server, "_tmux_control_locked", fake)
    tm = {"session": "agent", "owner": OWNER, "work_name": "dsh-dash-unit",
          "work_base": "dsh-dash-unit", "tag": TAG, "temp": False,
          "prefix": "C-b", "version": "tmux test"}
    _windows, panes = run(server._tmux_live_locked(None, {"id": TAB}, tm))
    assert panes[0]["state"] == server.TMUX_CONTROL_STATE
    assert tm["control_borrowed"] is True
    assert tm["dashboard_pane"] == "%1"
    assert all("@agent_state idle" not in x for x in scripts)
    assert all("split-window" not in x for x in scripts)


def test_reclaim_never_kills_a_borrowed_dashboard():
    borrowed = pane("@0", "%1", state=server.TMUX_CONTROL_STATE, cmd="sh",
                    dash="/tmp/dash", borrowed="1", owner=OWNER)
    task = pane("@0", "%2", state="idle", since=990)
    assert server._tmux_reclaim_plan(
        [WORK], [borrowed, task], now=1000, ttl=60,
        control_window="@0", owner=OWNER) == {"panes": [], "windows": []}


def test_cleanup_never_kills_a_borrowed_dashboard(monkeypatch, lockdir):
    kills = []
    borrowed = pane("@0", "%1", state=server.TMUX_CONTROL_STATE, cmd="sh",
                    dash="/tmp/dash", borrowed="1", owner=OWNER)
    task = pane("@0", "%2", state="idle", since=1)

    async def live(p, s, tm):
        return [WORK], [borrowed, task]

    async def control(p, s, tm, script, timeout=server.TMUX_SHELL_TIMEOUT,
                      readonly=False):
        kills.append(script)
        return {"status": "done", "rc": 0, "body": []}

    async def ready(p, s, tm):
        return None, "down"

    monkeypatch.setattr(server, "_tmux_live", live)
    monkeypatch.setattr(server, "_tmux_control", control)
    monkeypatch.setattr(server, "_tmux_oob_ready", ready)
    tm = {"session": "agent", "owner": OWNER, "tag": TAG, "temp": False,
          "control_window": "@0", "control_pane": "%1",
          "control_name": "dsh-dash-unit", "control_index": 1,
          "control_rect": [0, 0, 80, 40], "control_borrowed": True}
    rec = run(server._tmux_cleanup(None, {"id": TAB}, tm))
    assert "%1" not in " ".join(kills)
    assert "%1" not in rec["killed"]


def test_configure_migration_does_not_demote_a_borrowed_dashboard(monkeypatch,
                                                                  lockdir):
    scripts = []

    async def fake(p, s, shell, script, timeout):
        scripts.append(script)
        return {"status": "done", "rc": 0, "body": [
            "KCPREFIX", "prefix C-b", "KCCONTROL||", "KCWINDOWS",
            f"@0|1|dsh-dash-unit|work|{OWNER}"]}

    monkeypatch.setattr(server, "_tmux_plain_run", fake)
    run(server._tmux_configure(None, {"id": TAB}, {"kind": "posix"}, "agent",
                               OWNER, True, TAG, False))
    script = scripts[0]
    assert "@agent_ctrl_borrowed" in script
    assert '$2=="control" && $3==""' in script
    assert '$4!="1"' in script
    r = subprocess.run(["sh", "-n"], input=script, text=True,
                       capture_output=True)
    assert r.returncode == 0, r.stderr


def test_progress_is_a_noop_with_tmux_disabled(monkeypatch, lockdir):
    _expr, _calls = _progress_env(monkeypatch, lockdir)
    monkeypatch.setenv("TERMIUS_TMUX", "off")
    out = run(server.progress("标题", session_tag=TAG))
    assert "TERMIUS_TMUX=off" in out


def _status_env(monkeypatch, lockdir, tm, windows, panes,
                active_window, active_pane):
    bridge = FakeBridge([FakeTerm(TAB)])
    term = bridge.terms[TAB]
    status = (f"{server.TMUX_STATUS_SENTINEL}>>KC:{active_window}<<"
              f">>KCP:{active_pane}<<")
    term.lines = ["me@box % ", status]

    async def resolve(p, session, strict=False, tag=None):
        return {"id": TAB, "name": "itest", "protocol": "local"}

    async def attached(p, s, tm):
        return tm

    async def live(p, s, tm):
        return windows, panes

    async def oob(p, s, tm):
        return None, "down"

    monkeypatch.setattr(server, "Page", lambda: bridge)
    monkeypatch.setattr(server, "_resolve", resolve)
    monkeypatch.setattr(server, "_read_tmux", lambda tab_id, tag=None: tm)
    monkeypatch.setattr(server, "_tmux_ensure_attached", attached)
    monkeypatch.setattr(server, "_tmux_live", live)
    monkeypatch.setattr(server, "_tmux_oob_ready", oob)
    return run(server.tmux_status(session_tag=TAG))


def test_tmux_status_distinguishes_a_borrowed_dashboard(monkeypatch, lockdir):
    borrowed = pane("@0", "%1", state=server.TMUX_CONTROL_STATE, cmd="sh",
                    dash="/tmp/dash", borrowed="1", owner=OWNER)
    tm = {"session": "agent", "owner": OWNER, "tag": TAG, "temp": False,
          "version": "tmux test", "work_name": "dsh-dash-unit",
          "work_base": "dsh-dash-unit", "control_window": "@0",
          "control_pane": "%1", "control_name": "dsh-dash-unit",
          "control_index": 1, "control_rect": [0, 0, 80, 40],
          "control_borrowed": True}
    out = _status_env(monkeypatch, lockdir, tm, [WORK], [borrowed],
                      "dsh-dash-unit", "%1")
    assert "control-mode=borrowed-dashboard" in out
    assert "(dashboard borrowed as control)" in out


def test_tmux_status_distinguishes_an_independent_control_window(monkeypatch,
                                                                 lockdir):
    ctl_win = win("@7", 2, "kcctl-abc", kind=server.TMUX_CONTROL_KIND)
    ctl = pane("@7", "%9", state=server.TMUX_CONTROL_STATE, cmd="sh",
               owner=OWNER)
    tm = {"session": "agent", "owner": OWNER, "tag": TAG, "temp": False,
          "version": "tmux test", "control_window": "@7",
          "control_pane": "%9", "control_name": "kcctl-abc",
          "control_index": 2, "control_rect": [0, 0, 80, 40],
          "control_borrowed": False}
    out = _status_env(monkeypatch, lockdir, tm, [ctl_win], [ctl],
                      "kcctl-abc", "%9")
    assert "control-mode=independent-window" in out
    assert "(control pane)" in out


def test_tmux_status_shows_a_normal_dashboard_without_a_control(monkeypatch,
                                                                lockdir):
    dash = pane("@0", "%1", state=DASH, cmd="sh", owner=OWNER)
    tm = {"session": "agent", "owner": OWNER, "tag": TAG, "temp": False,
          "version": "tmux test", "work_name": "dsh-dash-unit",
          "work_base": "dsh-dash-unit"}
    out = _status_env(monkeypatch, lockdir, tm, [WORK], [dash],
                      "dsh-dash-unit", "%1")
    assert "control-mode=none" in out
    assert "(dashboard)" in out


# ---- 真实 tmux：kill 掉 dashboard 后下一次快照重建 --------------------------

@pytest.fixture
def real_tmux(tmp_path, monkeypatch):
    if shutil.which("tmux") is None:
        pytest.skip("tmux not installed")
    monkeypatch.setenv("TMUX_TMPDIR", str(tmp_path))
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)

    def tmx(*args):
        return subprocess.run(["tmux", *args], capture_output=True, text=True)

    tmx("new-session", "-d", "-s", "dash", "-n", "work", "--", "sh")
    try:
        yield tmx
    finally:
        subprocess.run(["tmux", "kill-server"], capture_output=True, text=True)


def test_killing_the_dashboard_rebuilds_it_on_the_next_live_snapshot(
        real_tmux, monkeypatch, lockdir):
    wid = real_tmux("list-windows", "-t", "dash",
                    "-F", "#{window_id}").stdout.split()[0]
    first = real_tmux("list-panes", "-t", wid,
                      "-F", "#{pane_id}").stdout.split()[0]
    second = real_tmux("split-window", "-d", "-t", first,
                       "-P", "-F", "#{pane_id}").stdout.strip()
    real_tmux("set-option", "-w", "-t", wid, "@agent_window", "work")
    real_tmux("set-option", "-w", "-t", wid, "@agent_owner", OWNER)
    for pid in (first, second):
        real_tmux("set-option", "-p", "-t", pid, "@agent_state", "busy")
        real_tmux("set-option", "-p", "-t", pid, "@agent_owner", OWNER)

    async def fake_control(p, s, tm, script, timeout=server.TMUX_SHELL_TIMEOUT,
                           readonly=False, retire=True):
        r = subprocess.run(["sh", "-c", script], capture_output=True, text=True)
        return {"status": "done", "rc": r.returncode,
                "body": (r.stdout + r.stderr).splitlines()}

    monkeypatch.setattr(server, "_tmux_control_locked", fake_control)
    tm = {"session": "dash", "owner": OWNER, "work_name": "dsh-dash-unit",
          "work_base": "dsh-dash-unit", "tag": TAG, "temp": False,
          "prefix": "C-b", "version": "tmux test"}
    s = {"id": TAB, "name": "itest", "protocol": "local"}

    windows, panes = run(server._tmux_live_locked(None, s, tm))
    dashes = [p for p in panes if p["state"] == DASH]
    assert len(dashes) == 1
    dash_id = dashes[0]["id"]
    assert dash_id in real_tmux("list-panes", "-t", wid,
                                "-F", "#{pane_id}").stdout.split()

    # 用户手动 kill 掉 dashboard；下一次快照必须重建，且不能把任务 pane 当成 dashboard
    # 之外的东西弄丢。
    real_tmux("kill-pane", "-t", dash_id)
    assert dash_id not in real_tmux("list-panes", "-t", wid,
                                    "-F", "#{pane_id}").stdout.split()
    _windows, panes = run(server._tmux_live_locked(None, s, tm))
    dashes = [p for p in panes if p["state"] == DASH]
    assert len(dashes) == 1 and dashes[0]["id"] != dash_id
    live_now = real_tmux("list-panes", "-t", wid, "-F", "#{pane_id}").stdout.split()
    assert dashes[0]["id"] in live_now
    # dashboard 的循环已经把状态文件写出来了（seed 在启动脚本里）。
    assert real_tmux("show-options", "-p", "-t", dashes[0]["id"],
                     "@agent_dash").stdout.strip() == (
        f"@agent_dash {server._tmux_dash_expr(s, tm, OWNER)}")

    # 渲染循环真的在跑：写入状态文件后，dashboard pane 一秒内就会显示出来。
    Path(server._tmux_dash_expr(s, tm, OWNER)).write_text(
        "PANEL_MARKER_中文\n", encoding="utf-8")
    time.sleep(2.2)
    screen = real_tmux("capture-pane", "-p", "-t", dashes[0]["id"]).stdout
    assert "PANEL_MARKER_中文" in screen

def test_retire_restores_a_borrowed_dashboard_without_killing_it(
        real_tmux, monkeypatch, lockdir):
    wid = real_tmux("list-windows", "-t", "dash",
                    "-F", "#{window_id}").stdout.split()[0]
    pid = real_tmux("list-panes", "-t", wid,
                    "-F", "#{pane_id}").stdout.split()[0]
    real_tmux("set-option", "-w", "-t", wid, "@agent_window", "work")
    real_tmux("set-option", "-w", "-t", wid, "@agent_owner", OWNER)
    real_tmux("set-option", "-p", "-t", pid, "@agent_state", "control")
    real_tmux("set-option", "-p", "-t", pid, "@agent_owner", OWNER)
    real_tmux("set-option", "-p", "-t", pid, "@agent_ctrl_borrowed", "1")
    tm = {"session": "dash", "owner": OWNER, "work_name": "work",
          "work_base": "work", "prefix": "C-b",
          "control_window": wid, "control_pane": pid, "control_name": "work",
          "control_index": 1, "control_rect": [0, 0, 80, 24],
          "control_borrowed": True,
          "oob_ok_since": time.time() - server.TMUX_CONTROL_RETIRE_GRACE - 1}
    s = {"id": TAB, "protocol": "local"}
    expr = server._tmux_dash_expr(s, tm, OWNER)
    real_tmux("set-option", "-p", "-t", pid, "@agent_dash", expr)

    async def fake_oob(p, s, tm, script, timeout):
        r = subprocess.run(["sh", "-c", script], capture_output=True, text=True)
        return {"status": "done", "rc": r.returncode,
                "body": (r.stdout + r.stderr).splitlines()}

    monkeypatch.setattr(server, "_tmux_oob_run", fake_oob)
    run(server._tmux_maybe_retire_control(None, s, tm, "local"))

    assert pid in real_tmux("list-panes", "-t", wid,
                            "-F", "#{pane_id}").stdout.split()
    assert real_tmux("show-options", "-p", "-t", pid,
                     "@agent_state").stdout.strip() == "@agent_state dashboard"
    assert real_tmux("show-options", "-p", "-t", pid,
                     "@agent_dash_ver").stdout.strip() == "@agent_dash_ver 2"
    assert "@agent_ctrl_borrowed" not in real_tmux(
        "show-options", "-p", "-t", pid, "@agent_ctrl_borrowed").stdout
    assert "control_pane" not in tm and "control_borrowed" not in tm
    time.sleep(1.5)
    screen = real_tmux("capture-pane", "-p", "-t", pid).stdout
    assert "刷新:" in screen and "任务总览" in screen
