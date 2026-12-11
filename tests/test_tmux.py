"""tmux 承载层：探测分支、控制窗安全切换、pane 分配/回收、只认 marker 的完成判据。

真实的 2×2 / 第 5 个窗口 / 切窗后不误投 / 复用不泄漏由 tests/tmux_live.py 用真 tmux
验证；这里用纯函数和假 Page 把每条安全规则钉住。
"""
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