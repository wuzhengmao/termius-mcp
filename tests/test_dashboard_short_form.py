"""progress 短格式：保留总目标与子任务清单，作为独立「正在做」段落追加。

对应本轮需求的第 1–8、10、11 条；第 9 条（首次调用保持老行为）由
test_dashboard.py::test_the_old_title_plus_steps_form_is_one_doing_task 继续覆盖。
"""
import json
import re
import time
from pathlib import Path

import server
from conftest import run
from test_dashboard import OWNER, TAG, _progress_env
from test_dashboard_refresh import OWNER as REFRESH_OWNER
from test_dashboard_refresh import TAG as REFRESH_TAG
from test_dashboard_refresh import TASKS as REFRESH_TASKS
from test_dashboard_refresh import _env as refresh_env

GOAL = "端到端目标"
TASKS = [
    {"title": "已完成子任务甲", "status": "done", "summary": "要点甲",
     "steps": [{"text": "已完成步骤不该出现", "status": "done"}]},
    {"title": "进行中子任务乙", "status": "doing",
     "steps": [{"text": "正在跑的步骤", "status": "doing"},
               {"text": "还没跑的步骤", "status": "todo"}]},
    {"title": "待办子任务丙", "status": "todo"},
]
# _progress_env 的 dashboard 宽 60，渲染器再留一列。
WIDTH = 59
DONE_MARK = server.DASH_END_MARK


def seed(expr, tasks=TASKS, *, width=WIDTH, height=20):
    text = server._dashboard_render(
        GOAL, tasks, "旧备注", width=width, height=height,
        updated="2026-01-01 00:00:00", who=OWNER)
    Path(expr).write_text(text, encoding="utf-8")
    return text


def read(expr):
    return Path(expr).read_text(encoding="utf-8")


def body_of(text):
    """The rendered body above the footer (these fixtures always carry 最近:)."""
    return text.split("\n最近: ")[0]


def short(title, steps=None, **kwargs):
    return run(server.progress(title=title, steps=steps, session_tag=TAG, **kwargs))


# ---- 需求 1–4：保留目标与清单，段落固定文案、位置正确 ----------------------

def test_short_form_keeps_goal_and_task_list_and_appends_a_section(monkeypatch,
                                                                   lockdir):
    expr, _ = _progress_env(monkeypatch, lockdir)
    original = seed(expr)

    short("修复部署脚本",
          [{"text": "定位失败点", "status": "done"},
           {"text": "改脚本", "status": "doing", "note": "正在验证"}],
          note="新备注")

    text = read(expr)
    # 需求 2：正文（总目标 + 清单的标题/状态/summary/steps）逐字节保留。
    assert text.startswith(body_of(original))
    # 需求 1：总目标还在。
    assert "总目标: " + GOAL in text
    assert "要点甲" in text
    assert "正在跑的步骤" in text and "还没跑的步骤" in text
    assert "已完成步骤不该出现" not in text

    lines = text.splitlines()
    doing_at = next(i for i, ln in enumerate(lines)
                    if ln.startswith("正在做: "))
    recent_at = next(i for i, ln in enumerate(lines) if ln.startswith("最近: "))
    task_at = max(i for i, ln in enumerate(lines) if "待办子任务丙" in ln)
    # 需求 3：段落位于既有子任务段之后、最近之前。
    assert task_at < doing_at < recent_at
    # 需求 4：固定文案 + 与清单步骤一致的编号/图标。
    assert lines[doing_at] == "正在做: 修复部署脚本"
    section_steps = [ln for ln in lines[doing_at:recent_at]
                     if re.match(r"^\s{2}\d+\. [✅▶⬜]", ln)]
    assert len(section_steps) == 2
    assert section_steps[0].lstrip().startswith("1. ✅ 定位失败点")
    assert re.match(r"^2\. ▶\s+改脚本", section_steps[1].lstrip())
    assert "正在验证" in text
    assert "新备注" in text and "旧备注" not in text


# ---- 需求 5：重复短格式是替换，不是叠加 ------------------------------------

def test_repeated_short_form_replaces_the_single_section(monkeypatch, lockdir):
    expr, _ = _progress_env(monkeypatch, lockdir)
    seed(expr)

    short("第一段落", [{"text": "OLD_STEP_MARKER", "status": "doing"}])
    short("第二段落", [{"text": "NEW_STEP_MARKER", "status": "doing"}])

    text = read(expr)
    assert text.count("正在做: ") == 1
    assert "第二段落" in text and "第一段落" not in text
    assert "NEW_STEP_MARKER" in text and "OLD_STEP_MARKER" not in text


# ---- 需求 6：steps 全 done 时只删段落，目标与清单不动 ----------------------

def test_all_done_steps_remove_only_the_section(monkeypatch, lockdir):
    expr, _ = _progress_env(monkeypatch, lockdir)
    original = seed(expr)

    short("第一段落", [{"text": "STALE_SECTION_MARKER", "status": "doing"}])
    assert "STALE_SECTION_MARKER" in read(expr)

    short("收尾", [{"text": "完成", "status": "done"}])

    text = read(expr)
    assert "正在做" not in text
    assert "STALE_SECTION_MARKER" not in text
    # 正文恢复成原样：总目标、清单、summary、steps 都在。
    assert text.startswith(body_of(original))
    assert "总目标: " + GOAL in text
    assert "要点甲" in text and "正在跑的步骤" in text


# ---- 需求 7：显式 tasks 重绘，段落消失 ------------------------------------

def test_explicit_tasks_discard_the_section(monkeypatch, lockdir):
    expr, _ = _progress_env(monkeypatch, lockdir)
    seed(expr)
    short("进行中的段落", [{"text": "段落步骤", "status": "doing"}])
    assert "正在做" in read(expr)

    run(server.progress(
        tasks=[{"title": "新清单", "status": "doing", "steps": ["新步骤"]}],
        goal="新目标", session_tag=TAG))

    text = read(expr)
    assert "正在做" not in text
    assert "新清单" in text and "新步骤" in text
    assert "总目标: 新目标" in text
    assert "进行中子任务乙" not in text


# ---- 需求 8：自动刷新保留未结束段落，清掉已结束段落 ----------------------

def test_auto_refresh_keeps_an_unfinished_doing_section(monkeypatch, lockdir):
    s, seen = refresh_env(monkeypatch)
    doing = server._doing_section_lines(
        "启动服务", [{"text": "等待端口", "status": "doing"}], 79)
    old = server._dashboard_render(
        "端到端目标", REFRESH_TASKS, "旧备注", width=79, height=40,
        updated="t0", who=REFRESH_OWNER, doing=doing)
    Path(seen["expr"]).write_text(old, encoding="utf-8")

    out = run(server._dash_action_for_tab(None, s, REFRESH_TAG,
                                          note="bash deploy.sh"))

    assert out == ""
    text = Path(seen["expr"]).read_text(encoding="utf-8")
    assert "正在做: 启动服务" in text
    assert "等待端口" in text
    for task in REFRESH_TASKS:
        assert task["title"] in text
    assert "bash deploy.sh" in text and "旧备注" not in text


def test_auto_refresh_drops_a_finished_doing_section(monkeypatch, lockdir):
    s, seen = refresh_env(monkeypatch)
    doing = server._doing_section_lines(
        "收尾", [{"text": "已完成步骤", "status": "done"}], 79)
    old = server._dashboard_render(
        "端到端目标", REFRESH_TASKS, "旧备注", width=79, height=40,
        updated="t0", who=REFRESH_OWNER, doing=doing)
    Path(seen["expr"]).write_text(old, encoding="utf-8")

    run(server._dash_action_for_tab(None, s, REFRESH_TAG, note="git status"))

    text = Path(seen["expr"]).read_text(encoding="utf-8")
    assert "正在做" not in text and "已完成步骤" not in text
    for task in REFRESH_TASKS:
        assert task["title"] in text
    assert "git status" in text


def test_dsh_auto_refresh_carries_the_unfinished_section(monkeypatch, lockdir,
                                                         tmp_path):
    """DSH 路径会按 todo 文件重绘清单，未结束段落仍必须跨过这次重绘。"""
    s, seen = refresh_env(monkeypatch)
    monkeypatch.setenv("TERMIUS_TODO_DIR", str(tmp_path))
    (tmp_path / f"dsh-todo-{REFRESH_TAG}.json").write_text(json.dumps({
        "version": 1,
        "updatedAt": int(time.time() * 1000),
        "todos": [{"content": "DSH 任务", "status": "in_progress"}],
    }), encoding="utf-8")
    doing = server._doing_section_lines(
        "远程命令", [{"text": "跑着", "status": "doing"}], 79)
    old = server._dashboard_render(
        "端到端目标", [{"title": "旧清单", "status": "doing", "steps": []}], "旧备注",
        width=79, height=40, updated="t0", who=REFRESH_OWNER,
        source="DSH todo · 刚刚", doing=doing)
    Path(seen["expr"]).write_text(old, encoding="utf-8")

    run(server._dash_action_for_tab(None, s, REFRESH_TAG, note="make -j8"))

    text = Path(seen["expr"]).read_text(encoding="utf-8")
    assert "DSH 任务" in text
    assert "正在做: 远程命令" in text and "跑着" in text
    assert "make -j8" in text


# ---- 需求 10：上一轮已完成（END 标记）的旧面板不追加段落 -------------------

def test_a_finished_panel_starts_a_new_round_without_a_section(monkeypatch,
                                                               lockdir):
    expr, _ = _progress_env(monkeypatch, lockdir)
    finished = server._dashboard_render(
        GOAL,
        [{"title": "旧清单甲", "status": "done", "summary": "旧要点"}],
        None, width=WIDTH, height=20, updated="t", who=OWNER)
    assert finished.splitlines()[-1] == DONE_MARK
    Path(expr).write_text(finished, encoding="utf-8")

    short("新一轮工作", [{"text": "新步骤", "status": "doing"}])

    text = read(expr)
    assert DONE_MARK not in text
    assert "旧清单甲" not in text and "旧要点" not in text
    assert "正在做" not in text
    rows = [ln for ln in text.splitlines()
            if re.match(r"^  \d+\. [✅▶⬜]", ln)]
    assert len(rows) == 1 and "▶" in rows[0] and "新一轮工作" in rows[0]
    assert "总目标" not in text


# ---- 补充：既有预备面板的总目标也要保留 ------------------------------------

def test_short_form_keeps_the_goal_of_a_preliminary_panel(monkeypatch, lockdir):
    expr, _ = _progress_env(monkeypatch, lockdir)
    prelim = server._dashboard_render(
        GOAL, [], None, width=WIDTH, height=20, updated="t", who=OWNER,
        stage="旧阶段", activity=["旧动作"])
    Path(expr).write_text(prelim, encoding="utf-8")

    short("继续调查", [{"text": "读日志", "status": "doing"}])

    text = read(expr)
    assert "总目标: " + GOAL in text
    assert "正在做: 继续调查" in text and "读日志" in text
    assert "旧阶段" not in text and "旧动作" not in text
    assert "子任务:" not in text


# ---- 需求 11：高度不足时段落优先，先折叠已完成的子任务 --------------------

def test_height_folding_keeps_the_section_and_folds_done_tasks(monkeypatch,
                                                               lockdir):
    seen = {}
    expr, _ = _progress_env(monkeypatch, lockdir, seen=seen)
    seen["dash"]["height"] = 14
    tasks = [{"title": f"已完成{i}", "status": "done", "summary": f"要点{i}"}
             for i in range(1, 9)]
    tasks.append({"title": "进行中", "status": "doing",
                  "steps": [{"text": "跑着", "status": "doing"}]})
    old = server._dashboard_render(
        "目标", tasks, None, width=WIDTH, height=40, updated="t", who=OWNER)
    Path(expr).write_text(old, encoding="utf-8")

    short("高优先段落", [{"text": "段落步骤一", "status": "doing"},
                         {"text": "段落步骤二", "status": "todo"}])

    text = read(expr)
    assert "正在做: 高优先段落" in text
    assert "段落步骤一" in text and "段落步骤二" in text
    assert "进行中" in text and "跑着" in text
    assert re.search(r"另有 \d+ 个已完成子任务", text)
    assert "要点8" in text              # 最晚的已完成任务最后才折叠
    assert "要点1" not in text          # 最早的先折叠
    assert all(server._disp_width(line) <= WIDTH for line in text.splitlines())


def test_height_folding_never_treats_section_steps_as_subtasks(monkeypatch,
                                                               lockdir):
    """折完所有子任务后，段落里带 ✅ 的步骤不能被当成子任务继续折叠。"""
    seen = {}
    expr, _ = _progress_env(monkeypatch, lockdir, seen=seen)
    seen["dash"]["height"] = 8
    tasks = [{"title": f"已完成{i}", "status": "done", "summary": f"要点{i}"}
             for i in range(1, 4)]
    tasks.append({"title": "进行中", "status": "doing",
                  "steps": [{"text": "跑着", "status": "doing"}]})
    old = server._dashboard_render(
        "目标", tasks, None, width=WIDTH, height=40, updated="t", who=OWNER)
    Path(expr).write_text(old, encoding="utf-8")

    short("段落标题", [{"text": "段落完成步骤", "status": "done"},
                       {"text": "段落进行步骤", "status": "doing"}])

    text = read(expr)
    assert "正在做: 段落标题" in text
    assert "段落完成步骤" in text and "段落进行步骤" in text
    assert "进行中" in text and "跑着" in text
    assert "另有 3 个已完成子任务" in text


# ---- 补充：没有 steps 的段落仍算未结束，且能跨自动刷新 ---------------------

def test_a_section_without_steps_is_unfinished_and_survives_refresh(monkeypatch,
                                                                    lockdir):
    expr, _ = _progress_env(monkeypatch, lockdir)
    original = seed(expr)

    short("只有标题的段落")

    text = read(expr)
    assert "正在做: 只有标题的段落" in text
    assert text.startswith(body_of(original))

    s, seen = refresh_env(monkeypatch)
    doing = server._doing_section_lines("只有标题的刷新段落", [], 79)
    old = server._dashboard_render(
        "端到端目标", REFRESH_TASKS, "旧备注", width=79, height=40,
        updated="t0", who=REFRESH_OWNER, doing=doing)
    Path(seen["expr"]).write_text(old, encoding="utf-8")

    run(server._dash_action_for_tab(None, s, REFRESH_TAG, note="echo hi"))

    refreshed = Path(seen["expr"]).read_text(encoding="utf-8")
    assert "正在做: 只有标题的刷新段落" in refreshed
    assert "echo hi" in refreshed