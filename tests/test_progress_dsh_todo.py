"""DSH todo 同源：文件读取、三档优先级、来源标注与「读不到不清空」。

这些测试只用 server.py 的公开/半公开辅助与既有 dashboard 夹具，不连 Termius。
Node 侧写文件的行为由 plugins/deepseek-harness/tests/todo-source.test.mjs 覆盖。
"""
import json
import time
from pathlib import Path

import pytest

import server
from conftest import run
from test_dashboard import TAG as DASH_TAG, _progress_env
from test_dashboard_refresh import (OWNER as REFRESH_OWNER, TAG as REFRESH_TAG,
                                    TASKS as REFRESH_TASKS, _env, _render)


@pytest.fixture(autouse=True)
def _stable_client_prefix(monkeypatch):
    monkeypatch.setenv("TERMIUS_CLIENT", "dsh")
    monkeypatch.delenv("TERMIUS_TODO_DIR", raising=False)


def write_todo(todo_dir, tag, todos, *, updated_at=None, raw=None):
    """写一份 dsh-todo-<tag>.json；raw 用来构造损坏内容。"""
    directory = Path(todo_dir)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"dsh-todo-{tag}.json"
    if raw is not None:
        path.write_text(raw, encoding="utf-8")
        return path
    payload = {
        "version": 1,
        "tag": tag,
        "cwd": r"D:\git\termius-mcp",
        "sessionId": "session-test",
        "updatedAt": int((updated_at if updated_at is not None
                          else time.time()) * 1000),
        "todos": todos,
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def dsh_todos():
    return [
        {"content": "已完成甲", "status": "completed"},
        {"content": "进行中乙", "status": "in_progress"},
        {"content": "待办丙", "status": "pending"},
    ]


# ---- §3.2 tag 归一化：与 Node 侧硬编码表必须一致 ---------------------------

@pytest.mark.parametrize("raw,expected", [
    ("default-workspace", "default-workspace"),
    ("termius-mcp", "termius-mcp"),
    ("a b", "a-b"),
    ("../../etc", "etc"),
    ("视觉需求", None),
    ("a" * 100, "a" * 32),
    ("---...", None),
    ("..", None),
    (".hidden", "hidden"),
    ("a/b\\c", "a-b-c"),
])
def test_tag_normalization_matches_the_javascript_table(raw, expected):
    assert server._sanitize_session_tag(raw) == expected


# ---- §3.5 读取层：状态映射、TTL、损坏、空、超长 ---------------------------

def test_read_maps_dsh_statuses_and_labels_freshness(tmp_path, monkeypatch):
    monkeypatch.setenv("TERMIUS_TODO_DIR", str(tmp_path))
    now = 1_800_000_000.0
    write_todo(tmp_path, DASH_TAG, dsh_todos(), updated_at=now - 180)

    tasks, label = server._read_dsh_todos(DASH_TAG, now=now)

    assert [t["status"] for t in tasks] == ["done", "doing", "todo"]
    assert [t["title"] for t in tasks] == ["已完成甲", "进行中乙", "待办丙"]
    assert label == "DSH todo · 3 分钟前"


def test_read_treats_missing_and_expired_as_no_data_without_deleting(
        tmp_path, monkeypatch):
    monkeypatch.setenv("TERMIUS_TODO_DIR", str(tmp_path))
    assert server._read_dsh_todos(DASH_TAG) == (None, "")

    path = write_todo(tmp_path, DASH_TAG, dsh_todos(),
                      updated_at=time.time() - 7 * 3600)
    assert server._read_dsh_todos(DASH_TAG) == (None, "")
    assert path.exists()                    # 过期只视为无效，由写方覆盖


@pytest.mark.parametrize("raw", [
    "{not json",
    "[]",
    json.dumps({"version": 1, "updatedAt": int(time.time() * 1000), "todos": []}),
    json.dumps({"version": 1, "updatedAt": int(time.time() * 1000),
                "todos": [{"content": "缺状态"}]}),
    json.dumps({"version": 1, "updatedAt": int(time.time() * 1000),
                "todos": [{"content": "坏状态", "status": "unknown"}]}),
    json.dumps({"version": 1, "updatedAt": "yesterday",
                "todos": dsh_todos()}),
    json.dumps({"version": 1, "updatedAt": int(time.time() * 1000),
                "todos": [{"content": f"t{i}", "status": "pending"}
                          for i in range(41)]}),
])
def test_read_treats_malformed_empty_and_oversized_as_invalid(tmp_path,
                                                              monkeypatch, raw):
    monkeypatch.setenv("TERMIUS_TODO_DIR", str(tmp_path))
    write_todo(tmp_path, DASH_TAG, None, raw=raw)
    tasks, label = server._read_dsh_todos(DASH_TAG)
    assert tasks is None
    assert label == "DSH todo 文件无法解析"


def test_read_treats_an_oversized_file_as_invalid(tmp_path, monkeypatch):
    monkeypatch.setenv("TERMIUS_TODO_DIR", str(tmp_path))
    path = tmp_path / f"dsh-todo-{DASH_TAG}.json"
    path.write_text("x" * (server.DSH_TODO_MAX_BYTES + 1), encoding="utf-8")
    assert server._read_dsh_todos(DASH_TAG) == (None, "DSH todo 文件无法解析")


# ---- §3.5 三档优先级：DSH / 显式 tasks / 现状 ------------------------------

def test_progress_without_tasks_uses_dsh_and_labels_the_source(
        monkeypatch, lockdir, tmp_path):
    expr, _calls = _progress_env(monkeypatch, lockdir)
    monkeypatch.setenv("TERMIUS_TODO_DIR", str(tmp_path))
    write_todo(tmp_path, DASH_TAG, dsh_todos(), updated_at=time.time() - 180)

    out = run(server.progress(note="自动来源", session_tag=DASH_TAG))

    text = Path(expr).read_text(encoding="utf-8")
    assert "子任务 (DSH todo · 3 分钟前)" in text
    assert "已完成甲" in text and "✅" in text
    assert "进行中乙" in text and "▶" in text
    assert "待办丙" in text and "⬜" in text
    assert "任务清单尚未生成" not in text
    assert "自动来源" in text
    assert "面板已更新" in out


def test_explicit_tasks_win_over_dsh_and_stay_unmarked(monkeypatch, lockdir,
                                                        tmp_path):
    expr, _calls = _progress_env(monkeypatch, lockdir)
    monkeypatch.setenv("TERMIUS_TODO_DIR", str(tmp_path))
    write_todo(tmp_path, DASH_TAG, dsh_todos())

    run(server.progress(
        tasks=[{"title": "手动甲", "status": "doing"}],
        note="手动", session_tag=DASH_TAG))

    text = Path(expr).read_text(encoding="utf-8")
    assert "手动甲" in text
    assert "已完成甲" not in text
    assert "DSH todo" not in text
    assert "子任务:" in text.splitlines()


def test_title_plus_steps_short_form_does_not_read_dsh(monkeypatch, lockdir,
                                                        tmp_path):
    expr, _calls = _progress_env(monkeypatch, lockdir)
    monkeypatch.setenv("TERMIUS_TODO_DIR", str(tmp_path))
    write_todo(tmp_path, DASH_TAG, dsh_todos())

    run(server.progress("旧形态任务", steps=["第一步"], session_tag=DASH_TAG))

    text = Path(expr).read_text(encoding="utf-8")
    assert "旧形态任务" in text and "第一步" in text
    assert "已完成甲" not in text and "DSH todo" not in text


def test_expired_dsh_falls_back_to_preliminary_and_is_not_deleted(
        monkeypatch, lockdir, tmp_path):
    expr, _calls = _progress_env(monkeypatch, lockdir)
    monkeypatch.setenv("TERMIUS_TODO_DIR", str(tmp_path))
    path = write_todo(tmp_path, DASH_TAG, dsh_todos(),
                      updated_at=time.time() - 7 * 3600)

    run(server.progress(stage="正在调查", session_tag=DASH_TAG))

    text = Path(expr).read_text(encoding="utf-8")
    assert "正在调查" in text
    assert "已完成甲" not in text
    assert "子任务:" not in text
    assert path.exists()


def test_corrupt_dsh_is_reported_in_progress_but_does_not_crash(
        monkeypatch, lockdir, tmp_path):
    expr, _calls = _progress_env(monkeypatch, lockdir)
    monkeypatch.setenv("TERMIUS_TODO_DIR", str(tmp_path))
    write_todo(tmp_path, DASH_TAG, None, raw="{not json")

    out = run(server.progress(stage="正在调查", session_tag=DASH_TAG))

    text = Path(expr).read_text(encoding="utf-8")
    assert "正在调查" in text
    assert "任务清单尚未生成" in text
    assert "DSH todo 文件无法解析" in out


def test_corrupt_dsh_without_any_other_content_raises_a_useful_error(
        monkeypatch, lockdir, tmp_path):
    _progress_env(monkeypatch, lockdir)
    monkeypatch.setenv("TERMIUS_TODO_DIR", str(tmp_path))
    write_todo(tmp_path, DASH_TAG, None, raw="{not json")

    with pytest.raises(ValueError, match="DSH todo 文件无法解析"):
        run(server.progress(session_tag=DASH_TAG))


def test_missing_dsh_keeps_the_existing_panel_via_automatic_refresh(
        monkeypatch, lockdir, tmp_path):
    """§3.5 第 3 档：没有可用文件时自动刷新保持已有清单，不清空。"""
    s, seen = _env(monkeypatch)
    Path(seen["expr"]).write_text(_render(), encoding="utf-8")
    monkeypatch.setenv("TERMIUS_TODO_DIR", str(tmp_path))

    out = run(server._dash_action_for_tab(None, s, REFRESH_TAG,
                                         note="bash deploy.sh"))

    assert out == ""
    text = Path(seen["expr"]).read_text(encoding="utf-8")
    for task in REFRESH_TASKS:
        assert task["title"] in text
    assert "bash deploy.sh" in text
    assert "更新: " in text


# ---- §3.6 来源标注与自动刷新 ----------------------------------------------

def test_patch_footer_accepts_a_dsh_source_header():
    text = server._dashboard_render(
        "目标", [{"title": "任务", "status": "doing", "summary": "", "steps": []}],
        "旧备注", width=80, updated="t", source="DSH todo · 3 分钟前")
    patched = server._dashboard_patch_footer(text, "新备注", width=80, updated="t2")
    assert patched is not None
    assert "子任务 (DSH todo · 3 分钟前)" in patched.splitlines()
    assert "任务" in patched and "新备注" in patched and "旧备注" not in patched


def test_automatic_refresh_turns_a_preliminary_panel_into_a_dsh_panel(
        monkeypatch, lockdir, tmp_path):
    s, seen = _env(monkeypatch)
    preliminary = server._dashboard_render(
        "目标", [], None, width=79, height=40, updated="t", who=REFRESH_OWNER,
        stage="正在调查", activity=["读取 server.py"])
    Path(seen["expr"]).write_text(preliminary, encoding="utf-8")
    monkeypatch.setenv("TERMIUS_TODO_DIR", str(tmp_path))
    write_todo(tmp_path, REFRESH_TAG, dsh_todos(),
               updated_at=time.time() - 180)

    run(server._dash_action_for_tab(None, s, REFRESH_TAG, note="bash deploy.sh"))

    text = Path(seen["expr"]).read_text(encoding="utf-8")
    assert "总目标: 目标" in text
    assert "子任务 (DSH todo · 3 分钟前)" in text
    assert "已完成甲" in text and "进行中乙" in text
    assert "正在调查" not in text and "读取 server.py" not in text
    assert "bash deploy.sh" in text


def test_automatic_refresh_turns_a_waiting_placeholder_into_a_dsh_panel(
        monkeypatch, lockdir, tmp_path):
    """"子任务: (等待 progress 更新…)" 不是 manual 清单，不能被当成手动覆盖。"""
    s, seen = _env(monkeypatch)
    waiting = server._dashboard_render(
        "目标", [], None, width=79, height=40, updated="t", who=REFRESH_OWNER)
    assert "等待 progress 更新" in waiting
    Path(seen["expr"]).write_text(waiting, encoding="utf-8")
    monkeypatch.setenv("TERMIUS_TODO_DIR", str(tmp_path))
    write_todo(tmp_path, REFRESH_TAG, dsh_todos())

    run(server._dash_action_for_tab(None, s, REFRESH_TAG, note="bash deploy.sh"))

    text = Path(seen["expr"]).read_text(encoding="utf-8")
    assert "子任务 (DSH todo · 刚刚)" in text
    assert "已完成甲" in text
    assert "等待 progress 更新" not in text


def test_automatic_refresh_updates_an_existing_dsh_panel(
        monkeypatch, lockdir, tmp_path):
    s, seen = _env(monkeypatch)
    old = server._dashboard_render(
        "目标", [{"title": "旧任务", "status": "doing", "summary": "", "steps": []}],
        None, width=79, height=40, updated="t", who=REFRESH_OWNER,
        source="DSH todo · 10 分钟前")
    Path(seen["expr"]).write_text(old, encoding="utf-8")
    monkeypatch.setenv("TERMIUS_TODO_DIR", str(tmp_path))
    write_todo(tmp_path, REFRESH_TAG, dsh_todos(),
               updated_at=time.time() - 60)

    run(server._dash_action_for_tab(None, s, REFRESH_TAG, note="bash deploy.sh"))

    text = Path(seen["expr"]).read_text(encoding="utf-8")
    assert "旧任务" not in text
    assert "已完成甲" in text and "进行中乙" in text
    assert "子任务 (DSH todo · 1 分钟前)" in text


def test_automatic_refresh_does_not_overwrite_a_manual_panel(
        monkeypatch, lockdir, tmp_path):
    """手动 tasks 覆盖自动：自动刷新只换 footer，不改写手动清单。"""
    s, seen = _env(monkeypatch)
    Path(seen["expr"]).write_text(_render(), encoding="utf-8")
    monkeypatch.setenv("TERMIUS_TODO_DIR", str(tmp_path))
    write_todo(tmp_path, REFRESH_TAG,
               [{"content": "自动任务", "status": "pending"}])

    run(server._dash_action_for_tab(None, s, REFRESH_TAG, note="bash deploy.sh"))

    text = Path(seen["expr"]).read_text(encoding="utf-8")
    assert "自动任务" not in text
    for task in REFRESH_TASKS:
        assert task["title"] in text
    assert "bash deploy.sh" in text