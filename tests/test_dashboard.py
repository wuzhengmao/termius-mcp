"""Work-window dashboard: allocation excludes it, the renderer is display-width
correct, the focus rules are the user's two conditions, and a killed dashboard is
rebuilt by the next live snapshot."""
import os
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
         since=1.0, owner=None, dash="", dash_ver="", borrowed="", paused=""):
    return {"window": wid, "id": pid, "index": "0",
            "cmd": cmd, "mode": mode, "state": state, "since": since,
            "task": "", "left": left, "top": top, "width": 80, "height": 40,
            "owner": ("" if state == "" else OWNER) if owner is None else owner,
            "dash": dash, "dash_ver": dash_ver, "borrowed": borrowed,
            "paused": paused}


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
        [{"title": "实现面板", "status": "doing", "steps": [
            {"text": "读取 server.py 里 tmux 相关实现", "status": "done",
             "note": "已确认 pane 分配与回收逻辑"},
            {"text": "编写渲染循环", "status": "doing",
             "note": "正在补窄终端换行"},
            {"text": "更新文档", "status": "todo", "note": ""}]}],
        "699 passed / 7 failed", width=36,
        updated="2026-12-13 14:00:00", who=OWNER)
    assert all(server._disp_width(line) <= 36 for line in text.splitlines())
    assert "任务总览" in text and "699 passed / 7 failed" in text
    assert "✅" in text and "▶" in text and "⬜" in text


def test_done_tasks_show_their_summary_but_never_their_steps():
    text = server._dashboard_render(
        "整体目标", [
            {"title": "已完成", "status": "done", "summary": "交付了 A",
             "steps": [{"text": "DONE_STEP_ONLY", "status": "done"}]},
            {"title": "进行中甲", "status": "doing",
             "steps": [{"text": "DOING_STEP_甲", "status": "doing"}]},
            {"title": "进行中乙", "status": "doing",
             "steps": [{"text": "DOING_STEP_乙", "status": "todo"}]},
            {"title": "待办", "status": "todo",
             "steps": [{"text": "TODO_STEP_ONLY", "status": "todo"}]}],
        None, width=80, updated="t", who=OWNER)
    assert "交付了 A" in text
    assert "DONE_STEP_ONLY" not in text
    assert "TODO_STEP_ONLY" not in text
    assert "DOING_STEP_甲" in text and "DOING_STEP_乙" in text
    assert "总目标: 整体目标" in text


def test_an_all_done_panel_ends_with_the_end_marker():
    text = server._dashboard_render(
        None, [{"title": "甲", "status": "done", "summary": "A"},
               {"title": "乙", "status": "done", "summary": "B"}],
        None, width=80, updated="t", who=OWNER)
    assert text.splitlines()[-1] == server.DASH_END_MARK
    assert "A" in text and "B" in text


def test_the_end_marker_survives_height_folding():
    text = server._dashboard_render(
        None, [{"title": f"任务{i}", "status": "done", "summary": f"要点{i}"}
               for i in range(1, 10)],
        None, width=60, height=6, updated="t", who=OWNER)
    assert text.splitlines()[-1] == server.DASH_END_MARK
    assert "另有" in text


def test_height_folding_drops_done_tasks_but_keeps_the_running_one():
    steps = [{"text": f"进行中步骤{i}", "status": "doing"} for i in range(1, 11)]
    text = server._dashboard_render(
        None, [{"title": "进行中", "status": "doing", "steps": steps},
               {"title": "已完成", "status": "done", "summary": "已完成要点"},
               {"title": "待办", "status": "todo"}],
        None, width=60, height=12, updated="t", who=OWNER)
    for i in range(1, 11):
        assert f"进行中步骤{i}" in text
    assert "已完成要点" not in text
    assert "另有 1 个已完成子任务" in text


def test_note_alignment_uses_display_width_not_len():
    """两个步骤的文本长度按 len() 不同、按显示宽度相同：备注必须从同一列开始。"""
    text = server._dashboard_render(
        "对齐", [{"title": "任务", "status": "doing", "steps": [
            {"text": "中文", "status": "done", "note": "A"},
            {"text": "abcd", "status": "done", "note": "B"}]}],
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
        "缩进", [{"title": "任务", "status": "doing", "steps": [
            {"text": "有备注", "status": "done", "note": "A"},
            {"text": "无备注", "status": "todo"}]}],
        None, width=80, updated="t", who=OWNER)
    steps = [ln for ln in text.splitlines() if re.match(r"^\s{4,}\d+\.", ln)]
    task_rows = [ln for ln in text.splitlines() if re.match(r"^  \d+\. ", ln)]
    assert len(task_rows) == 1 and len(steps) == 2, steps
    leads = {len(ln) - len(ln.lstrip()) for ln in steps}
    assert len(leads) == 1, steps
    assert leads.pop() > len(task_rows[0]) - len(task_rows[0].lstrip())


def test_wide_index_padding_does_not_shift_the_step_text():
    """序号右对齐到两位时，前导空白不能被 _wrap_display 吃掉。"""
    text = server._dashboard_render(
        "多步骤", [{"title": "任务", "status": "doing", "steps": [
            {"text": f"第{i}步", "status": "todo"} for i in range(1, 12)]}],
        None, width=60, updated="t", who=OWNER)
    lines = [ln for ln in text.splitlines() if re.match(r"^\s{4,}\d+\.", ln)]
    assert len(lines) == 11
    columns = {server._disp_width(ln.split(".")[0] + ".") for ln in lines}
    # 每个序号的右边界（含点）必须落在同一列
    assert len(columns) == 1, columns
    assert all(server._disp_width(ln) <= 60 for ln in lines)


def test_note_continuation_line_is_indented_under_the_step():
    """放不进同一行的备注走 ↳ 续行，续行同样要缩进，不能贴第 1 列。"""
    text = server._dashboard_render(
        "续行", [{"title": "任务", "status": "doing", "steps": [
            {"text": "短", "status": "done", "note": "备" * 60}]}],
        None, width=50, updated="t", who=OWNER)
    arrow = [ln for ln in text.splitlines() if "↳" in ln]
    assert arrow and all(ln.startswith(" ") for ln in arrow), arrow
    assert all(server._disp_width(ln) <= 50 for ln in text.splitlines())


def test_a_narrow_pane_wraps_instead_of_overflowing():
    text = server._dashboard_render(
        "一个非常非常长的中文标题用来验证窄终端不会横向溢出",
        [{"title": "任务", "status": "doing", "steps": [
            {"text": "步骤文本也很长很长很长很长", "status": "doing"}]}],
        "最近信息同样很长很长很长", width=20, updated="t", who=OWNER)
    assert all(server._disp_width(line) <= 20 for line in text.splitlines())


def test_the_preliminary_panel_shows_stage_and_actions_without_subtasks():
    text = server._dashboard_render(
        "提前显示 dashboard", [], None, width=60, updated="t", who=OWNER,
        stage="正在调查 work window 的创建路径",
        activity=["读取 _tmux_configure", "核对 _tmux_attach 的调用点"])
    assert "正在调查 work window 的创建路径" in text
    assert "读取 _tmux_configure" in text
    assert "核对 _tmux_attach 的调用点" in text
    assert "总目标: 提前显示 dashboard" in text
    assert "子任务:" not in text
    assert "(等待 progress 更新…)" not in text
    assert "任务清单尚未生成" in text
    assert server.DASH_END_MARK not in text
    assert all(server._disp_width(line) <= 60 for line in text.splitlines())


def test_the_preliminary_panel_never_ends_the_render_loop():
    text = server._dashboard_render(None, [], None, width=80, updated="t",
                                    who=OWNER, stage="调查中")
    assert "任务清单尚未生成" in text
    assert server.DASH_END_MARK not in text


def test_a_task_list_discards_stage_and_activity():
    text = server._dashboard_render(
        "目标", [{"title": "实现", "status": "doing",
                  "steps": [{"text": "写代码", "status": "doing"}]}],
        None, width=80, updated="t", who=OWNER,
        stage="STAGE_MARKER_SHOULD_VANISH",
        activity=["ACTIVITY_MARKER_SHOULD_VANISH"])
    assert "实现" in text and "写代码" in text
    assert "STAGE_MARKER_SHOULD_VANISH" not in text
    assert "ACTIVITY_MARKER_SHOULD_VANISH" not in text
    assert server.DASH_END_MARK not in text


def test_height_folding_drops_the_oldest_preliminary_actions_first():
    text = server._dashboard_render(
        None, [], None, width=60, height=10, updated="t", who=OWNER,
        stage="调查中",
        activity=[f"ACTION_{i}_END" for i in range(1, 11)])
    assert "ACTION_10_END" in text
    assert "ACTION_1_END" not in text
    assert "另有" in text
    assert all(server._disp_width(line) <= 60 for line in text.splitlines())


# ---- 焦点策略 ---------------------------------------------------------------

def _client(name="c1", activity=None, pane="%1"):
    return {"name": name, "activity": str(activity if activity is not None else 1),
            "pane": pane}


def test_focus_moves_only_when_every_client_is_on_an_agent_pane_and_quiet():
    panes = [pane("@0", "%1", state="idle", owner=OWNER)]
    assert server._dashboard_focus_blocker(
        [_client(activity=100)], panes, now=200) is None


def test_every_quiet_client_on_an_agent_pane_allows_the_focus_move():
    panes = [pane("@0", "%1", state=DASH, owner=OWNER),
             pane("@0", "%2", state="idle", owner=OWNER)]
    assert server._dashboard_focus_blocker(
        [_client("a", activity=100, pane="%1"),
         _client("b", activity=100, pane="%2")], panes, now=200) is None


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


def test_handed_back_needs_both_the_paused_marker_and_a_shell_foreground():
    """paused 是循环自己写的字符串；前台命令才是事实。四格真值表。"""
    assert not server._tmux_dash_handed_back(
        pane("@0", "%1", state=DASH, cmd="sleep", paused="1"))
    assert server._tmux_dash_handed_back(
        pane("@0", "%1", state=DASH, cmd="bash", paused="1"))
    assert not server._tmux_dash_handed_back(
        pane("@0", "%1", state=DASH, cmd="sleep", paused=""))
    assert not server._tmux_dash_handed_back(
        pane("@0", "%1", state=DASH, cmd="bash", paused=""))


def test_a_stale_loop_still_running_is_restarted_despite_a_paused_marker():
    """真机死角回归：paused=1 是旧 resume 留下的谎，cmd=sleep 证明循环还活着。"""
    panes = [pane("@0", "%1", state=DASH, cmd="sleep", dash="/tmp/dash",
                  dash_ver="5", paused="1")]
    assert server._tmux_dash_repairs([WORK], panes, OWNER, "/tmp/dash") == [
        {"window": "@0", "pane": "%1", "split": None, "restart": True}]


def test_an_old_render_loop_is_restarted_for_the_heartbeat_version():
    panes = [pane("@0", "%1", state=DASH, cmd="sh", dash="/tmp/dash",
                  dash_ver="")]
    assert server._tmux_dash_repairs([WORK], panes, OWNER, "/tmp/dash") == [
        {"window": "@0", "pane": "%1", "split": None, "restart": True}]


def test_a_version_10_loop_is_restarted_for_the_window_keyed_version():
    """v10 的文件名按 tab id 命名；v11 改成 owner+工作窗口后，旧循环必须被重启。"""
    assert server.TMUX_DASH_VER == "11"
    panes = [pane("@0", "%1", state=DASH, cmd="sleep", dash="/tmp/dash",
                  dash_ver="10")]
    assert server._tmux_dash_repairs([WORK], panes, OWNER, "/tmp/dash") == [
        {"window": "@0", "pane": "%1", "split": None, "restart": True}]
    current = [pane("@0", "%1", state=DASH, cmd="sleep", dash="/tmp/dash",
                    dash_ver=server.TMUX_DASH_VER)]
    assert server._tmux_dash_repairs([WORK], current, OWNER, "/tmp/dash") == []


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
                  lent=False, paused="", dash_cmd="sh", seen=None):
    bridge = FakeBridge([FakeTerm(TAB)])
    # progress 的目标选择只认本 tag 自己的 tab；用户的空 tab 不算。
    server._mark_opened(TAB, tag=TAG)
    tm = _tmux_for_progress()
    expr = server._tmux_dash_expr({"id": TAB, "protocol": "local"}, tm, OWNER)
    dash = pane("@0", "%1",
                state=server.TMUX_CONTROL_STATE if lent else DASH,
                cmd=dash_cmd, owner=OWNER, dash=expr,
                borrowed="1" if lent else "", left=0, top=0, paused=paused)
    dash["width"], dash["height"] = 60, 20
    if seen is not None:
        seen["dash"] = dash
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


def test_progress_accepts_a_task_list_and_writes_it_to_the_panel(monkeypatch,
                                                                 lockdir):
    expr, calls = _progress_env(monkeypatch, lockdir)
    out = run(server.progress(
        tasks=[{"title": "已完成", "status": "done", "summary": "要点甲",
                "steps": [{"text": "不该出现的步骤", "status": "done"}]},
               {"title": "进行中", "status": "doing",
                "steps": [{"text": "正在跑的步骤", "status": "doing"}]},
               {"title": "待办", "status": "todo"}],
        goal="端到端目标", note="3 个任务", session_tag=TAG))
    content = open(expr, encoding="utf-8").read()
    assert "总目标: 端到端目标" in content
    assert "要点甲" in content
    assert "不该出现的步骤" not in content
    assert "正在跑的步骤" in content
    assert "面板已更新" in out
    assert calls["focus"] == ["%1"]


def test_the_old_title_plus_steps_form_is_one_doing_task(monkeypatch, lockdir):
    expr, _calls = _progress_env(monkeypatch, lockdir)
    run(server.progress("旧形态任务", steps=["第一步"], session_tag=TAG))
    content = open(expr, encoding="utf-8").read()
    tasks = [ln for ln in content.splitlines()
             if re.match(r"^  \d+\. [✅▶⬜]", ln)]
    assert len(tasks) == 1 and "▶" in tasks[0]
    assert "旧形态任务" in tasks[0]
    assert "第一步" in content
    assert "总目标" not in content


def test_progress_preliminary_then_tasks_clears_the_stage(monkeypatch, lockdir):
    expr, _calls = _progress_env(monkeypatch, lockdir)
    out1 = run(server.progress(stage="正在调查创建路径",
                               activity=["读取 server.py"],
                               goal="提前显示 dashboard", session_tag=TAG))
    first = open(expr, encoding="utf-8").read()
    assert "正在调查创建路径" in first and "读取 server.py" in first
    assert "子任务:" not in first
    assert server.DASH_END_MARK not in first
    assert "面板已更新（预备期）" in out1

    out2 = run(server.progress(
        tasks=[{"title": "实现", "status": "doing", "steps": ["写代码"]}],
        session_tag=TAG))
    second = open(expr, encoding="utf-8").read()
    assert "正在调查创建路径" not in second and "读取 server.py" not in second
    assert "实现" in second and "写代码" in second
    assert server.DASH_END_MARK not in second
    assert "（预备期）" not in out2


def test_the_seed_panel_is_a_ready_preliminary_form():
    text = server._tmux_dash_seed("dsh/x")
    assert "会话已就绪" in text and "准备任务" in text
    assert "(等待 progress 更新…)" not in text
    assert "子任务:" not in text


def test_progress_restarts_a_paused_loop_only_after_writing(monkeypatch,
                                                            lockdir):
    expr, _calls = _progress_env(monkeypatch, lockdir, paused="1")
    seen = {}

    async def resume(p, s, tm, dash, now):
        seen["content"] = open(expr, encoding="utf-8").read()
        seen["now"] = now
        return True, ""

    monkeypatch.setattr(server, "_tmux_dash_resume", resume)
    out = run(server.progress(tasks=[{"title": "继续", "status": "doing",
                                      "steps": ["下一步"]}], session_tag=TAG))
    assert "刷新循环已重启" in out
    assert "继续" in seen["content"]
    assert isinstance(seen["now"], int) and seen["now"] > 0


def test_progress_does_not_restart_a_loop_that_is_still_running(monkeypatch,
                                                                lockdir):
    _expr, _calls = _progress_env(monkeypatch, lockdir)

    async def resume(p, s, tm, dash, now):
        raise AssertionError("a running loop must not be restarted")

    monkeypatch.setattr(server, "_tmux_dash_resume", resume)
    out = run(server.progress("任务", steps=["步骤"], session_tag=TAG))
    assert "面板已更新" in out and "刷新循环" not in out


def test_progress_leaves_a_pane_running_vim_alone(monkeypatch, lockdir):
    _expr, _calls = _progress_env(monkeypatch, lockdir, paused="1",
                                  dash_cmd="vim")
    out = run(server.progress("任务", steps=["步骤"], session_tag=TAG))
    assert "刷新循环未重启" in out and "vim" in out


def test_resume_clears_the_pending_input_with_c_u_not_c_c(monkeypatch):
    scripts = []

    async def ready(p, s, tm):
        return "oob", ""

    async def oob(p, s, tm, script, timeout):
        scripts.append(script)
        return {"rc": 0, "body": []}

    monkeypatch.setattr(server, "_tmux_oob_ready", ready)
    monkeypatch.setattr(server, "_tmux_oob_run", oob)
    dash = pane("@0", "%1", state=DASH, cmd="bash", dash="/tmp/dash",
                paused="1")
    ok, why = run(server._tmux_dash_resume(None, {"id": TAB}, {}, dash,
                                           now=1700000000))
    assert ok and why == ""
    assert "C-u" in scripts[0] and "C-c" not in scripts[0]
    assert server.DASH_END_MARK in scripts[0]


def test_resume_backfills_the_pane_markers_only_after_enter(monkeypatch):
    scripts = []

    async def ready(p, s, tm):
        return "oob", ""

    async def oob(p, s, tm, script, timeout):
        scripts.append(script)
        return {"rc": 0, "body": []}

    monkeypatch.setattr(server, "_tmux_oob_ready", ready)
    monkeypatch.setattr(server, "_tmux_oob_run", oob)
    dash = pane("@0", "%1", state=DASH, cmd="bash", dash="/tmp/dash",
                paused="1")
    ok, why = run(server._tmux_dash_resume(None, {"id": TAB}, {}, dash,
                                           now=1700000000))
    assert ok and why == ""
    script = scripts[0]
    chain = (f"tmux send-keys -t %1 Enter "
             f"&& tmux set-option -p -t %1 @agent_dash_ver {server.TMUX_DASH_VER} "
             f"&& tmux set-option -p -t %1 -u @agent_dash_paused "
             f"&& tmux set-option -p -t %1 @agent_since 1700000000")
    assert chain in script
    for option in ("@agent_state", "@agent_owner", "@agent_task",
                   "@agent_done", "@agent_rc"):
        assert option not in script


def test_resume_reports_a_stale_running_loop_instead_of_lying():
    dash = pane("@0", "%1", state=DASH, cmd="sleep", dash="/tmp/dash",
                dash_ver="7", paused="1")
    ok, why = run(server._tmux_dash_resume(None, {"id": TAB}, {}, dash,
                                           now=1700000000))
    assert ok is False and why == server.TMUX_DASH_RESTART_NEEDED


def test_resume_keeps_quiet_for_a_current_running_loop():
    dash = pane("@0", "%1", state=DASH, cmd="sleep", dash="/tmp/dash",
                dash_ver=server.TMUX_DASH_VER, paused="1")
    ok, why = run(server._tmux_dash_resume(None, {"id": TAB}, {}, dash,
                                           now=1700000000))
    assert ok is False and why == ""


def test_progress_hands_a_stale_live_loop_to_the_live_repair(monkeypatch,
                                                             lockdir):
    seen = {}
    _expr, _calls = _progress_env(monkeypatch, lockdir, paused="1", seen=seen)
    dash = seen["dash"]
    live_calls = []

    async def resume(p, s, tm, d, now):
        # 快照之后旧循环又活了过来：同一个 pane dict 更新为真实前台。
        d["cmd"] = "sleep"
        return False, server.TMUX_DASH_RESTART_NEEDED

    async def live(p, s, tm):
        live_calls.append(True)
        return [WORK], [dash]

    monkeypatch.setattr(server, "_tmux_dash_resume", resume)
    monkeypatch.setattr(server, "_tmux_live", live)
    out = run(server.progress("任务", steps=["步骤"], session_tag=TAG))
    assert live_calls == [True]
    assert "旧刷新循环已重启" in out
    assert "无需重启" not in out


def test_the_render_loop_clears_scrollback_and_stops_on_the_marker():
    loop = server._tmux_dash_loop("/tmp/dash")
    assert "\\033[H\\033[2J\\033[3J" in loop
    assert server.DASH_END_MARK in loop
    assert "@agent_dash_paused" in loop


def test_the_render_loop_redraws_only_when_the_file_changes():
    loop = server._tmux_dash_loop("/tmp/dash")
    # GNU stat first, BSD/macOS spelling as the fallback; mtime alone is too coarse.
    assert "stat -c %Y:%i:%s" in loop
    assert "stat -f %m:%i:%z" in loop
    assert "kcfirst=1" in loop
    assert '[ "$kcfirst" = 1 ]' in loop      # 首次迭代无条件绘制
    assert '[ "$kcnow" != "$kclast" ]' in loop
    assert "kclast=$kcnow" in loop
    assert '[ -z "$kcnow" ]' in loop         # stat 不可用则退化为每秒重绘
    assert 'sleep "$kcpoll"' in loop


def test_the_render_loop_polls_sub_second_with_an_integer_fallback():
    loop = server._tmux_dash_loop("/tmp/dash")
    assert f"kcpoll={server.TMUX_DASH_POLL}" in loop
    assert "sleep 0.01" in loop              # 一次性探测小数 sleep
    assert "kcpoll=1" in loop                # 不支持小数时退回整数秒
    assert 'sleep "$kcpoll"' in loop


def test_the_render_loop_has_no_per_second_heartbeat():
    loop = server._tmux_dash_loop("/tmp/dash")
    assert "%H:%M:%S" not in loop
    assert server.TMUX_DASH_HEARTBEAT_RE.search(loop) is None
    assert "刷新: 内容已更新" in loop        # 静态行，只在真正重绘时出现


def test_the_render_loop_leaves_focus_to_progress():
    """一次 progress = 一次写文件 = 一次焦点判断；循环不得再抢第二次。"""
    loop = server._tmux_dash_loop("/tmp/dash")
    assert "select-pane" not in loop and "select-window" not in loop


def test_progress_reports_plain_mode_without_tmux(monkeypatch, lockdir):
    async def resolve(p, session, strict=False, tag=None):
        return {"id": TAB, "name": "itest", "protocol": "local"}

    server._mark_opened(TAB, tag=TAG)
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


def test_live_converges_a_legacy_double_dashboard_to_the_foremost(
        monkeypatch, lockdir):
    """旧状态两个 dashboard：保留最前面窗口的那个，另一个复位成空闲任务格；
    busy 任务、用户 pane、别的 owner 一律不动。"""
    scripts = []

    async def fake(p, s, tm, script, timeout=server.TMUX_SHELL_TIMEOUT,
                   readonly=False, retire=True):
        scripts.append(script)
        if "list-windows" in script:
            return {"status": "done", "rc": 0, "body": [
                f"@0|1|dsh-dash-unit|work|{OWNER}",
                f"@2|2|dsh-dash-unit-2|work|{OWNER}",
                "@4|4|cc-other|work|cc/other",
                "KCLIST",
                f"@0|%0|0|sleep|0|dashboard|1||0|0|40|40||{OWNER}"
                f"|/tmp/w0|{server.TMUX_DASH_VER}||",
                f"@2|%2|0|sleep|0|dashboard|1||41|0|40|40||{OWNER}"
                f"|/tmp/w2|{server.TMUX_DASH_VER}||",
                f"@2|%3|1|bash|0|busy|1||41|21|40|20||{OWNER}|||",
                f"@4|%40|0|sleep|0|dashboard|1||0|0|40|40||cc/other|||"]}
        return {"status": "done", "rc": 0, "body": []}

    monkeypatch.setattr(server, "_tmux_control_locked", fake)
    tm = {"session": "agent", "owner": OWNER, "work_name": "dsh-dash-unit",
          "work_base": "dsh-dash-unit", "tag": TAG, "temp": False,
          "prefix": "C-b", "version": "tmux test"}
    _windows, panes = run(server._tmux_live_locked(None, {"id": TAB}, tm))
    by_id = {p["id"]: p for p in panes}
    assert by_id["%0"]["state"] == DASH
    assert by_id["%2"]["state"] == "idle"        # 多余的 dashboard 复位
    assert by_id["%3"]["state"] == "busy"        # busy 任务不动
    assert by_id["%40"]["state"] == DASH         # 别的 owner 不动
    assert tm["dashboard_pane"] == "%0"
    assert tm["dashboard_window"] == "@0"
    ops = [x for x in scripts if "@agent_state idle" in x]
    assert len(ops) == 1
    assert "%2" in ops[0] and "%3" not in ops[0] and "%40" not in ops[0]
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


def _early_dash_fixture(real_tmux):
    """One existing work window with a single idle shell, no dashboard yet."""
    wid = real_tmux("list-windows", "-t", "dash",
                    "-F", "#{window_id}").stdout.split()[0]
    pid = real_tmux("list-panes", "-t", wid,
                    "-F", "#{pane_id}").stdout.split()[0]
    real_tmux("set-option", "-w", "-t", wid, "@agent_window", "work")
    real_tmux("set-option", "-w", "-t", wid, "@agent_owner", OWNER)
    real_tmux("rename-window", "-t", wid, "dsh-dash-unit")
    return wid, pid


async def _fake_plain_configure(p, s, shell, script, timeout):
    r = subprocess.run(["sh", "-c", script], capture_output=True, text=True)
    return {"status": "done", "rc": r.returncode,
            "body": (r.stdout + r.stderr).splitlines()}


def test_configure_creates_a_dashboard_on_an_existing_idle_work_window(
        real_tmux, monkeypatch, lockdir):
    _wid, pid = _early_dash_fixture(real_tmux)
    monkeypatch.setattr(server, "_tmux_plain_run", _fake_plain_configure)
    monkeypatch.setenv("TERMIUS_TMUX_EARLY_DASH", "1")
    tm = run(server._tmux_configure(
        None, {"id": TAB, "protocol": "local"}, {"kind": "posix"},
        "dash", OWNER, True, TAG, False))
    assert tm["dashboard_pane"] == pid
    option = real_tmux("show-options", "-p", "-t", pid, "@agent_dash").stdout
    assert "@agent_dash" in option


def test_configure_does_not_add_a_second_dashboard_when_one_exists_elsewhere(
        real_tmux, monkeypatch, lockdir):
    """旧状态里 dashboard 在后面的窗口：接到已有工作窗时不得再建第二个。"""
    _wid, pid = _early_dash_fixture(real_tmux)
    second = real_tmux("new-window", "-d", "-t", "dash:", "-n",
                       "dsh-dash-unit-2", "-P", "-F", "#{window_id}",
                       "--", "sh").stdout.strip()
    second_pid = real_tmux("list-panes", "-t", second, "-F",
                           "#{pane_id}").stdout.split()[0]
    real_tmux("set-option", "-w", "-t", second, "@agent_window", "work")
    real_tmux("set-option", "-w", "-t", second, "@agent_owner", OWNER)
    real_tmux("set-option", "-p", "-t", second_pid, "@agent_state", "dashboard")
    real_tmux("set-option", "-p", "-t", second_pid, "@agent_owner", OWNER)
    monkeypatch.setattr(server, "_tmux_plain_run", _fake_plain_configure)
    monkeypatch.setenv("TERMIUS_TMUX_EARLY_DASH", "1")
    tm = run(server._tmux_configure(
        None, {"id": TAB, "protocol": "local"}, {"kind": "posix"},
        "dash", OWNER, True, TAG, False))
    option = real_tmux("show-options", "-p", "-t", pid, "@agent_dash").stdout
    assert "@agent_dash" not in option          # 前窗没有补第二个
    assert "dashboard_pane" not in tm


def test_the_early_dashboard_switch_restores_the_old_behaviour(
        real_tmux, monkeypatch, lockdir):
    _wid, pid = _early_dash_fixture(real_tmux)
    monkeypatch.setattr(server, "_tmux_plain_run", _fake_plain_configure)
    monkeypatch.setenv("TERMIUS_TMUX_EARLY_DASH", "off")
    run(server._tmux_configure(
        None, {"id": TAB, "protocol": "local"}, {"kind": "posix"},
        "dash", OWNER, True, TAG, False))
    option = real_tmux("show-options", "-p", "-t", pid, "@agent_dash").stdout
    assert option.strip() == ""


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
                     "@agent_dash_ver").stdout.strip() == (
        f"@agent_dash_ver {server.TMUX_DASH_VER}")
    assert "@agent_ctrl_borrowed" not in real_tmux(
        "show-options", "-p", "-t", pid, "@agent_ctrl_borrowed").stdout
    assert "control_pane" not in tm and "control_borrowed" not in tm
    time.sleep(1.5)
    screen = real_tmux("capture-pane", "-p", "-t", pid).stdout
    assert "刷新:" in screen and "任务总览" in screen


# ---- 闲置自停（A）：真实 shell 跑生成的循环 --------------------------------

def _loop_env(tmp_path, monkeypatch, idle):
    monkeypatch.setenv("TERMIUS_TMUX_DASH_IDLE", str(idle))
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    fake = bindir / "tmux"
    fake.write_text("#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$KCTMUX_LOG\"\nexit 0\n")
    fake.chmod(0o755)
    log = tmp_path / "tmux.log"
    log.write_text("")
    env = dict(os.environ,
               PATH=os.pathsep.join([bindir.as_posix(),
                                     os.environ.get("PATH", "")]),
               TMUX_PANE="%0", KCTMUX_LOG=str(log))
    return env, log


def _write_loop(tmp_path, state):
    path = tmp_path / "loop.sh"
    path.write_text(server._tmux_dash_loop(state.as_posix()), encoding="utf-8")
    return path


def _sh():
    sh = shutil.which("sh")
    if sh is None:
        pytest.skip("no POSIX shell (Git for Windows) found")
    return sh


def test_the_render_loop_stops_after_the_idle_timeout(tmp_path, monkeypatch):
    env, log = _loop_env(tmp_path, monkeypatch, 1)
    state = tmp_path / "dash"
    state.write_text("PANEL\n")
    old = time.time() - 3600
    os.utime(state, (old, old))
    loop = _write_loop(tmp_path, state)
    r = subprocess.run([_sh(), str(loop)], env=env, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=15)
    assert r.returncode == 0, r.stderr
    assert "超过 1 秒没有 progress 更新" in r.stdout
    assert "全部子任务完成" not in r.stdout
    assert "@agent_dash_paused 1" in log.read_text()


def test_the_render_loop_keeps_running_while_the_file_is_fresh(tmp_path, monkeypatch):
    env, log = _loop_env(tmp_path, monkeypatch, 5)
    state = tmp_path / "dash"
    state.write_text("PANEL\n")
    loop = _write_loop(tmp_path, state)
    proc = subprocess.Popen([_sh(), str(loop)], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        time.sleep(1.5)
        assert proc.poll() is None, "the loop stopped while the file was fresh"
        assert "@agent_dash_paused" not in log.read_text()
    finally:
        proc.kill()
        proc.wait(timeout=10)


def test_a_progress_write_renews_the_idle_clock(tmp_path, monkeypatch):
    env, log = _loop_env(tmp_path, monkeypatch, 3)
    state = tmp_path / "dash"
    state.write_text("PANEL\n")
    loop = _write_loop(tmp_path, state)
    proc = subprocess.Popen([_sh(), str(loop)], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        time.sleep(1.2)
        os.utime(state)                    # simulate an atomic rewrite by progress
        time.sleep(2.1)                    # 3.3 s after start: would be idle without it
        assert proc.poll() is None, "the loop ignored the renewed mtime"
        assert "@agent_dash_paused" not in log.read_text()
    finally:
        proc.kill()
        proc.wait(timeout=10)


def test_the_render_loop_stops_when_the_state_file_never_appears(tmp_path,
                                                                 monkeypatch):
    env, log = _loop_env(tmp_path, monkeypatch, 1)
    state = tmp_path / "never-written"
    loop = _write_loop(tmp_path, state)
    r = subprocess.run([_sh(), str(loop)], env=env, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=15)
    assert r.returncode == 0, r.stderr
    assert "超过 1 秒没有 progress 更新" in r.stdout
    assert "@agent_dash_paused 1" in log.read_text()


def test_the_stop_marker_and_the_end_marker_stop_the_loop_differently(
        tmp_path, monkeypatch):
    env, log = _loop_env(tmp_path, monkeypatch, "off")
    state = tmp_path / "dash"

    state.write_text("PANEL\n" + server.DASH_STOP_MARK + "\n")
    r = subprocess.run([_sh(), str(_write_loop(tmp_path, state))], env=env,
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=15)
    assert "收到 stop_dashboards 指令" in r.stdout
    assert "全部子任务完成" not in r.stdout
    assert "@agent_dash_paused 1" in log.read_text()

    log.write_text("")
    state.write_text("PANEL\n" + server.DASH_END_MARK + "\n")
    r = subprocess.run([_sh(), str(_write_loop(tmp_path, state))], env=env,
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=15)
    assert "全部子任务完成" in r.stdout
    assert "stop_dashboards" not in r.stdout
    assert "@agent_dash_paused 1" in log.read_text()


def test_the_idle_timeout_can_be_disabled(monkeypatch):
    monkeypatch.setenv("TERMIUS_TMUX_DASH_IDLE", "off")
    assert server._tmux_dash_idle_seconds() is None
    loop = server._tmux_dash_loop("/tmp/dash")
    assert "kccheck" not in loop
    assert "没有 progress 更新" not in loop


@pytest.mark.parametrize("raw,expected", [
    ("1800", 1800.0),
    ("30m", 1800.0),
    ("1h", 3600.0),
    ("45", 45.0),
    ("off", None),
    ("0", None),
    ("disabled", None),
    ("bogus", 1800.0),                     # unparsable keeps the safety default
])
def test_the_idle_setting_is_parsed_like_the_other_tmux_switches(monkeypatch,
                                                                raw, expected):
    monkeypatch.setenv("TERMIUS_TMUX_DASH_IDLE", raw)
    assert server._tmux_dash_idle_seconds() == expected


def test_the_idle_notice_uses_minutes_for_the_default():
    assert server._tmux_dash_idle_text(1800) == "30 分钟"
    assert server._tmux_dash_idle_text(45) == "45 秒"


def test_the_idle_check_is_counter_gated_not_a_per_round_fork(monkeypatch):
    monkeypatch.setenv("TERMIUS_TMUX_DASH_IDLE", "1800")
    loop = server._tmux_dash_loop("/tmp/dash")
    assert "kcround=$((kcround + 1))" in loop
    assert 'kcround" -ge "$kccheck"' in loop
    # `date` runs once at startup and once inside the gated block; never per round.
    assert loop.count("date +%s") == 2
    assert loop.index('kcround" -ge') < loop.index("kcnowsec=$(date +%s")


# ---- 一键全停（C） ----------------------------------------------------------

def _stop_env(monkeypatch, cmd="sleep", state=DASH, write_ok=True):
    tm = {"session": "agent", "owner": OWNER, "tag": TAG, "temp": False,
          "work_name": "dsh-dash-unit", "prefix": "C-b", "dash": "/tmp/x"}
    dash = pane("@0", "%1", state=state, cmd=cmd, owner=OWNER, dash="/tmp/x",
                borrowed="1" if state == server.TMUX_CONTROL_STATE else "")
    seen = {}

    async def attached(p, s, t):
        return t

    async def live(p, s, t):
        return [WORK], [dash]

    async def write(p, s, t, d, text, owner, window_name=None):
        seen["text"] = text
        seen["window_name"] = window_name
        return (True, "") if write_ok else (False, "带外通道不可用")

    async def wait(p, s, t, pid, timeout):
        seen["waited"] = pid
        return True

    async def pause(p, s, t, pid):
        seen["paused"] = pid

    async def control(p, s, t, script, timeout=server.TMUX_SHELL_TIMEOUT,
                      readonly=False):
        seen.setdefault("cmds", []).append(script)
        return {"status": "done", "rc": 0, "body": []}

    monkeypatch.setattr(server, "_read_tmux", lambda tab_id, tag=None: tm)
    monkeypatch.setattr(server, "_tmux_ensure_attached", attached)
    monkeypatch.setattr(server, "_tmux_live", live)
    monkeypatch.setattr(server, "_tmux_dash_write", write)
    monkeypatch.setattr(server, "_tmux_dash_wait_shell", wait)
    monkeypatch.setattr(server, "_tmux_dash_pause", pause)
    monkeypatch.setattr(server, "_tmux_control", control)
    s = {"id": TAB, "name": "itest", "protocol": "local", "connected": True}
    return s, seen


def test_stop_dashboards_marks_a_running_loop_and_hands_the_pane_back(monkeypatch,
                                                                      lockdir):
    s, seen = _stop_env(monkeypatch)
    out = run(server._stop_one_dashboard(None, s, TAG))
    assert "dashboard 已停止" in out and "交还 shell" in out
    assert seen["text"].splitlines()[-1] == server.DASH_STOP_MARK
    assert seen["waited"] == "%1" and seen["paused"] == "%1"
    assert not any("C-c" in c for c in seen.get("cmds", []))


def test_stop_dashboards_uses_a_targeted_c_c_when_the_file_cannot_be_written(
        monkeypatch, lockdir):
    s, seen = _stop_env(monkeypatch, write_ok=False)
    out = run(server._stop_one_dashboard(None, s, TAG))
    assert "dashboard 已停止" in out
    assert any("C-c" in c for c in seen.get("cmds", []))
    assert seen["paused"] == "%1"


def test_stop_dashboards_never_interrupts_a_user_program(monkeypatch, lockdir):
    s, seen = _stop_env(monkeypatch, cmd="vim")
    out = run(server._stop_one_dashboard(None, s, TAG))
    assert "占用，未停止" in out
    assert "text" not in seen and not seen.get("cmds")


def test_stop_dashboards_treats_a_borrowed_dashboard_as_already_stopped(
        monkeypatch, lockdir):
    s, seen = _stop_env(monkeypatch, cmd="sh",
                        state=server.TMUX_CONTROL_STATE)
    out = run(server._stop_one_dashboard(None, s, TAG))
    assert "借作控制 pane" in out and "恢复后不会自动重启" in out
    assert seen["text"].splitlines()[-1] == server.DASH_STOP_MARK
    assert not any("C-c" in c for c in seen.get("cmds", []))


def test_stop_dashboards_reports_every_tab_and_keeps_going_after_a_failure(
        monkeypatch, lockdir):
    tag = "sweep-tag"
    owner = "dsh/" + tag
    ok_id = "11111111-0000-0000-0000-000000000001"
    bad_id = "22222222-0000-0000-0000-000000000002"
    plain_id = "33333333-0000-0000-0000-000000000003"
    for tab_id in (ok_id, bad_id):
        server._write_tmux(tab_id, {"session": "agent", "owner": owner,
                                    "work": {owner: {"work_name": "w"}}})
    server._mark_opened(plain_id, tag=tag)
    sessions = [
        {"id": ok_id, "name": "ok-host", "protocol": "ssh", "connected": True},
        {"id": bad_id, "name": "bad-host", "protocol": "ssh", "connected": True},
        {"id": plain_id, "name": "plain-host", "protocol": "ssh",
         "connected": True},
    ]

    class P:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def call(self, fn, *args):
            assert fn == "sessions"
            return sessions

    async def stop_one(p, s, t):
        if s["id"] == ok_id:
            return f"[{s['name']}] dashboard 已停止"
        if s["id"] == bad_id:
            raise RuntimeError("host unreachable")
        return f"[{s['name']}] plain 模式无 dashboard"

    monkeypatch.setattr(server, "Page", lambda: P())
    monkeypatch.setattr(server, "_stop_one_dashboard", stop_one)
    out = run(server.stop_dashboards(session_tag=tag))
    assert out.splitlines()[0] == "dashboard 全停："
    assert "ok-host" in out and "dashboard 已停止" in out
    assert "bad-host" in out and "host unreachable" in out
    assert "plain-host" in out and "plain 模式无 dashboard" in out


def test_stop_dashboards_reports_nothing_when_nothing_matches(monkeypatch, lockdir):
    class P:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def call(self, fn, *args):
            return []

    monkeypatch.setattr(server, "Page", lambda: P())
    out = run(server.stop_dashboards(session_tag="nobody"))
    assert "没有找到" in out


# ---- 状态文件累积清理（E） --------------------------------------------------

def test_the_dash_gc_removes_only_expired_files_with_its_prefix(tmp_path):
    sh = _sh()
    old = tmp_path / (server.DASH_FILE_PREFIX + "old")
    fresh = tmp_path / (server.DASH_FILE_PREFIX + "fresh")
    other = tmp_path / "other-project-file"
    subdir = tmp_path / (server.DASH_FILE_PREFIX + "dir")
    for f in (old, fresh, other):
        f.write_text("x")
    subdir.mkdir()
    past = time.time() - 2 * server.DASH_GC_AGE_SECONDS
    os.utime(old, (past, past))
    os.utime(other, (past, past))
    script = server._tmux_dash_gc_script(tmp_path.as_posix())
    r = subprocess.run([sh, "-c", script], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=20)
    assert r.returncode == 0, r.stderr
    assert not old.exists()
    assert fresh.exists() and other.exists() and subdir.exists()
    assert "KCGONE|" in r.stdout and old.name in r.stdout


@pytest.mark.skipif(os.name == "nt", reason="needs chown to test another uid")
def test_the_dash_gc_skips_files_owned_by_another_uid(tmp_path):
    sh = _sh()
    foreign = tmp_path / (server.DASH_FILE_PREFIX + "foreign")
    foreign.write_text("x")
    past = time.time() - 2 * server.DASH_GC_AGE_SECONDS
    os.utime(foreign, (past, past))
    try:
        os.chown(foreign, 12345, 12345)
    except (OSError, PermissionError):
        pytest.skip("cannot chown here")
    script = server._tmux_dash_gc_script(tmp_path.as_posix())
    subprocess.run([sh, "-c", script], capture_output=True, text=True,
                   encoding="utf-8", errors="replace", timeout=20)
    assert foreign.exists()


def test_the_dash_gc_is_a_silent_noop_without_the_out_of_band_channel():
    assert run(server._tmux_dash_gc(None, {}, {}, None)) == ""


def test_the_dash_gc_failure_is_a_note_not_an_error(monkeypatch):
    async def boom(*args, **kwargs):
        raise RuntimeError("exec unavailable")

    monkeypatch.setattr(server, "_tmux_oob_run", boom)
    out = run(server._tmux_dash_gc(None, {}, {}, "ssh"))
    assert "清理跳过" in out


def test_the_connect_note_carries_the_gc_result():
    info = {"enabled": True, "version": "tmux 3.3",
            "state": {"session": "agent", "work_name": "w"},
            "gc": "已清理 2 个过期 dashboard 状态文件"}
    assert "已清理 2 个过期 dashboard 状态文件" in server._tmux_note(info)


# ---- 闲置自停：真实 tmux（Linux/CI 上运行，Windows 跳过） -------------------

def test_the_render_loop_stops_itself_on_idle_in_a_real_tmux(real_tmux, tmp_path,
                                                             monkeypatch):
    wid = real_tmux("list-windows", "-t", "dash",
                    "-F", "#{window_id}").stdout.split()[0]
    pane_id = real_tmux("list-panes", "-t", wid,
                        "-F", "#{pane_id}").stdout.split()[0]
    state = tmp_path / "idle-dash"
    state.write_text("PANEL\n")
    old = time.time() - 3600
    os.utime(state, (old, old))
    monkeypatch.setenv("TERMIUS_TMUX_DASH_IDLE", "1")
    loop = server._tmux_dash_loop(state.as_posix())
    real_tmux("send-keys", "-t", pane_id, "-l", "--", loop)
    real_tmux("send-keys", "-t", pane_id, "Enter")
    time.sleep(3.0)
    screen = real_tmux("capture-pane", "-p", "-t", pane_id,
                       "-S", "-200").stdout
    assert "超过 1 秒没有 progress 更新" in screen
    paused = real_tmux("show-options", "-p", "-t", pane_id,
                       "@agent_dash_paused").stdout.strip()
    assert paused == "@agent_dash_paused 1"
    cmd = real_tmux("display-message", "-p", "-t", pane_id,
                    "#{pane_current_command}").stdout.strip()
    assert cmd in server.TMUX_SHELLS


def test_a_wsl_hosted_local_tab_uses_the_wsl_dashboard_path():
    """shell 是 WSL bash 的 local tab 上，刷新循环跑在 WSL 里：状态文件必须是
    /tmp/...，而不是 Windows 的 LOCK_DIR 路径（后者在 WSL 里不是同一个坐标）。"""
    expr = server._tmux_dash_expr({"id": TAB, "protocol": "local"},
                                  {"wsl": True}, OWNER)
    assert expr.startswith("/tmp/termius-mcp-dash-")
    assert ":" not in expr


# ---- 面板身份：owner + 工作窗口，与 tab id 无关 -----------------------------

def test_the_dashboard_file_is_stable_across_a_tab_reconnect():
    a = server._tmux_dash_expr({"id": "aaaaaaaa-0000", "protocol": "local"},
                               {"work_name": "cc-demo"}, OWNER)
    b = server._tmux_dash_expr({"id": "bbbbbbbb-0000", "protocol": "local"},
                               {"work_name": "cc-demo"}, OWNER)
    assert a == b                       # Termius 重连换 tab id，内容不归零
    assert "dash-v2-" in a


def test_each_work_window_gets_its_own_dashboard_file():
    first = server._tmux_dash_expr({"id": TAB, "protocol": "ssh"},
                                   {"work_name": "cc-demo"}, OWNER)
    second = server._tmux_dash_expr({"id": TAB, "protocol": "ssh"},
                                    {"work_name": "cc-demo-2"}, OWNER)
    assert first != second
    assert first.startswith("/tmp/termius-mcp-dash-v2-")


def test_the_canonical_dashboard_file_is_compared_in_its_own_window():
    panes = [pane("@0", "%0", state=DASH, cmd="sleep", dash="/tmp/w0",
                  dash_ver=server.TMUX_DASH_VER)]
    assert server._tmux_dash_repairs(
        [WORK], panes, OWNER, lambda name: "/tmp/w0") == []
    stale = [pane("@0", "%0", state=DASH, cmd="sleep", dash="/tmp/old",
                  dash_ver=server.TMUX_DASH_VER)]
    assert server._tmux_dash_repairs(
        [WORK], stale, OWNER, lambda name: "/tmp/w0") == [
        {"window": "@0", "pane": "%0", "split": None, "restart": True}]


def test_a_second_window_gets_no_dashboard_and_its_extra_one_is_reset():
    """新契约: 同一身份最多一个 dashboard；第二个窗口的 dashboard 复位成空闲格。"""
    second = win("@2", 2, "dsh-dash-unit-2")
    panes = [pane("@0", "%0", state=DASH, cmd="sleep", dash="/tmp/w0",
                  dash_ver=server.TMUX_DASH_VER),
             pane("@2", "%2", state=DASH, cmd="sleep", dash="/tmp/w2",
                  dash_ver=server.TMUX_DASH_VER)]
    assert server._tmux_dash_repairs(
        [WORK, second], panes, OWNER,
        lambda name: "/tmp/w0" if name == "dsh-dash-unit" else "/tmp/w2") == [
        {"window": "@2", "pane": "%2", "split": None, "restart": False,
         "reset": True}]


def test_a_second_window_without_a_dashboard_is_left_alone():
    """第二个窗口没有 dashboard 是正常状态：不补建、不改它的任务格。"""
    second = win("@2", 2, "dsh-dash-unit-2")
    panes = [pane("@0", "%0", state=DASH, cmd="sleep", dash="/tmp/w0",
                  dash_ver=server.TMUX_DASH_VER),
             pane("@2", "%2", left=0),
             pane("@2", "%3", left=41)]
    assert server._tmux_dash_repairs([WORK, second], panes, OWNER,
                                     "/tmp/w0") == []


def test_a_dashboard_left_in_a_later_window_moves_back_to_the_foremost():
    second = win("@2", 2, "dsh-dash-unit-2")
    panes = [pane("@0", "%0", left=0),
             pane("@0", "%1", left=41),
             pane("@2", "%2", state=DASH, cmd="sleep", dash="/tmp/w2",
                  dash_ver=server.TMUX_DASH_VER)]
    assert server._tmux_dash_repairs(
        [WORK, second], panes, OWNER,
        lambda name: "/tmp/w0" if name == "dsh-dash-unit" else "/tmp/w2") == [
        {"window": "@0", "pane": None, "split": "%0", "restart": False},
        {"window": "@2", "pane": "%2", "split": None, "restart": False,
         "reset": True}]


def test_resetting_an_extra_dashboard_never_touches_busy_user_or_foreign_panes():
    """旧状态收敛的硬约束：busy 任务、用户手开的 pane、别的 owner 都不动。"""
    second = win("@2", 2, "dsh-dash-unit-2")
    other = win("@4", 4, "cc-other", owner="cc/other")
    panes = [pane("@0", "%0", state=DASH, cmd="sleep", dash="/tmp/w0",
                  dash_ver=server.TMUX_DASH_VER),
             pane("@2", "%2", state=DASH, cmd="sleep", dash="/tmp/w2",
                  dash_ver=server.TMUX_DASH_VER),
             pane("@2", "%3", left=41),                  # busy 任务
             pane("@2", "%4", left=41, top=21, state=""),  # 用户手开
             pane("@4", "%40", state=DASH, cmd="sleep", owner="cc/other")]
    assert server._tmux_dash_repairs([WORK, second, other], panes, OWNER,
                                     "/tmp/w0") == [
        {"window": "@2", "pane": "%2", "split": None, "restart": False,
         "reset": True}]


def test_the_dashboard_follows_the_base_named_window_not_the_lowest_index():
    """需求：名字恰为 <prefix>-<tag> 的工作窗口优先于编号更小的窗口。"""
    early = win("@0", 1, "dsh-dash-unit-2")
    named = win("@5", 5, "dsh-dash-unit")
    panes = [pane("@0", "%0", state=DASH, cmd="sleep", dash="/tmp/old",
                  dash_ver=server.TMUX_DASH_VER),
             pane("@5", "%5", state=DASH, cmd="sleep", dash="/tmp/new",
                  dash_ver=server.TMUX_DASH_VER)]
    assert server._tmux_find_dashboard([early, named], panes, OWNER,
                                       "dsh-dash-unit")[0]["id"] == "@5"
    assert server._tmux_dash_repairs(
        [early, named], panes, OWNER, "/tmp/new", base="dsh-dash-unit") == [
        {"window": "@0", "pane": "%0", "split": None, "restart": False,
         "reset": True}]


def test_a_missing_dashboard_is_created_in_the_base_named_window_first():
    early = win("@0", 1, "dsh-dash-unit-2")
    named = win("@5", 5, "dsh-dash-unit")
    panes = [pane("@0", "%0"), pane("@5", "%5")]
    assert server._tmux_dash_repairs(
        [early, named], panes, OWNER, "/tmp/dash", base="dsh-dash-unit") == [
        {"window": "@5", "pane": None, "split": "%5", "restart": False}]


def test_a_borrowed_dashboard_is_not_duplicated():
    """降级路径借走唯一 dashboard 时，明知道它不在 dashboard 态也不再建一个。"""
    borrowed = pane("@0", "%1", state=server.TMUX_CONTROL_STATE, cmd="sh",
                    dash="/tmp/dash", borrowed="1", owner=OWNER)
    assert server._tmux_dash_repairs([WORK], [borrowed], OWNER, "/tmp/dash") == []


# ---- progress 的目标选择：不猜 active ---------------------------------------

def _dash_state(tab_id, dash_pane="%1"):
    server._write_tmux(tab_id, {"session": "agent", "owner": OWNER,
                                "work": {OWNER: {"work_name": "w"}},
                                "dashboard_pane": dash_pane})
    server._mark_opened(tab_id, tag=TAG)


class _SessionsPage:
    def __init__(self, sessions):
        self.sessions = sessions

    async def call(self, fn, *args):
        assert fn == "sessions"
        return self.sessions


def _session(tab_id, name, active=False):
    return {"id": tab_id, "name": name, "title": name, "protocol": "ssh",
            "active": active}


def test_dashboard_target_errors_and_lists_every_candidate_when_ambiguous(lockdir):
    a = "11111111-0000-0000-0000-000000000001"
    b = "22222222-0000-0000-0000-000000000002"
    c = "33333333-0000-0000-0000-000000000003"
    _dash_state(a, "%1")
    _dash_state(b, "%2")
    _dash_state(c, "")
    page = _SessionsPage([_session(a, "host-a", active=True),
                          _session(b, "host-b"), _session(c, "host-c")])
    s, err = run(server._dash_target(page, None, TAG))
    assert s is None
    assert "host-a" in err and "host-b" in err and "host-c" in err
    assert "有 dashboard" in err and "无 dashboard" in err
    assert "session=" in err


def test_dashboard_target_selects_the_only_tab_that_has_a_dashboard(lockdir):
    a = "11111111-0000-0000-0000-000000000001"
    b = "22222222-0000-0000-0000-000000000002"
    _dash_state(a, "%1")
    _dash_state(b, "")
    page = _SessionsPage([_session(a, "host-a"), _session(b, "host-b")])
    s, err = run(server._dash_target(page, None, TAG))
    assert err == "" and s["id"] == a


def test_dashboard_target_never_picks_a_user_tab_even_if_it_is_active(lockdir):
    own = "11111111-0000-0000-0000-000000000001"
    user = "99999999-0000-0000-0000-000000000009"
    _dash_state(own, "%1")
    page = _SessionsPage([_session(own, "own-host"),
                          _session(user, "user-tab", active=True)])
    s, err = run(server._dash_target(page, None, TAG))
    assert err == "" and s["id"] == own


def test_progress_with_several_panels_returns_the_candidate_list(monkeypatch,
                                                                lockdir):
    a = "11111111-0000-0000-0000-000000000001"
    b = "22222222-0000-0000-0000-000000000002"
    _dash_state(a, "%1")
    _dash_state(b, "%2")
    t1 = FakeTerm(a, name="host-a", protocol="ssh")
    t2 = FakeTerm(b, name="host-b", protocol="ssh")
    monkeypatch.setattr(server, "Page", lambda: FakeBridge([t1, t2]))
    monkeypatch.setenv("TERMIUS_TMUX", "auto")
    out = run(server.progress(stage="正在做事", session_tag=TAG))
    assert "host-a" in out and "host-b" in out
    assert "有 dashboard" in out and "session=" in out


# ---- run_on_host / run_script：远程主机的面板 -------------------------------

def test_the_command_summary_masks_secret_values_and_truncates():
    text = server._dash_command_summary(
        "mysql --password=hunter2 --token abcdef TOKEN=xyz secret: s3cr3t "
        "api_key=k1 key=v1 --apikey 'q q'")
    for secret in ("hunter2", "abcdef", "xyz", "s3cr3t", "k1", "v1", "q q"):
        assert secret not in text, (secret, text)
    assert "***" in text
    long = server._dash_command_summary("x" * 200)
    assert len(long) <= 81 and long.endswith("…")


def test_a_host_dashboard_update_is_skipped_without_the_out_of_band_channel(
        monkeypatch, lockdir):
    server._write_tmux(TAB, {"session": "agent", "owner": OWNER,
                             "work_name": "dsh-dash-unit"})

    async def no_oob(p, s, tm):
        return None, "exec unavailable"

    monkeypatch.setattr(server, "_tmux_oob_ready", no_oob)
    out = run(server._dash_action_for_tab(
        None, {"id": TAB, "name": "h1"}, TAG, note="echo hi"))
    assert "带外通道不可用" in out and "跳过" in out


def test_a_host_dashboard_update_writes_the_summary_through_oob(monkeypatch,
                                                                lockdir):
    server._write_tmux(TAB, {"session": "agent", "owner": OWNER,
                             "work_name": "dsh-dash-unit"})
    dash = pane("@0", "%1", state=DASH, cmd="sleep", owner=OWNER)
    seen = {}

    async def ready(p, s, tm):
        return "local", ""

    async def live(p, s, tm):
        return [WORK], [dash]

    async def write(p, s, tm, d, text, owner, window_name=None):
        seen["text"] = text
        seen["window_name"] = window_name
        return True, ""

    monkeypatch.setattr(server, "_tmux_oob_ready", ready)
    monkeypatch.setattr(server, "_tmux_live", live)
    monkeypatch.setattr(server, "_tmux_dash_write", write)
    out = run(server._dash_action_for_tab(
        None, {"id": TAB, "name": "h1"}, TAG, note="echo hi"))
    assert out == ""
    assert "echo hi" in seen["text"]
    assert seen["window_name"] == "dsh-dash-unit"


def test_run_on_host_carries_goal_and_stage_and_appends_the_panel_note(
        monkeypatch, lockdir):
    seen = {}

    async def one(name, command, timeout, sudo, claimed, opened, tag,
                  goal=None, stage=None):
        seen.update(goal=goal, stage=stage, tag=tag)
        s = {"id": "ffffffff-0000-0000-0000-0000000000ff", "name": name}
        return ({"status": "done", "rc": 0, "body": ["ok"]}, s,
                f"[{name}] 面板：带外通道不可用，已跳过 dashboard 更新")

    monkeypatch.setattr(server, "_run_one_host", one)
    out = run(server.run_on_host("h1", "echo hi", goal="目标", stage="阶段",
                                 session_tag="dash-unit"))
    assert seen["goal"] == "目标" and seen["stage"] == "阶段"
    assert "面板：带外通道不可用" in out
    assert "ok" in out


# ---- GC：老格式短宽限，新格式 24h --------------------------------------------

def test_the_dash_gc_gives_old_format_files_a_short_grace(tmp_path):
    sh = _sh()
    legacy_recent = tmp_path / "termius-mcp-dash-dsh-x-111111111111"
    legacy_old = tmp_path / "termius-mcp-dash-dsh-x-222222222222"
    v2_old = tmp_path / "termius-mcp-dash-v2-dsh-x-333333333333"
    v2_fresh = tmp_path / "termius-mcp-dash-v2-dsh-x-444444444444"
    for f in (legacy_recent, legacy_old, v2_old, v2_fresh):
        f.write_text("x")
    now = time.time()
    os.utime(legacy_recent, (now - 1800, now - 1800))       # 30 min
    os.utime(legacy_old, (now - 2 * 3600, now - 2 * 3600))  # 2 h
    os.utime(v2_old, (now - 2 * 86400, now - 2 * 86400))    # 2 days
    script = server._tmux_dash_gc_script(tmp_path.as_posix())
    subprocess.run([sh, "-c", script], capture_output=True, text=True,
                   encoding="utf-8", errors="replace", timeout=20)
    assert legacy_recent.exists()       # 部署/重启宽限期内不删
    assert not legacy_old.exists()      # 老格式一小时后就清
    assert not v2_old.exists()          # 新格式仍按 24h
    assert v2_fresh.exists()


# ---- kcctl：命令提示符前置检查 + 失败回滚 -----------------------------------

class _CmdPage:
    """read() returns the scripted prompt lines (last one repeats); input() records."""

    def __init__(self, prompts):
        self.prompts = list(prompts)
        self.inputs = []
        self.reads = 0

    async def call(self, fn, *args):
        if fn == "read":
            line = self.prompts[min(self.reads, len(self.prompts) - 1)]
            self.reads += 1
            return {"lines": [line, "[[KCTMUX]]>>KC:work<<>>KCP:%0<<"],
                    "prompt_line": line, "before_cursor": line, "cursor_row": 0}
        if fn == "input":
            self.inputs.append(args[1])
            return True
        raise AssertionError(fn)


def test_command_mode_clears_a_stuck_tmux_prompt_before_typing():
    page = _CmdPage([":select-window -t @1", "me@box % "])
    run(server._tmux_command_mode(page, {"id": TAB}, {"prefix": "C-b"},
                                  "select-pane -t %1"))
    assert page.inputs[0] == "\x1b"                 # 先取消残留的命令提示符
    assert "select-pane -t %1" in page.inputs
    assert page.inputs[-1] == "\r"


def test_command_mode_refuses_to_type_when_the_prompt_cannot_be_cleared():
    page = _CmdPage([":stuck-prompt"])
    with pytest.raises(RuntimeError, match="命令提示符"):
        run(server._tmux_command_mode(page, {"id": TAB}, {"prefix": "C-b"},
                                      "select-pane -t %1"))
    assert page.inputs == ["\x1b"]                  # 只发了 Esc，没有叠字符


def test_create_control_rolls_back_a_window_it_could_not_confirm(monkeypatch):
    monkeypatch.setattr(server, "TMUX_SWITCH_WAIT", 0.1)
    page = _CmdPage(["me@box % "])
    tm = {"prefix": "C-b", "owner": OWNER}
    with pytest.raises(RuntimeError, match="已尝试删除该窗口"):
        run(server._tmux_create_control(page, {"id": TAB}, tm))
    assert any("kill-window -t kcctl-" in x for x in page.inputs)
