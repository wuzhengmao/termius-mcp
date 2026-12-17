"""tmux 版本门控：在 tab 里询问（60 秒倒计时），决策按主机记 24 小时。

测试用 fake bridge 模拟 bash 的 read -t 倒计时循环：它认出询问命令后把说明和
倒计时行画进屏幕，再按预设答案写出 KCTMUXASK 结束标记。安装步骤用 stub 替换，
只验证门控编排（询问 → 安装 → 重探 → 承载/降级 → 原命令照常执行）。"""
import json
import re
import time

import pytest

import server
import test_connect
from conftest import FakeBridge, FakeTerm, run
from test_connect import HOSTS, ConnectBridge, _fast_sleep

TAG = "gate-ask"
PHRASE = "低于承载最低版本"
ADDRESS = "10.0.0.1"


class AskTerm(FakeTerm):
    """FakeTerm + 询问命令的模拟。answer 是类属性，测试按用例设置。"""

    answer = "n"        # y / n / timeout

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.ask_command = ""
        self.ask_nonce = ""
        self.ask_prompts: list[str] = []
        self.ask_answered = ""

    def _submit(self, typed):
        if "KCTMUXASK-" in typed:
            self.ran.append(typed)
            self.ask_command = typed
            self.ask_nonce = re.search(r"KCTMUXASK-([0-9a-f]+)=", typed).group(1)
            self.asked()
            def tick(term):
                if term.ask_answered:
                    return
                term.on_read = None
                term.finish_ask()
            self.on_read = tick
            return
        super()._submit(typed)

    def asked(self):
        """把询问的可见部分画进屏幕（真实脚本由 printf 产出）。"""
        self.ask_prompts.append(
            "[termius-mcp] 按 y 确认升级 tmux，1 秒后自动取消 ")
        self.lines += [
            "[termius-mcp] 主机 web-1：检测到 tmux 1.8；承载要求 tmux >= 3.0。",
            "[termius-mcp] 按 y（可带回车）立即升级/安装 tmux；"
            "输入其他内容或直接回车视为取消。",
            self.ask_prompts[-1],
        ]

    def finish_ask(self):
        self.ask_answered = self.answer
        if self.answer == "y":
            self.lines += ["已确认，正在安装 tmux。",
                           f"KCTMUXASK-{self.ask_nonce}=yes"]
        elif self.answer == "n":
            self.lines += ["已取消，继续使用 plain 模式。",
                           f"KCTMUXASK-{self.ask_nonce}=no"]
        else:
            self.lines += ["已取消，继续使用 plain 模式。",
                           f"KCTMUXASK-{self.ask_nonce}=timeout"]
        self.lines.append(self.prompt + " ")


def probe(monkeypatch, version):
    """探测固定回答一个版本；返回可变的版本持有者供安装成功后改写。"""
    state = {"version": version}

    async def ensure(p, s):
        return {"kind": "posix", "family": "bash", "version": "5.2"}

    async def plain(p, s, shell, script, timeout):
        return {"status": "done", "rc": 0,
                "body": [f"KCTMUX v={state['version']}|in=|w=0"]}

    monkeypatch.setattr(server, "_ensure_shell", ensure)
    monkeypatch.setattr(server, "_tmux_plain_run", plain)
    return state


def stub_attach(monkeypatch, calls):
    """安装成功后真的进入 tmux：pick/configure/attach 全部放行，命令走 _tmux_exec。"""
    async def pick(p, s, shell, tag, temp):
        return ("agent", False, server._tmux_owner(tag, temp))

    async def conf(p, s, shell, sess, owner, exists, tag, temp):
        return {"session": sess, "owner": owner, "work_name": "cc-gate-ask"}

    async def attach(p, s, shell, tm):
        return True

    async def oob(p, s, tm):
        return (None, "")

    async def texec(p, s, command, timeout, sudo=False, tag=None):
        calls.append(("tmux-exec", command))
        return {"status": "done", "rc": 0, "body": ["up 7 days"]}

    monkeypatch.setattr(server, "_tmux_pick_session", pick)
    monkeypatch.setattr(server, "_tmux_configure", conf)
    monkeypatch.setattr(server, "_tmux_attach", attach)
    monkeypatch.setattr(server, "_tmux_oob_ready", oob)
    monkeypatch.setattr(server, "_tmux_exec", texec)


def new_bridge(monkeypatch):
    b = ConnectBridge([AskTerm("aaaa1111-0000-0000-0000-000000000001")], HOSTS,
                      term_outputs={"uptime": ["up 7 days"]})
    monkeypatch.setattr(server, "Page", lambda: b)
    return b


def host_term(b):
    return next(t for t in b.terms.values() if t.name == "web-1")


@pytest.fixture
def bridge(monkeypatch, lockdir):
    AskTerm.answer = "n"
    monkeypatch.setattr(test_connect, "FakeTerm", AskTerm)
    b = new_bridge(monkeypatch)
    monkeypatch.setattr(server.asyncio, "sleep", _fast_sleep)
    monkeypatch.delenv("TERMIUS_CONNECT_ALLOW", raising=False)
    monkeypatch.setenv("TERMIUS_TMUX", "auto")
    monkeypatch.setenv("TERMIUS_TMUX_ASK", "auto")
    monkeypatch.setattr(server, "TMUX_GATE_ASK_SECONDS", 1)
    return b


def decision(host=ADDRESS):
    return json.loads(server._tmux_ask_path(host).read_text())


def write_decision(host, at, result="cancelled", choice="no"):
    path = server._tmux_ask_path(host)
    path.write_text(json.dumps({"host": host, "decision": choice, "result": result,
                                "version": "1.8", "at": at}), encoding="utf-8")


def direct(b, term, *, shell=None, version="tmux 1.8", scope=None):
    s = {"id": term.id, "name": term.name, "address": ADDRESS, "protocol": "ssh",
         "connected": True}
    gate = server._tmux_host_gate(version)
    return run(server._tmux_gate_ask(
        b, s, shell or {"kind": "posix", "family": "bash"},
        {"version": version, "inside": False}, gate,
        scope if scope is not None else
        {"scope": "host", "host_local_id": 1, "address": ADDRESS, "label": "web-1"}))


def test_old_tmux_with_no_history_asks_and_shows_the_countdown(bridge, monkeypatch):
    probe(monkeypatch, "tmux_1.8")
    term = bridge.terms["aaaa1111-0000-0000-0000-000000000001"]
    result = direct(bridge, term)
    assert result is not None and result["decision"] == "no"
    assert term.ask_prompts == ["[termius-mcp] 按 y 确认升级 tmux，1 秒后自动取消 "]
    cmd = term.ask_command
    assert "read -t 1" in cmd and "i=1" in cmd
    assert "tmux 1.8" in cmd and "3.0" in cmd       # 版本与最低要求
    assert "按 y" in cmd and "取消" in cmd          # y 的含义、超时即取消
    assert decision()["decision"] == "no"
    assert decision()["result"] == "declined"


def test_y_within_the_window_installs_enters_tmux_and_runs_the_command(
        bridge, monkeypatch):
    state = probe(monkeypatch, "tmux_1.8")
    calls = []
    stub_attach(monkeypatch, calls)

    async def install(p, s, shell, tag, temp, package_path, package_url, timeout):
        calls.append(("install", package_path, package_url))
        state["version"] = "tmux_3.5"
        return "tmux 3.5"

    monkeypatch.setattr(server, "_install_tmux_apply", install)
    AskTerm.answer = "y"
    out = run(server.run_on_host("web-1", "uptime", timeout=5, session_tag=TAG))
    lines = out.splitlines()
    assert lines[0].startswith("1 host(s), 1 ok, 0 failed")
    assert lines[1].startswith("✓ web-1 [cccc0001]: 已升级到 tmux 3.5，已进入 tmux 模式")
    assert "up 7 days" in out and "exit=0" in out
    assert ("install", None, None) in calls
    assert any(c[0] == "tmux-exec" and "uptime" in c[1] for c in calls)
    rec = decision()
    assert rec["decision"] == "yes" and rec["result"] == "upgraded"
    tab = host_term(bridge)
    assert server._read_tmux(tab.id, TAG) is not None


def test_no_input_times_out_and_the_command_still_runs(bridge, monkeypatch):
    probe(monkeypatch, "tmux_1.8")
    AskTerm.answer = "timeout"
    out = run(server.run_on_host("web-1", "uptime", timeout=5, session_tag=TAG))
    assert "up 7 days" in out and "exit=0" in out
    assert "无人应答" in out
    assert "用户选择暂不升级" not in out
    rec = decision()
    assert rec["decision"] == "none" and rec["result"] == "timeout"


def test_a_refusal_within_24h_is_not_asked_again_on_a_new_tab(bridge, monkeypatch):
    probe(monkeypatch, "tmux_1.8")
    AskTerm.answer = "n"
    first = run(server.run_on_host("web-1", "uptime", timeout=5, session_tag=TAG))
    assert "已询问" in first and "已拒绝" in first
    # 新 tab / 新的 tab id：明确拒绝按主机记 24 小时，不再询问，直接文本提示。
    b2 = new_bridge(monkeypatch)
    second = run(server.run_on_host("web-1", "uptime", timeout=5, session_tag=TAG))
    term2 = host_term(b2)
    assert term2.ask_command == ""
    assert "up 7 days" in second and PHRASE in second and "⚠" in second
    assert "未询问" in second and "删除" in second


def test_a_timeout_is_asked_again_after_the_retry_window(bridge, monkeypatch):
    probe(monkeypatch, "tmux_1.8")
    write_decision(ADDRESS, time.time() - 31 * 60, result="timeout", choice="none")
    out = run(server.run_on_host("web-1", "uptime", timeout=5, session_tag=TAG))
    assert host_term(bridge).ask_command != ""
    assert "up 7 days" in out


def test_a_decision_older_than_24h_is_asked_again(bridge, monkeypatch):
    probe(monkeypatch, "tmux_1.8")
    write_decision(ADDRESS, time.time() - 25 * 3600)
    AskTerm.answer = "n"
    out = run(server.run_on_host("web-1", "uptime", timeout=5, session_tag=TAG))
    assert host_term(bridge).ask_command != ""
    assert "已询问" in out and "up 7 days" in out


def test_install_failure_degrades_to_plain_and_the_command_still_runs(
        bridge, monkeypatch):
    probe(monkeypatch, "tmux_1.8")

    async def install(p, s, shell, tag, temp, package_path, package_url, timeout):
        raise RuntimeError("apt-get 被锁")

    monkeypatch.setattr(server, "_install_tmux_apply", install)
    AskTerm.answer = "y"
    out = run(server.run_on_host("web-1", "uptime", timeout=5, session_tag=TAG))
    assert "升级失败：apt-get 被锁；本次按 plain 模式继续" in out
    assert "up 7 days" in out and "exit=0" in out
    rec = decision()
    assert rec["decision"] == "yes" and rec["result"] == "failed"


def test_a_powershell_tab_is_not_asked(bridge, monkeypatch):
    probe(monkeypatch, "tmux_1.8")
    term = bridge.terms["aaaa1111-0000-0000-0000-000000000001"]
    result = direct(bridge, term, shell={"kind": "powershell",
                                         "family": "powershell"})
    assert result is None
    assert term.ask_command == ""
    assert not server._tmux_ask_path(ADDRESS).exists()


def test_a_plain_sh_without_read_t_is_not_asked(bridge, monkeypatch):
    probe(monkeypatch, "tmux_1.8")
    term = bridge.terms["aaaa1111-0000-0000-0000-000000000001"]
    result = direct(bridge, term, shell={"kind": "posix", "family": "sh"})
    assert result is None
    assert term.ask_command == ""


def test_an_unknown_version_is_not_asked(bridge, monkeypatch):
    probe(monkeypatch, "tmux_banana")
    term = bridge.terms["aaaa1111-0000-0000-0000-000000000001"]
    result = direct(bridge, term, version="tmux banana")
    assert result is None
    assert term.ask_command == ""


def test_a_tab_that_is_not_at_a_prompt_is_not_asked(bridge, monkeypatch):
    probe(monkeypatch, "tmux_1.8")
    term = bridge.terms["aaaa1111-0000-0000-0000-000000000001"]
    term.busy = True
    result = direct(bridge, term)
    assert result is None
    assert term.ask_command == ""


def test_a_decision_file_that_cannot_be_written_does_not_break_the_command(
        bridge, monkeypatch, lockdir):
    probe(monkeypatch, "tmux_1.8")
    blocker = lockdir / "blocker"
    blocker.write_text("not a directory")
    monkeypatch.setattr(server, "_tmux_ask_path",
                        lambda host: blocker / (host + ".tmuxdecision"))
    AskTerm.answer = "n"
    out = run(server.run_on_host("web-1", "uptime", timeout=5, session_tag=TAG))
    assert "已询问，用户选择暂不升级" in out
    assert "up 7 days" in out and "exit=0" in out
    assert not (blocker / "10.0.0.1.tmuxdecision").exists()


def test_always_mode_ignores_the_24h_memory(bridge, monkeypatch):
    probe(monkeypatch, "tmux_1.8")
    write_decision(ADDRESS, time.time())
    monkeypatch.setenv("TERMIUS_TMUX_ASK", "always")
    AskTerm.answer = "n"
    out = run(server.run_on_host("web-1", "uptime", timeout=5, session_tag=TAG))
    assert host_term(bridge).ask_command != ""
    assert "已询问" in out


def test_off_mode_never_asks(bridge, monkeypatch):
    probe(monkeypatch, "tmux_1.8")
    monkeypatch.setenv("TERMIUS_TMUX_ASK", "off")
    AskTerm.answer = "n"
    out = run(server.run_on_host("web-1", "uptime", timeout=5, session_tag=TAG))
    assert host_term(bridge).ask_command == ""
    assert PHRASE in out and "⚠" in out


def test_run_script_reports_the_ask_outcome_on_the_first_line(bridge, monkeypatch):
    probe(monkeypatch, "tmux_1.8")

    async def put(p, s, data, remote, timeout):
        return "unused"

    async def ex(p, s, command, timeout, sudo=False, **kwargs):
        return {"status": "done", "rc": 0, "body": ["script-ok"]}

    monkeypatch.setattr(server, "_put_bytes", put)
    monkeypatch.setattr(server, "_exec", ex)
    AskTerm.answer = "n"
    out = run(server.run_script("echo hi\n", host="web-1", timeout=5,
                                session_tag=TAG))
    lines = out.splitlines()
    assert lines[0].startswith("⚠ 已询问，用户选择暂不升级，24 小时内不再询问")
    assert lines[1].startswith("[web-1]")
    assert "script-ok" in out


def test_tmux_status_reports_the_host_decision(bridge):
    write_decision(ADDRESS, time.time() - 60)
    s = {"id": "x", "name": "web-1", "protocol": "ssh", "address": ADDRESS}
    line = server._tmux_ask_status_line(s)
    assert "gate-decision:" in line
    assert "decision=no" in line and "result=cancelled" in line
    assert "24h 内不再询问" in line