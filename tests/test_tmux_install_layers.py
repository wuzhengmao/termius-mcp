"""tmux 分层安装：包管理器 → 构建依赖 → 源码编译 libevent / ncurses / tmux。

两类测试：

- 判定层：喂假的 KCSTAGE 行，验证「脚本退出 0」不等于成功，重新探测到的版本
  低于 3.0 必须报失败，并说清楚卡在哪一层。
- 脚本层：在 POSIX shell 里用假命令（dnf / cc / pkg-config / curl / make）真跑
  安装器，覆盖主路径（包管理器版本不够 → 编译依赖 → 源码编译）和 libevent /
  ncurses 兜底路径；fixture 里的「源码包」是本地生成的小 tar.gz，不联网。
"""
import base64
import gzip
import hashlib
import io
import os
import re
import shutil
import subprocess
import tarfile
import textwrap
from pathlib import Path

import pytest

import server

TAG = "install-layers"


def _posix_sh() -> str:
    """见 test_tmux.py：要隔壁的 MSYS shell，才能让测试给的 PATH 顺序原样生效。"""
    sh = shutil.which("sh") or "sh"
    if os.name == "nt":
        real = Path(sh).parent.parent / "usr" / "bin" / "sh.exe"
        if real.is_file():
            return str(real)
    return sh


def _fixture_tar(path: Path, top: str) -> None:
    """一个只有可执行 configure 的假源码包。真正的 configure/make 由 PATH 里的假命令扮演。"""
    payload = ("#!/bin/sh\n"
               "echo fake-configure \"$@\"\n"
               "exit 0\n").encode()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo(f"{top}/configure")
        info.size = len(payload)
        info.mode = 0o755
        tf.addfile(info, io.BytesIO(payload))
    path.write_bytes(buf.getvalue())


def _exe(path: Path, text: str) -> None:
    path.write_text(textwrap.dedent(text), encoding="utf-8", newline="\n")
    path.chmod(0o755)


class FakeHost:
    """一台假的 Linux 主机：PATH 里只有我们给的包管理器、编译器和 curl。"""

    def __init__(self, root: Path, tools: bool = True):
        self.root = root
        self.bin = root / "bin"
        self.prefix = root / "prefix"
        self.build = root / "build"
        self.fixtures = root / "fixtures"
        self.log = root / "commands.log"
        self.ver_file = root / "tmux.version"
        for d in (self.bin, self.prefix, self.fixtures):
            d.mkdir(parents=True)
        _fixture_tar(self.fixtures / "libevent.tar.gz", "libevent-2.1.12-stable")
        _fixture_tar(self.fixtures / "ncurses.tar.gz", "ncurses-6.4")
        _fixture_tar(self.fixtures / "tmux.tar.gz", "tmux-3.3a")
        self.sha = {name: hashlib.sha256((self.fixtures / name).read_bytes()).hexdigest()
                    for name in ("libevent.tar.gz", "ncurses.tar.gz", "tmux.tar.gz")}
        self.ver_file.write_text("2.9a\n", encoding="utf-8")
        if tools:
            self._install_tools()
        self._install_pm()

    def posix(self, p: Path) -> str:
        """给脚本内部用的路径：Windows 上转成 MSYS 形式（/d/TEMP/...）。

        `tar -f D:/x` 会把 D: 当成远端主机；MSYS 形式没有冒号。PATH 里仍用原生
        Windows 形式（见 env()），那里 `;` 才是分隔符。"""
        text = str(p).replace("\\", "/")
        if os.name == "nt":
            m = re.match(r"^([A-Za-z]):/(.*)$", text)
            if m:
                return "/" + m.group(1).lower() + "/" + m.group(2)
        return text

    def _install_tools(self) -> None:
        _exe(self.bin / "cc", """\
            #!/bin/sh
            printf 'cc %s\\n' "$*" >> "$KC_LOG"
            case "$*" in
              */tc.c*) want=curses ;;
              */t.c*) want=event ;;
              *) want= ;;
            esac
            if [ -n "$want" ] && [ -f "$KC_PREFIX/include/$want.h" ]; then
              exit 0
            fi
            exit "${KC_CC_RC:-1}"
            """)
        _exe(self.bin / "pkg-config", """\
            #!/bin/sh
            exit "${KC_PKGCONFIG_RC:-1}"
            """)
        _exe(self.bin / "timeout", """\
            #!/bin/sh
            shift
            exec "$@"
            """)
        _exe(self.bin / "make", """\
            #!/bin/sh
            printf 'make %s %s\\n' "$PWD" "$*" >> "$KC_LOG"
            case "$PWD" in
              *libevent*) comp=libevent ;;
              *ncurses*) comp=ncurses ;;
              *tmux*) comp=tmux ;;
              *) comp=other ;;
            esac
            if [ "${1:-}" = install ]; then
              case $comp in
                libevent)
                  mkdir -p "$KC_PREFIX/include" "$KC_PREFIX/lib"
                  : > "$KC_PREFIX/include/event.h" ;;
                ncurses)
                  mkdir -p "$KC_PREFIX/include" "$KC_PREFIX/lib"
                  : > "$KC_PREFIX/include/curses.h" ;;
                tmux)
                  mkdir -p "$KC_PREFIX/bin"
                  { printf '#!/bin/sh\\n'; printf 'printf "tmux %s\\\\n"\\n' "${KC_NEW_TMUX_VER:-3.3a}"; } > "$KC_PREFIX/bin/tmux"
                  chmod +x "$KC_PREFIX/bin/tmux"
                  printf '%s\\n' "${KC_NEW_TMUX_VER:-3.3a}" > "$KC_TMUX_VER_FILE" ;;
              esac
              exit 0
            fi
            if [ "${KC_MAKE_FAIL_FOR:-}" = "$comp" ]; then
              printf 'make: *** [%s] Error 1\\n' "$comp" >&2
              exit 2
            fi
            exit 0
            """)

    def _install_pm(self) -> None:
        _exe(self.bin / "dnf", """\
            #!/bin/sh
            printf 'dnf %s\\n' "$*" >> "$KC_LOG"
            case " $* " in
              *" tmux "*)
                if [ -n "${KC_PM_TMUX_VER:-}" ]; then
                  printf '%s\\n' "$KC_PM_TMUX_VER" > "$KC_TMUX_VER_FILE"
                  exit 0
                fi
                exit "${KC_PM_RC:-1}" ;;
            esac
            exit "${KC_PM_RC:-1}"
            """)
        _exe(self.bin / "curl", """\
            #!/bin/sh
            printf 'curl %s\\n' "$*" >> "$KC_LOG"
            dest=''
            url=''
            while [ $# -gt 0 ]; do
              case $1 in
                -o) dest=$2; shift 2 ;;
                --retry) shift 2 ;;
                *) url=$1; shift ;;
              esac
            done
            case $url in
              https://github.com/*)
                if [ "${KC_CURL_BLOCK_GITHUB:-}" = 1 ]; then
                  echo 'curl: (52) Empty reply from server' >&2
                  exit 52
                fi ;;
            esac
            case $url in
              *libevent*) cp "$KC_FIXTURES/libevent.tar.gz" "$dest" ;;
              *ncurses*) cp "$KC_FIXTURES/ncurses.tar.gz" "$dest" ;;
              *tmux*) cp "$KC_FIXTURES/tmux.tar.gz" "$dest" ;;
              *) exit 22 ;;
            esac
            """)
        _exe(self.bin / "tmux", """\
            #!/bin/sh
            if [ -f "$KC_TMUX_VER_FILE" ]; then
              printf 'tmux %s\\n' "$(cat "$KC_TMUX_VER_FILE")"
              exit 0
            fi
            exit 127
            """)

    def env(self, **extra: str) -> dict:
        path = os.pathsep.join([str(self.prefix / "bin"), str(self.bin),
                                str(Path(_posix_sh()).parent)])
        env = dict(os.environ)
        env.pop("TMUX", None)
        env.pop("TMUX_PANE", None)
        env.update({
            "PATH": path,
            "KC_LOG": self.posix(self.log),
            "KC_PREFIX": self.posix(self.prefix),
            "KC_TMUX_PREFIX": self.posix(self.prefix),
            "KC_TMUX_BUILD_DIR": self.posix(self.build),
            "KC_TMUX_VER_FILE": self.posix(self.ver_file),
            "KC_FIXTURES": self.posix(self.fixtures),
        })
        env.update(extra)
        return env

    def run(self, script: str | None = None, patch_sha: bool = True,
            **extra: str) -> subprocess.CompletedProcess:
        script = server._tmux_installer_script() if script is None else script
        if patch_sha:
            # 测试用的假源码包不可能有官方 SHA256；把期望值换成 fixture 自己的，
            # 校验逻辑仍然真跑（patch_sha=False 的用例则故意让它对不上）。
            script = (script
                      .replace(server.LIBEVENT_SRC_SHA256, self.sha["libevent.tar.gz"])
                      .replace(server.TMUX_SRC_SHA256, self.sha["tmux.tar.gz"])
                      .replace(server.NCURSES_SRC_SHA256, self.sha["ncurses.tar.gz"]))
        return subprocess.run([_posix_sh()], input=script, capture_output=True,
                              env=self.env(**extra), encoding="utf-8", errors="replace")

    def marks(self, proc: subprocess.CompletedProcess) -> list[tuple[str, list[str]]]:
        return server._tmux_install_marks(proc.stdout.splitlines())


def marks_of(proc: subprocess.CompletedProcess) -> list[tuple[str, list[str]]]:
    return server._tmux_install_marks(proc.stdout.splitlines())


# ---- 脚本本身 ----------------------------------------------------------------


def test_the_installer_is_valid_posix_shell():
    r = subprocess.run([_posix_sh(), "-n"], input=server._tmux_installer_script(),
                       capture_output=True, encoding="utf-8", errors="replace")
    assert r.returncode == 0, r.stderr


def test_the_installer_uses_the_declared_versions_and_no_upstream_script():
    script = server._tmux_installer_script()
    assert server.TMUX_SRC_URL in script
    assert server.LIBEVENT_SRC_URL in script
    assert server.NCURSES_SRC_URL in script
    assert server.LIBEVENT_SRC_SHA256 in script
    assert server.TMUX_SRC_SHA256 in script
    assert server.NCURSES_SRC_SHA256 in script
    assert "cli-agent-orchestrator" not in script
    assert "awslabs" not in script
    assert "rm -rf \"$BD\"" in script          # 失败也清理构建目录
    assert "--enable-overwrite" in script      # ncurses 头文件要落在 include/ 下
    # tmux 只用 ncurses 的 C 接口；C++ 绑定在 GCC 15 上编不过，必须关掉。
    assert "--without-cxx" in script
    assert "--without-cxx-binding" in script
    assert "KC_TMUX_PREFIX" in script          # 测试可重定向安装前缀


def test_the_delivery_line_is_small_enough_and_round_trips():
    cmd = server._tmux_installer_cmd()
    blob = re.search(r"printf %s '([A-Za-z0-9+/=]+)' \| base64 -d \| gzip -d",
                     cmd).group(1)
    decoded = gzip.decompress(base64.b64decode(blob)).decode("utf-8")
    assert decoded == server._tmux_installer_script()
    # 屏幕通道一行太长会等不到回显稳定窗口；安装器正文 gzip+base64 后应远小于 8 KB。
    assert len(cmd) < 8000, len(cmd)


# ---- 判定层 ------------------------------------------------------------------


def test_a_probed_version_below_the_gate_is_a_failure(tmp_path, monkeypatch):
    marks = server._tmux_install_marks(
        ["KCSTAGE|pm|dnf", "KCSTAGE|pkg|0", "KCSTAGE|ver|2.9a",
         "KCSTAGE|result|ok|2.9a"])
    text = server._tmux_install_failure(marks, 0, "tmux 2.9a", [])
    assert "卡在「安装后版本校验」" in text
    assert "2.9a" in text and "3.0" in text
    assert "下一步" in text


def test_a_failed_layer_names_the_layer_and_the_next_step():
    marks = server._tmux_install_marks([
        "KCSTAGE|pm|dnf", "KCSTAGE|pkg|1", "KCSTAGE|ver|2.9a",
        "KCSTAGE|deps|1", "KCSTAGE|tool|ok",
        "KCSTAGE|libevent|failed", "KCSTAGE|result|failed|libevent"])
    text = server._tmux_install_failure(marks, 1, "tmux 2.9a", ["boom"])
    assert "编译 libevent" in text
    assert server.LIBEVENT_SRC_URL in text
    assert "已完成的分层" in text
    assert "包管理器（dnf）安装 tmux：未提供 >= 3.0" in text


def test_a_successful_layered_install_summarises_every_layer():
    marks = server._tmux_install_marks([
        "KCSTAGE|pm|dnf", "KCSTAGE|pkg|1", "KCSTAGE|ver|2.9a",
        "KCSTAGE|deps|1", "KCSTAGE|tool|ok",
        "KCSTAGE|libevent|built", "KCSTAGE|ncurses|built",
        "KCSTAGE|tmux|built", "KCSTAGE|ver|3.3a",
        "KCSTAGE|result|ok|3.3a"])
    summary = server._tmux_install_summary(marks)
    joined = "\n".join(summary)
    assert "libevent：已从源码编译安装" in joined
    assert "ncurses：已从源码编译安装" in joined
    assert "tmux：已从源码编译安装" in joined


def test_the_default_apply_path_runs_the_layered_installer(monkeypatch):
    """默认路径必须投递本地安装器，而不是再回退到上游脚本。"""
    import inspect
    source = inspect.getsource(server._install_tmux_apply)
    assert "_tmux_installer_cmd()" in source
    assert "awslabs" not in source


@pytest.mark.parametrize("version,ok", [
    ("tmux 2.9a", False), ("tmux 3.0", True), ("tmux 3.3a", True),
    ("tmux next-3.6", True), (None, False), ("", False)])
def test_the_version_gate_is_numeric(version, ok):
    assert server._tmux_version_ok(version) is ok


# ---- 脚本层：用假命令真跑 ------------------------------------------------------


def test_layer_one_stops_when_the_package_manager_is_new_enough(tmp_path):
    host = FakeHost(tmp_path, tools=False)
    proc = host.run(KC_PM_TMUX_VER="3.5", KC_PM_RC="0")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    marks = marks_of(proc)
    assert server._tmux_install_value(marks, "pkg") == ["0"]
    assert server._tmux_install_value(marks, "result") == ["ok", "3.5"]
    assert "不需要源码编译" in proc.stdout
    assert "编译 libevent" not in proc.stdout


def test_an_old_package_version_falls_through_to_source_builds(tmp_path):
    host = FakeHost(tmp_path)
    proc = host.run()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    marks = marks_of(proc)
    assert server._tmux_install_value(marks, "pkg") == ["1"]
    assert server._tmux_install_value(marks, "libevent") == ["built"]
    assert server._tmux_install_value(marks, "ncurses") == ["built"]
    assert server._tmux_install_value(marks, "tmux") == ["built"]
    assert server._tmux_install_value(marks, "result") == ["ok", "3.3a"]
    assert "阶段 3/5：源码编译 libevent 2.1.12-stable" in proc.stdout
    assert "阶段 4/5：源码编译 ncurses 6.4" in proc.stdout
    assert "阶段 5/5：源码编译 tmux 3.3a" in proc.stdout
    assert not host.build.exists(), "构建目录失败后/成功后都要清掉"


def test_a_second_run_reuses_the_libraries_it_already_built(tmp_path):
    """上次已经编好 libevent / ncurses、tmux 仍是旧版时，不应把两个库再编一遍。"""
    host = FakeHost(tmp_path)
    first = host.run()
    assert first.returncode == 0, first.stdout + first.stderr
    # 模拟「库已编好、tmux 还没装上」的中间状态：删掉上次装的 tmux，把版本退回 2.9a。
    (host.prefix / "bin" / "tmux").unlink()
    host.ver_file.write_text("2.9a\n", encoding="utf-8")
    host.log.write_text("", encoding="utf-8")
    second = host.run()
    assert second.returncode == 0, second.stdout + second.stderr
    marks = marks_of(second)
    assert server._tmux_install_value(marks, "libevent") == ["have"]
    assert server._tmux_install_value(marks, "ncurses") == ["have"]
    log = host.log.read_text(encoding="utf-8")
    assert "libevent.tar.gz" not in log
    assert "ncurses.tar.gz" not in log
    assert "/ncurses-6.4" not in log


def test_a_missing_libevent_build_is_reported_as_that_layer(tmp_path):
    host = FakeHost(tmp_path)
    proc = host.run(KC_MAKE_FAIL_FOR="libevent")
    assert proc.returncode != 0
    marks = marks_of(proc)
    assert server._tmux_install_value(marks, "result") == ["failed", "libevent"]
    assert "libevent 编译/安装失败" in proc.stdout
    assert not (host.prefix / "include" / "event.h").exists()
    text = server._tmux_install_failure(marks, proc.returncode, "2.9a",
                                        proc.stdout.splitlines())
    assert "编译 libevent 2.1.12-stable" in text
    assert server.LIBEVENT_SRC_URL in text


def test_a_missing_ncurses_build_is_reported_as_that_layer(tmp_path):
    host = FakeHost(tmp_path)
    proc = host.run(KC_MAKE_FAIL_FOR="ncurses")
    assert proc.returncode != 0
    marks = marks_of(proc)
    assert server._tmux_install_value(marks, "libevent") == ["built"]
    assert server._tmux_install_value(marks, "result") == ["failed", "ncurses"]
    assert "ncurses 编译/安装失败" in proc.stdout
    text = server._tmux_install_failure(marks, proc.returncode, "2.9a",
                                        proc.stdout.splitlines())
    assert "编译 ncurses 6.4" in text
    assert server.NCURSES_SRC_URL in text


def test_a_tmux_build_failure_is_reported_as_that_layer(tmp_path):
    host = FakeHost(tmp_path)
    proc = host.run(KC_MAKE_FAIL_FOR="tmux")
    assert proc.returncode != 0
    marks = marks_of(proc)
    assert server._tmux_install_value(marks, "result") == ["failed", "tmux-src"]
    text = server._tmux_install_failure(marks, proc.returncode, "2.9a",
                                        proc.stdout.splitlines())
    assert "编译 tmux 3.3a" in text
    assert server.TMUX_SRC_URL in text


def test_a_build_that_still_answers_an_old_version_never_reports_success(tmp_path):
    """脚本退出 0 但 tmux -V 仍是 2.9a（安装没落到实际路径）→ 必须判定失败。"""
    host = FakeHost(tmp_path)
    proc = host.run(KC_NEW_TMUX_VER="2.9a")
    assert proc.returncode != 0
    marks = marks_of(proc)
    assert server._tmux_install_value(marks, "result") == ["failed", "verify"]
    assert "判定失败" in proc.stdout


def test_a_missing_compiler_stops_before_downloading_anything(tmp_path):
    host = FakeHost(tmp_path, tools=False)
    proc = host.run()
    assert proc.returncode != 0
    marks = marks_of(proc)
    assert server._tmux_install_value(marks, "result") == ["failed", "toolchain"]
    assert "缺少编译工具" in proc.stdout
    assert "curl" not in host.log.read_text(encoding="utf-8")


def test_a_preseeded_source_dir_skips_downloading_entirely(tmp_path):
    host = FakeHost(tmp_path)
    proc = host.run(KC_CURL_BLOCK_GITHUB="1",
                    KC_TMUX_SRC_DIR=host.posix(host.fixtures))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "使用预置源码" in proc.stdout
    assert server._tmux_install_value(marks_of(proc), "result") == ["ok", "3.3a"]
    assert "curl" not in host.log.read_text(encoding="utf-8")


def test_a_blocked_github_falls_back_to_the_mirror(tmp_path):
    host = FakeHost(tmp_path)
    proc = host.run(KC_CURL_BLOCK_GITHUB="1")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    log = host.log.read_text(encoding="utf-8")
    assert "ghproxy.net/https://github.com/libevent" in log
    assert "直连下载失败，改用镜像" in proc.stdout


def test_a_source_package_with_the_wrong_checksum_is_rejected(tmp_path):
    host = FakeHost(tmp_path)
    proc = host.run(patch_sha=False)
    assert proc.returncode != 0
    assert server._tmux_install_value(marks_of(proc), "result") == ["failed", "libevent"]
    assert "SHA256 校验失败" in proc.stdout


def test_offline_package_paths_are_still_supported():
    """离线包那条路没有改动：.deb/.rpm/tar.gz 的命令仍由 _tmux_package_install_cmd 生成。"""
    assert "dpkg -i" in server._tmux_package_install_cmd("/tmp/x.deb")
    assert "rpm -Uvh" in server._tmux_package_install_cmd("/tmp/x.rpm")
    assert "make install" in server._tmux_package_install_cmd("/tmp/x.tar.gz")


# ---- 门控倒计时行清理 ----------------------------------------------------------


def test_the_countdown_line_is_cleared_before_any_conclusion():
    cmd = server._tmux_gate_ask_cmd("web-1", {"version": "tmux 2.9a"}, 60, "abcd1234")
    clear = "printf '\\r\\033[K\\033[1A\\r\\033[K'"
    assert clear in cmd                                  # 用户按了回车：上移一行再清
    assert "printf '\\r\\033[K'" in cmd                  # 只读到半个键：清当前行
    for conclusion, marker in (("已确认，正在安装 tmux。", "=yes"),
                               ("已取消，继续使用 plain 模式。", "=no"),
                               ("已取消，继续使用 plain 模式。", "=timeout")):
        body = cmd.split(conclusion, 1)[1]
        assert marker in body
        assert "\\n" + conclusion not in cmd             # 不再先换行、把倒计时行留在屏幕上