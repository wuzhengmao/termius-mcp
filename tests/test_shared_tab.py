"""共享 tmux tab：状态分节、共享标题、跨身份复用、保护与降级。

每条断言对应决策表的一行。假 Termius 由 conftest 的 FakeBridge / FakeTerm 提供；
需要 tmux 证据的地方把带外通道和探测函数换成受控的假实现，测试本身不连 tmux。
"""
import json

import pytest

import server
from conftest import FakeBridge, FakeTerm, run

TAB = "aaaa1111-0000-0000-0000-0000000000aa"
TAB2 = "bbbb2222-0000-0000-0000-0000000000bb"
PLAIN_TAB = "cccc3333-0000-0000-0000-0000000000cc"


@pytest.fixture(autouse=True)
def _stable_client(monkeypatch):
    """模型里的客户端前缀固定为 cc，不受跑 pytest 的进程环境（CLAUDECODE）影响。"""
    monkeypatch.setenv("TERMIUS_CLIENT", "cc")


def tm_state(**extra):
    base = {"session": "agent", "prefix": "C-b", "version": "tmux 3.3a",
            "wsl": False, "shell_kind": "posix", "at": 1.0,
            "work_name": "cc-work", "work_base": "cc-work", "created": False,
            "control_name": None, "control_window": None, "control_index": None,
            "control_pane": None, "control_rect": None}
    base.update(extra)
    return base


def local_scope():
    return {"scope": "local", "host_local_id": None, "address": None, "label": None}


def host_scope(address="10.0.0.1", label="web-1", local_id=7):
    return {"scope": "host", "host_local_id": local_id,
            "address": address, "label": label}


class SessionPage:
    """只有 sessions 的假 Page，用来测标题分配。"""

    def __init__(self, titles):
        self.titles = list(titles)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def call(self, fn, *args):
        assert fn == "sessions"
        return [{"id": f"tab-{i}", "title": title, "name": title}
                for i, title in enumerate(self.titles)]


class HostBridge(FakeBridge):
    """FakeBridge 加上一台保存主机：connectHost 只在真连接时才被记录。"""

    HOST = {"local_id": 7, "label": "web-1", "address": "10.0.0.1"}

    def __init__(self, terms):
        super().__init__(terms)
        self.connect_calls = []

    def _hosts(self):
        return [self.HOST]

    def _connectHost(self, ref, dry_run):
        if not dry_run:
            self.connect_calls.append(ref)
        return {"label": self.HOST["label"], "address": self.HOST["address"],
                "dry_run": bool(dry_run)}


def tmux_stack(monkeypatch, bridge, oob=("local", "")):
    """受控的 tmux 探测/配置/attach/带外实现，作用在给定的假 Page 上。"""

    async def ensure_shell(p, s):
        return {"kind": "posix"}

    async def plain(p, s, shell, script, timeout):
        return {"status": "done", "rc": 0,
                "body": ["KCTMUX v=tmux_3.3a|in=|w=0"]}

    async def pick(p, s, shell, tag, temp):
        return "agent", True, server._tmux_owner(tag, temp)

    async def configure(p, s, shell, sess, owner, exists, tag=None, temp=False):
        name = server._tmux_work_name(tag, temp)
        return {"session": sess, "owner": owner, "prefix": "C-b",
                "work_name": name, "work_base": name, "created": False,
                "control_name": None, "control_window": None,
                "control_index": None, "control_pane": None,
                "control_rect": None}

    async def attach(p, s, shell, tm):
        return True

    async def ready(p, s, tm):
        return oob

    monkeypatch.setattr(server, "_ensure_shell", ensure_shell)
    monkeypatch.setattr(server, "_tmux_plain_run", plain)
    monkeypatch.setattr(server, "_tmux_pick_session", pick)
    monkeypatch.setattr(server, "_tmux_configure", configure)
    monkeypatch.setattr(server, "_tmux_attach", attach)
    monkeypatch.setattr(server, "_tmux_oob_ready", ready)


def enter_bridge(monkeypatch, title="cc-work", oob=("local", "")):
    """一个本地 tab + 受控的 tmux 栈。"""
    term = FakeTerm(TAB, name=title, protocol="local", prompt="me@box %")
    bridge = FakeBridge([term])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    monkeypatch.setenv("TERMIUS_TMUX", "auto")
    tmux_stack(monkeypatch, bridge, oob)
    return bridge, term


# ---- A. 状态按身份分节 ------------------------------------------------------

def test_state_keeps_one_section_per_identity(lockdir):
    one = server._tmux_owner("one", False)
    two = server._tmux_owner("two", False)
    server._write_tmux(TAB, tm_state(owner=one, tag="one", work_name="cc-one"))
    server._write_tmux(TAB, tm_state(owner=two, tag="two", work_name="cc-two"))

    raw = json.loads(server._tmux_path(TAB).read_text())
    # 会话级字段只在顶层；身份字段只在 work 分节里。
    assert raw["session"] == "agent" and raw["prefix"] == "C-b"
    assert "owner" not in raw and "work_name" not in raw and "tag" not in raw
    assert set(raw["work"]) == {one, two}
    assert raw["work"][one]["work_name"] == "cc-one"
    assert raw["work"][two]["tag"] == "two"

    assert server._read_tmux(TAB, "one")["work_name"] == "cc-one"
    assert server._read_tmux(TAB, "two")["owner"] == two
    assert server._read_tmux(TAB, "one")["session"] == "agent"
    # 多节又没有 tag：不猜是哪一节的。
    assert server._read_tmux(TAB) is None


def test_legacy_flat_state_is_still_readable(lockdir):
    tag = "legacy"
    flat = {"session": "agent", "prefix": "C-b",
            "owner": server._tmux_owner(tag, False), "tag": tag,
            "work_name": "cc-legacy", "temp": False, "version": "tmux 3.3a"}
    server._tmux_path(TAB).write_text(json.dumps(flat))

    assert server._read_tmux(TAB) == flat
    assert server._read_tmux(TAB, tag) == flat
    assert server._read_tmux(TAB, "another") is None


# ---- B. 共享标题 ------------------------------------------------------------

def test_shared_title_for_local_and_host_scope():
    assert server._shared_scope_title(local_scope()) == "tmux"
    assert server._shared_scope_title("local") == "tmux"
    assert server._shared_scope_title(host_scope()) == "tmux 10.0.0.1"
    # _resolve_ref 的 target 形状（没有 scope 键）也按主机处理。
    assert server._shared_scope_title({"local_id": 7, "address": "10.0.0.1",
                                       "label": "web-1"}) == "tmux 10.0.0.1"
    # 没有地址时用 label，slug 规则与 _base_tab_title 一致。
    assert server._shared_scope_title(host_scope(address=None, label="web 1")) \
        == "tmux web-1"
    long = server._shared_scope_title(
        host_scope(address="a" * 100, label="ignored"))
    assert long.startswith("tmux ") and len(long) <= 40


def test_shared_title_accepts_numeric_suffix():
    assert server._shared_title_matches("tmux", "tmux")
    assert server._shared_title_matches("tmux-2", "tmux")
    assert server._shared_title_matches("tmux-12", "tmux")
    assert not server._shared_title_matches("tmux-1", "tmux")
    assert not server._shared_title_matches("tmux-other", "tmux")
    assert server._shared_title_matches("tmux 10.0.0.1", "tmux 10.0.0.1")
    assert server._shared_title_matches("tmux 10.0.0.1-2", "tmux 10.0.0.1")
    assert not server._shared_title_matches("tmux-10.0.0.1", "tmux 10.0.0.1")

    assert run(server._next_shared_title(SessionPage([]), "tmux")) == "tmux"
    assert run(server._next_shared_title(SessionPage(["tmux"]), "tmux")) == "tmux-2"
    assert run(server._next_shared_title(
        SessionPage(["tmux", "tmux-2"]), "tmux")) == "tmux-3"


# ---- C. 成为共享 tab --------------------------------------------------------

def test_attach_renames_tab_and_writes_shared_record(monkeypatch, lockdir):
    bridge, _term = enter_bridge(monkeypatch, title="cc-work")
    s = {"id": TAB, "name": "cc-work", "title": "cc-work",
         "protocol": "local", "connected": True}

    run(server._tmux_enter_mode(bridge, s, "work", False, scope=local_scope()))

    assert bridge.titles[TAB] == "tmux"
    assert bridge.rename_calls[-1] == (TAB, "tmux")
    rec = server._read_shared(TAB)
    assert rec["scope"] == "local"
    assert rec["host_local_id"] is None and rec["address"] is None
    assert rec["title"] == "tmux"
    assert rec["token"] == server.OWNER["token"]
    assert rec["created"] > 0
    assert [(m["client"], m["tag"]) for m in rec["members"]] == [("cc", "work")]

    st = server._read_tmux(TAB, "work")
    assert st["owner"] == server._tmux_owner("work", False)
    assert st["work_name"] == "cc-work" and st["work_base"] == "cc-work"
    assert st["session"] == "agent" and st["prefix"] == "C-b"


def test_temp_tab_is_never_renamed_or_shared(monkeypatch, lockdir):
    bridge, _term = enter_bridge(monkeypatch, title="cc-work")
    s = {"id": TAB, "name": "cc-work", "title": "cc-work",
         "protocol": "local", "connected": True}

    run(server._tmux_enter_mode(bridge, s, "work", True, scope=local_scope()))

    assert server._read_shared(TAB) is None
    assert bridge.rename_calls == []
    assert not server._is_shared_tab(TAB)


def test_no_shared_record_when_out_of_band_unavailable(monkeypatch, lockdir):
    bridge, _term = enter_bridge(monkeypatch, title="cc-work",
                                 oob=(None, "no channel"))
    s = {"id": TAB, "name": "cc-work", "title": "cc-work",
         "protocol": "local", "connected": True}

    run(server._tmux_enter_mode(bridge, s, "work", False, scope=local_scope()))

    # attach 成功、状态有了，但没有共享标题就绝不写 .shared。
    assert server._read_tmux(TAB, "work") is not None
    assert server._read_shared(TAB) is None
    assert bridge.rename_calls == []


# ---- D. 归属与复用 ----------------------------------------------------------

def test_member_counts_as_owner(lockdir):
    server._shared_join(TAB, "teammate", local_scope(), "tmux", client="dsh")

    assert server._owns_tab({"id": TAB}, "teammate", client="dsh") is True
    assert server._owns_tab({"id": TAB}, "teammate", client="cc") is False
    assert server._owns_tab({"id": TAB}, None, client="dsh") is False


def test_lowest_numbered_shared_candidate_wins(monkeypatch, lockdir):
    """多个候选时按标题后缀取最小的：tmux 优先于 tmux-2。"""
    monkeypatch.setenv("TERMIUS_TMUX", "auto")
    server._shared_join(TAB, "other", local_scope(), "tmux-2", client="dsh")
    server._shared_join(PLAIN_TAB, "other", local_scope(), "tmux", client="dsh")
    sessions = [
        {"id": TAB, "name": "tmux-2", "title": "tmux-2", "protocol": "local",
         "connected": True},
        {"id": PLAIN_TAB, "name": "tmux", "title": "tmux", "protocol": "local",
         "connected": True},
    ]
    got = run(server._shared_candidate(None, sessions, local_scope(), None, None,
                                       "mine"))
    assert got["id"] == PLAIN_TAB


def test_second_identity_joins_shared_local_tab_without_opening(monkeypatch,
                                                               lockdir):
    term = FakeTerm(TAB, name="tmux", protocol="local", prompt="me@box %")
    bridge = FakeBridge([term])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    monkeypatch.setenv("TERMIUS_TMUX", "auto")
    server._write_tmux(TAB, tm_state(owner=server._tmux_owner("other", False),
                                     tag="other", work_name="cc-other"))
    server._shared_join(TAB, "other", local_scope(), "tmux", client="cc")

    opened = []

    def no_open():
        opened.append(1)
        raise AssertionError("openLocalTab must not be called to join a shared tab")
    monkeypatch.setattr(bridge, "_openLocalTab", no_open)

    async def ready(p, s, tm):
        return "local", ""
    monkeypatch.setattr(server, "_tmux_oob_ready", ready)

    out = run(server.open_local_tab(session_tag="mine"))

    assert opened == []
    assert term.sent == []                       # 加入不键入任何字符
    assert len(bridge.terms) == 1                # 没有新开 tab
    rec = server._read_shared(TAB)
    assert [(m["client"], m["tag"]) for m in rec["members"]] == [
        ("cc", "other"), ("cc", "mine")]
    own = server._read_tmux(TAB, "mine")
    assert own["work_base"] == "cc-mine"
    assert own["work_name"] == "cc-mine"
    assert server._mine(server._read_claim(TAB), "mine", client="cc")
    assert "reused existing tab" in out


def test_second_identity_joins_shared_host_tab(monkeypatch, lockdir):
    term = FakeTerm(TAB, name="tmux 10.0.0.1", protocol="ssh",
                    prompt="u@h $")
    term.host_local_id = 7
    bridge = HostBridge([term])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    monkeypatch.setenv("TERMIUS_TMUX", "auto")
    scope = host_scope()
    server._write_tmux(TAB, tm_state(owner=server._tmux_owner("other", False),
                                     tag="other", work_name="cc-other"))
    server._shared_join(TAB, "other", scope, "tmux 10.0.0.1", client="cc")

    async def ready(p, s, tm):
        return "ssh", ""
    monkeypatch.setattr(server, "_tmux_oob_ready", ready)

    out = run(server.connect_host("web-1", session_tag="mine"))

    assert bridge.connect_calls == []            # 没有真的 connectHost 开新 tab
    assert term.sent == []
    assert "reused existing tab" in out
    rec = server._read_shared(TAB)
    assert rec["scope"] == "host" and rec["address"] == "10.0.0.1"
    assert ("cc", "mine") in {(m["client"], m["tag"]) for m in rec["members"]}
    own = server._read_tmux(TAB, "mine")
    assert own["work_base"] == "cc-mine"
    assert server._mine(server._read_claim(TAB), "mine", client="cc")


def test_orphan_shared_tab_is_recovered_by_title(monkeypatch, lockdir):
    """Termius 重连后 id 变了：.shared / .tmux 都没了，只剩标题和还在跑的 tmux。"""
    term = FakeTerm(TAB, name="tmux", protocol="local", prompt="me@box %")
    term.lines = [f"{server.TMUX_STATUS_SENTINEL}>>KC:tmux<<>>KCP:%0<<"]
    bridge = FakeBridge([term])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    monkeypatch.setenv("TERMIUS_TMUX", "auto")

    async def oob_raw(p, s, tm, script, timeout, host_side=False):
        if "has-session" in script:
            return {"rc": 0, "lines": ["%0"]}
        if "show-options" in script:
            return {"rc": 0, "lines": ["prefix C-b", "tmux 3.3a"]}
        return {"rc": 0, "lines": ["%0"]}
    monkeypatch.setattr(server, "_tmux_oob_run_raw", oob_raw)

    opened = []

    def no_open():
        opened.append(1)
        raise AssertionError("an orphan shared tab must be joined, not replaced")
    monkeypatch.setattr(bridge, "_openLocalTab", no_open)

    out = run(server.open_local_tab(session_tag="mine"))

    assert opened == [] and len(bridge.terms) == 1
    assert term.sent == []                       # 直接加入不键入
    rec = server._read_shared(TAB)
    assert rec["scope"] == "local" and rec["title"] == "tmux"
    assert [(m["client"], m["tag"]) for m in rec["members"]] == [("cc", "mine")]
    own = server._read_tmux(TAB, "mine")
    assert own["work_base"] == "cc-mine"
    assert own["oob"]["ok"] is True
    assert "reused existing tab" in out


def test_new_tab_never_joins_and_a_new_attach_takes_the_next_suffix(monkeypatch,
                                                                    lockdir):
    """D7：new_tab=true 不加入；它新开的 tab attach 后仍共享，标题带 -2。"""
    shared = FakeTerm(PLAIN_TAB, name="tmux", protocol="local")
    bridge = FakeBridge([shared])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    server._shared_join(PLAIN_TAB, "other", local_scope(), "tmux", client="dsh")

    # new_tab=true 开新 tab，不加入已有的共享 tab。
    run(server.open_local_tab(new_tab=True, session_tag="mine"))
    assert len(bridge.terms) == 2
    rec = server._read_shared(PLAIN_TAB)
    assert [(m["client"], m["tag"]) for m in rec["members"]] == [("dsh", "other")]

    # 新 tab attach 成功：标题退到 tmux-2，并写下自己的共享记录。
    new_id = next(tid for tid in bridge.terms if tid != PLAIN_TAB)
    monkeypatch.setenv("TERMIUS_TMUX", "auto")
    tmux_stack(monkeypatch, bridge)
    s = {"id": new_id, "name": "cc-mine", "title": "cc-mine",
         "protocol": "local", "connected": True}
    run(server._tmux_enter_mode(bridge, s, "mine", False, scope=local_scope()))
    assert bridge.titles[new_id] == "tmux-2"
    assert server._read_shared(new_id)["title"] == "tmux-2"


# ---- E. 声明 ----------------------------------------------------------------

def test_member_takes_over_claim(lockdir):
    server._shared_join(TAB, "mine", local_scope(), "tmux", client="cc")
    server._write_claim(TAB, tag="other", client="dsh")

    server._require_claim({"id": TAB, "name": "tmux"}, "mine")

    assert server._mine(server._read_claim(TAB), "mine", client="cc")

    # 非共享 tab 的语义一个字都不变：别人的 claim 仍然拒绝。
    server._write_claim(PLAIN_TAB, tag="theirs", client="dsh")
    with pytest.raises(RuntimeError, match="claimed by"):
        server._require_claim({"id": PLAIN_TAB, "name": "plain"}, "mine")


def test_shared_member_treats_anothers_claim_as_mine(monkeypatch, lockdir):
    """E2：共享 tab 的成员在 _pick_idle_own 的 claim 过滤里算 mine。"""
    term = FakeTerm(TAB, name="tmux", protocol="local", prompt="me@box %")
    bridge = FakeBridge([term])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    server._shared_join(TAB, "mine", local_scope(), "tmux", client="cc")
    server._write_claim(TAB, tag="other", client="dsh")

    s = run(server._pick_idle_own(bridge, bridge._sessions(), 0, "mine",
                                  protocol="local"))

    assert s is not None and s["id"] == TAB
    assert server._mine(server._read_claim(TAB), "mine", client="cc")


# ---- F. 保护 ----------------------------------------------------------------

def test_shared_tab_is_never_auto_closed(monkeypatch, lockdir):
    server._shared_join(TAB, "mine", local_scope(), "tmux", client="cc")

    async def bomb(*a, **kw):
        raise AssertionError("a shared tab was auto-closed")
    monkeypatch.setattr(server, "_close_tab_now", bomb)

    closed, kept = run(server._converge_extra_tabs(
        None, [{"id": TAB, "name": "tmux", "connected": True}], "mine", set()))
    assert closed == []
    assert any("shared tab" in item for item in kept)


def test_close_tab_refuses_while_another_member_is_typing(monkeypatch, lockdir):
    """成员身份不是关闭闸门，正在执行的 claim 才是：身份加入一次就永远留在 members 里，
    拿它当闸门会让共享 tab 永久关不掉。"""
    term = FakeTerm(TAB, name="tmux", protocol="local")
    bridge = FakeBridge([term])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    server._shared_join(TAB, "mine", local_scope(), "tmux", client="cc")
    server._shared_join(TAB, "other", local_scope(), "tmux", client="dsh")
    server._write_claim(TAB, tag="other", client="dsh")

    with pytest.raises(RuntimeError, match="共享 tmux tab"):
        run(server.close_tab(TAB[:8], session_tag="mine"))
    assert TAB in bridge.terms
    assert server._read_shared(TAB) is not None

    # 别的身份只是还挂在 members 上、并没有在打字：允许关闭，并连 .shared 一起清掉。
    server._claim_path(TAB).unlink(missing_ok=True)
    out = run(server.close_tab(TAB[:8], session_tag="mine"))
    assert "closed tab" in out
    assert TAB not in bridge.terms
    assert server._read_shared(TAB) is None


class StuckPage:
    """q / ctrl-c 都救不回来的屏；closeTab 若被调用就算失败。"""

    def __init__(self):
        self.typed = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def call(self, fn, *args):
        if fn == "read":
            return {"lines": ["still stuck"], "prompt_line": "",
                    "before_cursor": "", "cursor_row": 0}
        if fn == "input":
            self.typed.append(args[1])
            return True
        raise AssertionError(f"unexpected bridge call {fn}")


def test_pager_escape_never_closes_a_shared_tab(monkeypatch, lockdir):
    """F3：卡死自救对共享 tab 只标 blocked，绝不 closeTab。"""
    server._shared_join(TAB, "mine", local_scope(), "tmux", client="cc")
    monkeypatch.setattr(server, "PAGER_WAIT", 0)
    page = StuckPage()

    rec = run(server._escape_stuck(page, {"id": TAB, "name": "tmux"}, "mine"))

    assert rec["closed"] is False
    assert server._read_shared(TAB) is not None
    assert "共享" in (server._dirty_reason(TAB) or "")


def test_shared_title_is_not_adopted_as_an_agent_title(lockdir):
    """F5：tmux / tmux-* 不匹配 <prefix>-<tag>，改名迁移不会碰它。"""
    s = {"id": TAB, "name": "tmux", "title": "tmux", "connected": True}
    assert server._adoptable(s, "mine") is False
    assert server._adopt_titled_tabs([s], "mine") == []
    assert server._read_opened(TAB) is None


def test_sweep_removes_shared_record_of_gone_tab(lockdir):
    server._shared_join(TAB, "mine", local_scope(), "tmux", client="cc")
    assert server._shared_path(TAB).exists()
    server._sweep_markers([])
    assert not server._shared_path(TAB).exists()

    # 还有 live claim 时，既有保护逻辑照旧：记录不删。
    server._shared_join(TAB, "mine", local_scope(), "tmux", client="cc")
    server._write_claim(TAB, tag="other", client="dsh")
    server._sweep_markers([], tag="mine")
    assert server._shared_path(TAB).exists()


# ---- G. 降级通道 ------------------------------------------------------------

class BombPage:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def call(self, *args):
        raise AssertionError("the shared-tab inband path must not read or type")


def test_shared_tab_refuses_inband_channel(lockdir):
    server._shared_join(TAB, "mine", local_scope(), "tmux", client="cc")
    tm = {"session": "agent", "owner": server._tmux_owner("mine", False),
          "prefix": "C-b"}

    with pytest.raises(RuntimeError, match="共享 tab 不能走屏幕通道") as e:
        run(server._tmux_control_inband_locked(
            BombPage(), {"id": TAB}, tm, "tmux list-windows"))
    assert "new_tab=true" in str(e.value)


# ---- H. 观测 ----------------------------------------------------------------

def test_list_terminal_sessions_marks_shared(monkeypatch, lockdir):
    term = FakeTerm(TAB, name="tmux", protocol="local")
    bridge = FakeBridge([term])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    server._shared_join(TAB, "mine", local_scope(), "tmux", client="cc")

    out = run(server.list_terminal_sessions(session_tag="mine"))

    assert "[shared tmux members=1]" in out
    assert "user tab" not in out


# ---- I. 按身份分节的状态别忘了传 tag ----------------------------------------

def test_run_script_in_tmux_mode_forwards_its_tag(monkeypatch, lockdir):
    """`_tmux_run_script` 必须把 tag 传给 `_tmux_exec`。

    状态文件按身份分节，缺了 tag 的读取就只剩 `tmp/<token>` 那一节，带 tag 的 tab
    于是被 `_tmux_exec` 当成「不在 tmux 模式」整体失败——这一条就是那个回归的护栏。
    """
    tag = "work"
    server._write_tmux(TAB, tm_state(owner=server._tmux_owner(tag, False), tag=tag))
    s = {"id": TAB, "name": "tmux", "title": "tmux", "protocol": "local",
         "connected": True}
    seen = {}

    async def fake_exec(p, s_, command, timeout, sudo=False, tag=None):
        seen["tag"] = tag
        seen["command"] = command
        return {"status": "done", "rc": 0, "body": ["ok"]}

    monkeypatch.setattr(server, "_tmux_exec", fake_exec)

    tm = server._read_tmux(TAB, tag)
    out = run(server._tmux_run_script(BombPage(), s, tm, "echo hi\n", "", None,
                                      30, False, tag=tag))

    assert out["rc"] == 0
    assert seen["tag"] == tag
    assert "echo hi" not in seen["command"]      # 脚本走文件，不拼进命令


# ---- J. 直接执行类工具也要落到那一个 tab 上 ---------------------------------

def test_run_command_joins_the_shared_tab_instead_of_opening_a_second_one(
        monkeypatch, lockdir):
    """没有自己 tab 的身份执行 run_command 时先加入共享 tab。

    「一个主机一个 tab」对直接执行同样成立：CC 开一个新的会话跑命令，不该在 `tmux`
    旁边再开一个 `cc-...`，否则共享只是名义上的。
    """
    term = FakeTerm(TAB, name="tmux", protocol="local", prompt="me@box %")
    bridge = FakeBridge([term])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    monkeypatch.setenv("TERMIUS_TMUX", "auto")
    server._write_tmux(TAB, tm_state(owner=server._tmux_owner("other", False),
                                     tag="other", work_name="cc-other",
                                     work_base="cc-other"))
    server._shared_join(TAB, "other", local_scope(), "tmux", client="dsh")

    opened = []

    def no_open():
        opened.append(1)
        raise AssertionError("openLocalTab must not be called: a shared tab exists")
    monkeypatch.setattr(bridge, "_openLocalTab", no_open)

    async def ready(p, s, tm):
        return "local", ""
    monkeypatch.setattr(server, "_tmux_oob_ready", ready)

    seen = {}

    async def fake_exec(p, s_, command, timeout, sudo=False, tag=None):
        seen["tag"] = tag
        seen["command"] = command
        seen["name"] = s_["name"]
        return {"status": "done", "rc": 0, "body": ["ok"]}

    monkeypatch.setattr(server, "_tmux_exec", fake_exec)

    out = run(server.run_command("echo hi", session_tag="mine"))

    assert opened == []
    assert len(bridge.terms) == 1                 # 还是那一个 tab
    assert seen == {"tag": "mine", "command": "echo hi", "name": "tmux"}
    assert out.startswith("[tmux] exit=0")
    rec = server._read_shared(TAB)
    assert ("cc", "mine") in {(m["client"], m["tag"]) for m in rec["members"]}
    own = server._read_tmux(TAB, "mine")
    assert own["work_base"] == "cc-mine"
    assert server._mine(server._read_claim(TAB), "mine", client="cc")


def test_put_file_joins_the_shared_tab_too(monkeypatch, lockdir):
    """`_target`（put_file / get_file / run_script 的公共入口）走同一条路径。"""
    term = FakeTerm(TAB, name="tmux", protocol="local", prompt="me@box %")
    bridge = FakeBridge([term])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    monkeypatch.setenv("TERMIUS_TMUX", "auto")
    server._write_tmux(TAB, tm_state(owner=server._tmux_owner("other", False),
                                     tag="other", work_name="cc-other",
                                     work_base="cc-other"))
    server._shared_join(TAB, "other", local_scope(), "tmux", client="dsh")

    def no_open():
        raise AssertionError("openLocalTab must not be called: a shared tab exists")
    monkeypatch.setattr(bridge, "_openLocalTab", no_open)

    async def ready(p, s, tm):
        return "local", ""
    monkeypatch.setattr(server, "_tmux_oob_ready", ready)

    got = {}

    async def use():
        async with server._target(None, None, 30, tag="mine", create_local=True,
                                  tmux=True) as (p, s):
            got["id"] = s["id"]
            got["tm"] = server._read_tmux(s["id"], "mine")

    run(use())

    assert got["id"] == TAB
    assert got["tm"]["work_base"] == "cc-mine"


# ---- K. 一个主机只留一个 tab：共享优先 + 改名前的二次判定 -------------------
USER_TAB = "dddd4444-0000-0000-0000-0000000000dd"
OTHER_TAB = "eeee5555-0000-0000-0000-0000000000ee"


def local_shared(term_id, tab_title="tmux", tag="other", client="dsh"):
    """把一个 tab 写成「另一个身份已经建好的本地共享 tab」。"""
    server._write_tmux(term_id, tm_state(owner=server._tmux_owner(tag, False),
                                         tag=tag, work_name=f"cc-{tag}",
                                         work_base=f"cc-{tag}"))
    server._shared_join(term_id, tag, local_scope(), tab_title, client=client)


def test_shared_tab_beats_this_identitys_own_idle_tab(monkeypatch, lockdir):
    """A 的核心：只要目标主机有可加入的共享 tab，就必须进它。

    本身份还有一个空闲的 `cc-mine`，但共享 tab 排在前面——留在自己命名的 tab 上
    会让「一个主机一个 tab」名存实亡。
    """
    shared = FakeTerm(TAB, name="tmux", protocol="local", prompt="me@box %")
    own = FakeTerm(PLAIN_TAB, name="cc-mine", protocol="local", prompt="me@box %")
    bridge = FakeBridge([shared, own])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    monkeypatch.setenv("TERMIUS_TMUX", "auto")
    local_shared(TAB)
    server._mark_opened(PLAIN_TAB, title="cc-mine", tag="mine")

    def no_open():
        raise AssertionError("openLocalTab must not be called: a shared tab exists")
    monkeypatch.setattr(bridge, "_openLocalTab", no_open)

    async def ready(p, s, tm):
        return "local", ""
    monkeypatch.setattr(server, "_tmux_oob_ready", ready)

    seen = {}

    async def fake_exec(p, s, command, timeout, sudo=False, tag=None):
        seen["id"] = s["id"]
        return {"status": "done", "rc": 0, "body": ["ok"]}
    monkeypatch.setattr(server, "_tmux_exec", fake_exec)

    out = run(server.run_command("echo hi", session_tag="mine"))

    assert seen["id"] == TAB                  # 命令落在共享 tab 上
    assert own.sent == []                     # 自己的空闲 tab 一个字符都没动
    assert bridge.closed == []                # 也没有被顺手关掉
    assert out.startswith("[tmux] exit=0")


def test_new_tab_is_closed_when_another_agent_won_the_rename_race(monkeypatch,
                                                                 lockdir):
    """B 的核心：新 tab 探测到 tmux 后、改名之前，发现另一个 agent 已建成同名
    共享 tab。加入它、关掉自己刚建的这个，命令落在已有的那个上。"""
    user = FakeTerm(USER_TAB, name="Local Terminal", protocol="local")
    bridge = FakeBridge([user])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    monkeypatch.setenv("TERMIUS_TMUX", "auto")
    tmux_stack(monkeypatch, bridge)

    async def attach_racing(p, s, shell, tm):
        # 探测/attach 期间，另一个 agent 抢先建成并改名了共享 tab。
        other = FakeTerm(OTHER_TAB, name="tmux", protocol="local", prompt="me@box %")
        bridge.terms[OTHER_TAB] = other
        local_shared(OTHER_TAB)
        return True
    monkeypatch.setattr(server, "_tmux_attach", attach_racing)

    async def no_cleanup(p, s, tm, kill_session=False, locked=False):
        return {"killed": [], "busy": [], "foreign": [], "closed": [],
                "session_killed": False}
    monkeypatch.setattr(server, "_tmux_cleanup", no_cleanup)

    seen = {}

    async def fake_exec(p, s, command, timeout, sudo=False, tag=None):
        seen["id"] = s["id"]
        return {"status": "done", "rc": 0, "body": ["ok"]}
    monkeypatch.setattr(server, "_tmux_exec", fake_exec)

    out = run(server.run_command("echo hi", session_tag="mine"))

    assert seen["id"] == OTHER_TAB
    assert len(bridge.closed) == 1
    new_tab = bridge.closed[0]
    assert new_tab not in (USER_TAB, OTHER_TAB)
    assert new_tab not in bridge.terms
    assert OTHER_TAB in bridge.terms
    rec = server._read_shared(OTHER_TAB)
    assert ("cc", "mine") in {(m["client"], m["tag"]) for m in rec["members"]}
    assert out.startswith("[tmux] exit=0")


def test_run_on_host_joins_the_shared_host_tab(monkeypatch, lockdir):
    """远程：已有 `tmux 10.0.0.1` 时 connect_host / run_on_host 都不新开 tab。"""
    term = FakeTerm(TAB, name="tmux 10.0.0.1", protocol="ssh", prompt="u@h $")
    term.host_local_id = 7
    bridge = HostBridge([term])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    monkeypatch.setenv("TERMIUS_TMUX", "auto")
    server._write_tmux(TAB, tm_state(owner=server._tmux_owner("other", False),
                                     tag="other", work_name="cc-other",
                                     work_base="cc-other"))
    server._shared_join(TAB, "other", host_scope(), "tmux 10.0.0.1", client="dsh")

    async def ready(p, s, tm):
        return "ssh", ""
    monkeypatch.setattr(server, "_tmux_oob_ready", ready)

    seen = {}

    async def fake_exec(p, s, command, timeout, sudo=False, tag=None):
        seen["id"] = s["id"]
        return {"status": "done", "rc": 0, "body": ["ok"]}
    monkeypatch.setattr(server, "_tmux_exec", fake_exec)

    out = run(server.run_on_host("web-1", "echo hi", session_tag="mine"))

    assert seen["id"] == TAB
    assert bridge.connect_calls == []         # 没有真的 connectHost 开新 tab
    assert len(bridge.terms) == 1
    assert "exit=0" in out


def test_race_takeover_is_reported_as_reuse_so_close_after_keeps_it(monkeypatch,
                                                                   lockdir):
    """接管别人的共享 tab 之后，`_connect_tab` 必须报 kind=reused。

    报成 opened 的话，`run_on_host(close_after=true)` 会把一个它根本没开过的共享 tab
    当成自己这次的产物关掉。"""
    NEW = "ffff6666-0000-0000-0000-0000000000ff"
    shared = FakeTerm(TAB, name="web-1", protocol="ssh", prompt="u@h $")
    shared.host_local_id = 7
    bridge = HostBridge([shared])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    real_connect = bridge._connectHost

    def connectHost(ref, dry_run):
        out = real_connect(ref, dry_run)
        if not dry_run:
            fresh = FakeTerm(NEW, name="web-1", protocol="ssh", prompt="u@h $")
            fresh.host_local_id = 7
            bridge.terms[NEW] = fresh
        return out
    monkeypatch.setattr(bridge, "_connectHost", connectHost)

    async def fake_after(p, s, tag, temp=False, scope=None, allow_join=True):
        # 竞态接管：刚建好的新 tab 被换成已存在的那个共享 tab。
        s.clear()
        s.update(next(x for x in bridge._sessions() if x["id"] == TAB))
        return {"enabled": True, "version": "tmux 3.3a",
                "state": {"session": "agent"}, "joined": True, "note": ""}
    monkeypatch.setattr(server, "_tmux_after_connect", fake_after)

    r = run(server._connect_tab("web-1", probe=False, ready=True, tag="mine", tmux=True))

    assert r["kind"] == "reused"
    assert r["s"]["id"] == TAB


def test_no_tmux_keeps_identity_titles_and_isolates_identities(monkeypatch,
                                                               lockdir):
    """无 tmux 的主机：标题保持 `<prefix>-<tag>`，不同身份之间不互相复用。"""
    user = FakeTerm(USER_TAB, name="Local Terminal", protocol="local")
    bridge = FakeBridge([user])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    monkeypatch.setenv("TERMIUS_TMUX", "auto")

    async def ensure_shell(p, s):
        return {"kind": "posix"}

    async def plain(p, s, shell, script, timeout):
        return {"status": "done", "rc": 0, "body": ["KCTMUX v=none|in=|w=0"]}

    monkeypatch.setattr(server, "_ensure_shell", ensure_shell)
    monkeypatch.setattr(server, "_tmux_plain_run", plain)

    run(server.open_local_tab(session_tag="mine"))
    run(server.open_local_tab(session_tag="other"))

    assert len(bridge.terms) == 3              # 用户 tab + 两个身份各开一个
    assert set(bridge.titles.values()) == {"cc-mine", "cc-other"}
    assert bridge.closed == []


def test_a_manual_user_tab_is_never_touched_beside_a_shared_tab(monkeypatch,
                                                                lockdir):
    """用户手工打开的 tab（没有任何记录）在有共享 tab 时依然不被碰。"""
    shared = FakeTerm(TAB, name="tmux", protocol="local", prompt="me@box %")
    user = FakeTerm(USER_TAB, name="Local Terminal", protocol="local",
                    prompt="me@box %")
    bridge = FakeBridge([shared, user])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    monkeypatch.setenv("TERMIUS_TMUX", "auto")
    local_shared(TAB)

    async def ready(p, s, tm):
        return "local", ""
    monkeypatch.setattr(server, "_tmux_oob_ready", ready)

    async def fake_exec(p, s, command, timeout, sudo=False, tag=None):
        return {"status": "done", "rc": 0, "body": ["ok"]}
    monkeypatch.setattr(server, "_tmux_exec", fake_exec)

    run(server.run_command("echo hi", session_tag="mine"))

    assert USER_TAB in bridge.terms            # 没有被关闭
    assert user.sent == []                     # 没有键入
    assert bridge.rename_calls == []           # 没有改名
    assert server._read_opened(USER_TAB) is None
    assert server._read_shared(USER_TAB) is None
    assert server._read_claim(USER_TAB) is None


# ---- L. 状态文件丢失后的恢复、候选兜底与 -N 收敛 ---------------------------
# `.tmux` 只是缓存，`.shared` 才是成员凭据。缓存丢了（一次失败的 kill-session
# 也会把它清掉）不能让调用方改开一个新 tab；否则同一主机每次调用都会多一个
# `tmux <host>-N`，全都 attach 在同一个 session 上。

HOST_ID = 7
HELD_TAB = "ffff7777-0000-0000-0000-0000000000ff"
DIRTY_TAB = "11118888-0000-0000-0000-000000000011"


def attached(term):
    """把 tab 画成已经 attach 在 tmux 里的样子；恢复路径不能往这块屏里键入。"""
    term.lines = [f"{server.TMUX_STATUS_SENTINEL}>>KC:tmux<<>>KCP:%0<<"]


def recover_oob(monkeypatch, live=True):
    """带外通道：has-session 的答案可控，show-options 返回可用的会话字段。"""
    async def oob_raw(p, s, tm, script, timeout, host_side=False):
        if "has-session" in script:
            return {"rc": 0 if live else 1,
                    "lines": ["%0"] if live else ["can't find session"]}
        if "show-options" in script:
            return {"rc": 0, "lines": ["prefix C-b", "tmux 3.3a"]}
        return {"rc": 0, "lines": ["%0"]}
    monkeypatch.setattr(server, "_tmux_oob_run_raw", oob_raw)


def join_ready(monkeypatch, kind="ssh"):
    async def ready(p, s, tm):
        return kind, ""
    monkeypatch.setattr(server, "_tmux_oob_ready", ready)


def no_real_connect(bridge, monkeypatch):
    def connectHost(ref, dry_run):
        if not dry_run:
            raise AssertionError("connectHost must not open a tab: a shared tab exists")
        return {"label": bridge.HOST["label"], "address": bridge.HOST["address"],
                "dry_run": True}
    monkeypatch.setattr(bridge, "_connectHost", connectHost)


def host_term(tab_id, title, address="10.0.0.1", local_id=HOST_ID):
    term = FakeTerm(tab_id, name=title, protocol="ssh", prompt="u@h $")
    term.host_local_id = local_id
    return term


def add_host_shared(tab_id, title, scope, tag="other", client="dsh"):
    server._shared_join(tab_id, tag, scope, title, client=client)


def test_a_host_shared_tab_without_tmux_state_is_joined_not_replaced(monkeypatch,
                                                                     lockdir):
    """真实故障：`.shared` 在、`.tmux` 不在。必须重建缓存并加入，不能每次新开。"""
    base = host_term(TAB, "tmux 10.0.0.1")
    attached(base)
    bridge = HostBridge([base])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    monkeypatch.setenv("TERMIUS_TMUX", "auto")
    add_host_shared(TAB, "tmux 10.0.0.1", host_scope())
    assert server._read_tmux_any(TAB) is None

    recover_oob(monkeypatch)
    join_ready(monkeypatch)
    no_real_connect(bridge, monkeypatch)

    out = run(server.connect_host("web-1", probe=False, session_tag="mine"))
    out2 = run(server.connect_host("web-1", probe=False, session_tag="mine"))

    assert len(bridge.terms) == 1 and TAB in bridge.terms
    assert base.sent == []                       # attached: recovery did not type
    assert server._read_tmux(TAB, "mine")["session"] == "agent"
    assert server._read_tmux(TAB, "mine")["oob"]["ok"] is True
    rec = server._read_shared(TAB)
    assert ("cc", "mine") in {(m["client"], m["tag"]) for m in rec["members"]}
    assert "reused existing tab" in out and "reused existing tab" in out2


def test_a_local_shared_tab_without_tmux_state_is_joined_not_replaced(monkeypatch,
                                                                      lockdir):
    base = FakeTerm(TAB, name="tmux", protocol="local", prompt="me@box %")
    attached(base)
    bridge = FakeBridge([base])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    monkeypatch.setenv("TERMIUS_TMUX", "auto")
    add_host_shared(TAB, "tmux", local_scope())

    recover_oob(monkeypatch)
    join_ready(monkeypatch, "local")

    def no_open():
        raise AssertionError("openLocalTab must not be called")
    monkeypatch.setattr(bridge, "_openLocalTab", no_open)

    out = run(server.open_local_tab(session_tag="mine"))

    assert len(bridge.terms) == 1 and TAB in bridge.terms
    assert base.sent == []
    assert server._read_tmux(TAB, "mine")["session"] == "agent"
    assert "reused existing tab" in out


def test_a_detached_shared_tab_without_tmux_state_is_reattached_and_joined(
        monkeypatch, lockdir):
    """缓存没了、tab 也已 detach（停在干净提示符）时，重新 attach 并加入。"""
    base = FakeTerm(TAB, name="tmux", protocol="local", prompt="me@box %")
    bridge = FakeBridge([base])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    monkeypatch.setenv("TERMIUS_TMUX", "auto")
    add_host_shared(TAB, "tmux", local_scope())
    assert server._read_tmux_any(TAB) is None

    recover_oob(monkeypatch)
    tmux_stack(monkeypatch, bridge, oob=("local", ""))
    join_ready(monkeypatch, "local")

    def no_open():
        raise AssertionError("openLocalTab must not be called")
    monkeypatch.setattr(bridge, "_openLocalTab", no_open)

    out = run(server.open_local_tab(session_tag="mine"))

    assert len(bridge.terms) == 1 and TAB in bridge.terms
    assert server._read_tmux(TAB, "mine")["session"] == "agent"
    assert server._read_shared(TAB)["title"] == "tmux"
    assert "reused existing tab" in out


def test_existing_suffix_tabs_are_converged_after_the_join(monkeypatch, lockdir):
    """基准 tab 恢复成功后，同 scope 的 `-2`/`-3` 冗余 tab 被关掉，而不是留着。"""
    base = host_term(TAB, "tmux 10.0.0.1")
    attached(base)
    dup2 = host_term(TAB2, "tmux 10.0.0.1-2")
    dup3 = host_term(PLAIN_TAB, "tmux 10.0.0.1-3")
    bridge = HostBridge([base, dup2, dup3])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    monkeypatch.setenv("TERMIUS_TMUX", "auto")
    add_host_shared(TAB, "tmux 10.0.0.1", host_scope())
    add_host_shared(TAB2, "tmux 10.0.0.1-2", host_scope())
    add_host_shared(PLAIN_TAB, "tmux 10.0.0.1-3", host_scope())

    recover_oob(monkeypatch)
    join_ready(monkeypatch)
    no_real_connect(bridge, monkeypatch)

    out = run(server.connect_host("web-1", probe=False, session_tag="mine"))

    assert TAB in bridge.terms
    assert TAB2 not in bridge.terms and PLAIN_TAB not in bridge.terms
    assert sorted(bridge.closed) == sorted([TAB2, PLAIN_TAB])
    assert not server._shared_path(TAB2).exists()
    assert "reused existing tab" in out


def test_convergence_leaves_user_other_scope_held_and_blocked_tabs(monkeypatch,
                                                                    lockdir):
    """四条安全边界：用户 tab、别的 scope、别的身份 claim、blocked，一律不动。"""
    base = host_term(TAB, "tmux 10.0.0.1")
    attached(base)
    user = host_term(USER_TAB, "tmux 10.0.0.1-4")
    other = host_term(OTHER_TAB, "tmux 10.0.0.1-5")
    held = host_term(HELD_TAB, "tmux 10.0.0.1-6")
    dirty = host_term(DIRTY_TAB, "tmux 10.0.0.1-7")
    bridge = HostBridge([base, user, other, held, dirty])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    monkeypatch.setenv("TERMIUS_TMUX", "auto")
    add_host_shared(TAB, "tmux 10.0.0.1", host_scope())
    add_host_shared(OTHER_TAB, "tmux 10.0.0.1-5",
                    host_scope(address="10.0.0.2", local_id=8))
    add_host_shared(HELD_TAB, "tmux 10.0.0.1-6", host_scope())
    add_host_shared(DIRTY_TAB, "tmux 10.0.0.1-7", host_scope())
    server._write_claim(HELD_TAB, tag="other", client="dsh")
    server._mark_dirty(DIRTY_TAB, "still running")

    recover_oob(monkeypatch)
    join_ready(monkeypatch)
    no_real_connect(bridge, monkeypatch)

    run(server.connect_host("web-1", probe=False, session_tag="mine"))

    for tab in (user, other, held, dirty):
        assert tab.id in bridge.terms
    assert bridge.closed == []


def test_convergence_happens_while_the_session_has_busy_panes(monkeypatch, lockdir):
    """Session 级 pane 列表在 tab 维度上没有信息量，不能当收敛闸门。

    `tmux list-panes` 返回整个共享 session 的 pane；每个 attach 的 tab 看到的完全
    相同，包括调用方自己正在跑的命令。关掉一个冗余 view 只是 detach，不会碰任何
    pane，所以这里故意把 `_tmux_live` / `_tmux_cleanup` 换成炸弹：两者都不该被调用。
    """
    base = host_term(TAB, "tmux 10.0.0.1")
    attached(base)
    dup2 = host_term(TAB2, "tmux 10.0.0.1-2")
    bridge = HostBridge([base, dup2])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    monkeypatch.setenv("TERMIUS_TMUX", "auto")
    add_host_shared(TAB, "tmux 10.0.0.1", host_scope())
    add_host_shared(TAB2, "tmux 10.0.0.1-2", host_scope())

    recover_oob(monkeypatch)
    join_ready(monkeypatch)
    no_real_connect(bridge, monkeypatch)

    async def no_session_panes(*a, **kw):
        raise AssertionError("session-wide panes must not gate convergence")
    async def no_tmux_cleanup(*a, **kw):
        raise AssertionError("a duplicate is detached, never tmux-cleaned")
    monkeypatch.setattr(server, "_tmux_live", no_session_panes)
    monkeypatch.setattr(server, "_tmux_cleanup", no_tmux_cleanup)

    run(server.connect_host("web-1", probe=False, session_tag="mine"))

    assert TAB in bridge.terms
    assert TAB2 not in bridge.terms
    assert bridge.closed == [TAB2]


def test_two_canonical_titled_shared_tabs_are_both_kept(monkeypatch, lockdir):
    """只关 rank >= 2 的 `-N`；另一个基准标题的共享 tab 也保留。"""
    base = host_term(TAB, "tmux 10.0.0.1")
    attached(base)
    other_base = host_term(TAB2, "tmux 10.0.0.1")
    bridge = HostBridge([base, other_base])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    monkeypatch.setenv("TERMIUS_TMUX", "auto")
    add_host_shared(TAB, "tmux 10.0.0.1", host_scope())
    add_host_shared(TAB2, "tmux 10.0.0.1", host_scope())

    recover_oob(monkeypatch)
    join_ready(monkeypatch)
    no_real_connect(bridge, monkeypatch)

    run(server.connect_host("web-1", probe=False, session_tag="mine"))

    assert TAB in bridge.terms and TAB2 in bridge.terms
    assert bridge.closed == []


def test_a_dead_base_falls_back_to_an_existing_suffix_tab(monkeypatch, lockdir):
    """基准 tab 的会话确实不可用时，先尝试已有的 `-2`，不直接开新 tab。"""
    base = host_term(TAB, "tmux 10.0.0.1")
    attached(base)
    suffix = host_term(TAB2, "tmux 10.0.0.1-2")
    bridge = HostBridge([base, suffix])
    monkeypatch.setattr(server, "Page", lambda: bridge)
    monkeypatch.setenv("TERMIUS_TMUX", "auto")
    add_host_shared(TAB, "tmux 10.0.0.1", host_scope())
    add_host_shared(TAB2, "tmux 10.0.0.1-2", host_scope())
    server._write_tmux(TAB2, tm_state(owner=server._tmux_owner("other", False),
                                      tag="other", work_name="cc-other",
                                      work_base="cc-other"))

    recover_oob(monkeypatch, live=False)
    join_ready(monkeypatch)
    no_real_connect(bridge, monkeypatch)

    out = run(server.connect_host("web-1", probe=False, session_tag="mine"))

    assert TAB2 in bridge.terms
    assert "reused existing tab" in out
    assert ("cc", "mine") in {(m["client"], m["tag"])
                              for m in server._read_shared(TAB2)["members"]}


def test_a_failed_kill_session_does_not_clear_the_tmux_cache(monkeypatch, lockdir):
    """kill-session 失败（rc!=0）时不能清 `.tmux`：这正是缓存凭空消失的一个来源。"""
    owner = server._tmux_owner("mine", False)
    server._write_tmux(TAB, tm_state(owner=owner, tag="mine", work_name="cc-mine"))

    async def live(p, s, tm):
        return [], []

    async def control(p, s, tm, script, timeout=server.TMUX_SHELL_TIMEOUT,
                      readonly=False):
        return {"status": "done", "rc": 1, "body": ["can't find session"]}

    async def ready(p, s, tm):
        return None, "no channel"
    monkeypatch.setattr(server, "_tmux_live", live)
    monkeypatch.setattr(server, "_tmux_control", control)
    monkeypatch.setattr(server, "_tmux_oob_ready", ready)

    rec = run(server._tmux_cleanup(None, {"id": TAB},
                                   server._read_tmux(TAB, "mine"),
                                   kill_session=True))

    assert rec["session_killed"] is False
    assert server._read_tmux(TAB, "mine") is not None


def test_a_successful_kill_session_still_clears_the_tmux_cache(monkeypatch, lockdir):
    owner = server._tmux_owner("mine", False)
    server._write_tmux(TAB, tm_state(owner=owner, tag="mine", work_name="cc-mine"))

    async def live(p, s, tm):
        return [], []

    async def control(p, s, tm, script, timeout=server.TMUX_SHELL_TIMEOUT,
                      readonly=False):
        return {"status": "done", "rc": 0, "body": []}

    async def ready(p, s, tm):
        return None, "no channel"
    monkeypatch.setattr(server, "_tmux_live", live)
    monkeypatch.setattr(server, "_tmux_control", control)
    monkeypatch.setattr(server, "_tmux_oob_ready", ready)

    rec = run(server._tmux_cleanup(None, {"id": TAB},
                                   server._read_tmux(TAB, "mine"),
                                   kill_session=True))

    assert rec["session_killed"] is True
    assert server._read_tmux(TAB, "mine") is None
