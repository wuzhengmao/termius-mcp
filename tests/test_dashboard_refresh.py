"""Automatic dashboard refresh (run_script / run_on_host) must not wipe a task list.

The state file holds rendered text, so these tests drive the real filesystem through
the local path and a fake out-of-band channel for the remote path.
"""
from pathlib import Path

import server
from conftest import run

TAB = "eeee5555-0000-0000-0000-0000000000ee"
TAG = "refresh-unit"
OWNER = "cc/" + TAG
DASH = server.TMUX_DASHBOARD_STATE

TASKS = [
    {"title": "已完成子任务甲", "status": "done", "summary": "要点甲",
     "steps": [{"text": "已完成的步骤不该出现", "status": "done"}]},
    {"title": "进行中子任务乙", "status": "doing",
     "steps": [{"text": "正在跑的步骤", "status": "doing"},
               {"text": "还没跑的步骤", "status": "todo"}]},
    {"title": "待办子任务丙", "status": "todo"},
]


def win(wid="@0", index=1, name="cc-refresh-unit"):
    return {"id": wid, "index": str(index), "name": name,
            "kind": server.TMUX_WORK_KIND, "owner": OWNER}


def pane(wid="@0", pid="%1", state=DASH, cmd="sleep", dash="", paused=""):
    return {"window": wid, "id": pid, "index": "0", "cmd": cmd, "mode": "0",
            "state": state, "since": 1.0, "task": "", "left": 0, "top": 0,
            "width": 80, "height": 40, "owner": OWNER, "dash": dash,
            "dash_ver": "", "borrowed": "", "paused": paused}


def _tm():
    return {"session": "agent", "owner": OWNER, "tag": TAG, "temp": False,
            "work_name": "cc-refresh-unit", "work_base": "cc-refresh-unit",
            "prefix": "C-b", "version": "tmux test"}


def _env(monkeypatch, protocol="local", write=None):
    """Patch the snapshot/probe seams; leave the state file itself real."""
    tm = _tm()
    s = {"id": TAB, "name": "h1", "protocol": protocol}
    expr = server._tmux_dash_expr(s, tm, OWNER)
    dash = pane(dash=expr)
    seen = {"expr": expr, "dash": dash}

    async def ready(p, sess, t):
        return "local", ""

    async def live(p, sess, t):
        return [win()], [dash]

    monkeypatch.setenv("TERMIUS_TMUX", "auto")
    monkeypatch.setattr(server, "_read_tmux", lambda tab_id, tag=None: tm)
    monkeypatch.setattr(server, "_tmux_oob_ready", ready)
    monkeypatch.setattr(server, "_tmux_live", live)
    if write is not None:
        monkeypatch.setattr(server, "_tmux_dash_write", write)
    return s, seen


def _render(width=79, note="旧备注", updated="2026-01-01 00:00:00"):
    return server._dashboard_render(
        "端到端目标", TASKS, note, width=width, height=40, updated=updated,
        who=OWNER)


def test_auto_refresh_keeps_the_subtask_list_and_every_title(monkeypatch, lockdir):
    s, seen = _env(monkeypatch)
    Path(seen["expr"]).write_text(_render(), encoding="utf-8")

    out = run(server._dash_action_for_tab(None, s, TAG, note="bash deploy.sh"))

    assert out == ""
    text = Path(seen["expr"]).read_text(encoding="utf-8")
    assert "子任务:" in text.splitlines()
    for task in TASKS:
        assert task["title"] in text, task["title"]
    assert "要点甲" in text
    assert "正在跑的步骤" in text and "还没跑的步骤" in text
    assert "✅" in text and "▶" in text and "⬜" in text
    # 只换了尾部：正文逐字节保留，旧备注被新的命令摘要取代，时间戳前进。
    assert text.split("\n最近: ")[0] == _render().split("\n最近: ")[0]
    assert "bash deploy.sh" in text
    assert "旧备注" not in text
    assert "2026-01-01 00:00:00" not in text


def test_auto_refresh_never_prints_the_task_list_not_ready_footer(monkeypatch,
                                                                 lockdir):
    s, seen = _env(monkeypatch)
    Path(seen["expr"]).write_text(_render(), encoding="utf-8")

    run(server._dash_action_for_tab(None, s, TAG, note="git status"))

    text = Path(seen["expr"]).read_text(encoding="utf-8")
    assert "任务清单尚未生成" not in text
    assert server.DASH_END_MARK not in text


def test_auto_refresh_still_renders_the_preliminary_panel_without_a_task_list(
        monkeypatch, lockdir):
    s, seen = _env(monkeypatch)                 # 状态文件从未存在

    out = run(server._dash_action_for_tab(None, s, TAG, note="echo hi"))

    assert out == ""
    text = Path(seen["expr"]).read_text(encoding="utf-8")
    assert "子任务:" not in text.splitlines()
    assert "任务清单尚未生成" in text
    assert "echo hi" in text


def test_auto_refresh_replaces_an_existing_preliminary_panel_with_a_new_one(
        monkeypatch, lockdir):
    s, seen = _env(monkeypatch)
    old = server._dashboard_render(None, [], None, width=79, updated="t1",
                                   who=OWNER, stage="旧阶段", activity=["旧动作"])
    Path(seen["expr"]).write_text(old, encoding="utf-8")

    run(server._dash_action_for_tab(None, s, TAG, note="npm test"))

    text = Path(seen["expr"]).read_text(encoding="utf-8")
    assert "子任务:" not in text.splitlines()
    assert "任务清单尚未生成" in text and "npm test" in text
    assert "旧阶段" not in text and "旧动作" not in text


def test_auto_refresh_does_not_touch_a_finished_panel(monkeypatch, lockdir):
    s, seen = _env(monkeypatch)
    done = server._dashboard_render(
        None, [{"title": "甲", "status": "done", "summary": "A"},
               {"title": "乙", "status": "done", "summary": "B"}],
        None, width=79, updated="t", who=OWNER)
    assert done.splitlines()[-1] == server.DASH_END_MARK
    Path(seen["expr"]).write_text(done, encoding="utf-8")

    async def resume(p, sess, tm, d, now):
        raise AssertionError("a finished panel must not be resumed")

    monkeypatch.setattr(server, "_tmux_dash_resume", resume)
    out = run(server._dash_action_for_tab(None, s, TAG, note="echo hi"))

    assert out == ""
    assert Path(seen["expr"]).read_text(encoding="utf-8") == done


def test_auto_refresh_skips_when_the_existing_panel_cannot_be_read(monkeypatch,
                                                                  lockdir):
    s, seen = _env(monkeypatch)

    async def no_write(*args, **kwargs):
        raise AssertionError("an unreadable panel must not be overwritten")

    monkeypatch.setattr(server, "_tmux_dash_write", no_write)
    Path(seen["expr"]).mkdir()                 # a directory, not a panel file

    out = run(server._dash_action_for_tab(None, s, TAG, note="echo hi"))

    assert "已跳过更新" in out


def test_remote_auto_refresh_reads_the_panel_through_the_out_of_band_channel(
        monkeypatch, lockdir):
    written = {}
    old = server._dashboard_render("远程目标", TASKS, "旧备注", width=79,
                                   updated="t0", who=OWNER)

    async def oob(p, s, tm, script, timeout):
        assert "cat" in script
        return {"status": "done", "rc": 0,
                "body": old.rstrip("\n").splitlines()}

    async def write(p, s, tm, d, text, owner, window_name=None):
        written["text"] = text
        written["window_name"] = window_name
        return True, ""

    s, seen = _env(monkeypatch, protocol="ssh", write=write)
    monkeypatch.setattr(server, "_tmux_oob_run", oob)

    out = run(server._dash_action_for_tab(None, s, TAG, note="make -j8"))

    assert out == ""
    text = written["text"]
    assert "子任务:" in text.splitlines()
    for task in TASKS:
        assert task["title"] in text
    assert "make -j8" in text and "旧备注" not in text
    assert "任务清单尚未生成" not in text


def test_patch_footer_replaces_a_wrapped_note_without_leaving_fragments():
    old = _render(width=40, note="很长的旧备注" * 20)
    patched = server._dashboard_patch_footer(old, "新的备注", width=40)

    assert patched is not None
    assert "很长的旧备注" not in patched
    assert patched.count("最近: ") == 1
    assert "新的备注" in patched
    assert all(server._disp_width(line) <= 40
               for line in patched.splitlines())


def test_patch_footer_declines_preliminary_and_finished_panels():
    prelim = server._dashboard_render(None, [], None, width=79, who=OWNER,
                                      stage="调查中")
    finished = server._dashboard_render(
        None, [{"title": "甲", "status": "done", "summary": "A"}],
        None, width=79, who=OWNER)
    assert server._dashboard_patch_footer(prelim, "x") is None
    assert server._dashboard_patch_footer(finished, "x") is None


def test_patch_footer_without_a_note_keeps_the_old_note_and_only_moves_the_clock():
    old = _render(updated="2026-01-01 00:00:00")
    patched = server._dashboard_patch_footer(old, None, width=79,
                                             updated="2026-01-02 00:00:00")
    assert patched is not None
    assert "旧备注" in patched
    assert "2026-01-01 00:00:00" not in patched
    assert "2026-01-02 00:00:00" in patched