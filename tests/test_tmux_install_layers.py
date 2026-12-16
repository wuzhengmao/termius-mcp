"""tmux 分层安装：包管理器 → 构建依赖 → 源码编译 libevent / ncurses / tmux。

两类测试：

- 判定层：喂假的 KCSTAGE 行，验证「脚本退出 0」不等于成功，重新探测到的版本
  低于 3.0 必须报失败，并说清楚卡在哪一层。
- 脚本层：在 POSIX shell 里用假命令（dnf / cc / pkg-config / curl / make）真跑
  安装器，覆盖主路径（包管理器版本不够 → 编译依赖 → 源码编译）和 libevent /
  ncurses 兜底路径；fixture 里的「源码包」是本地生成的小 tar.gz，不联网。
"""
import asyncio
import hashlib
import io
import os
import re
import shlex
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
        _fixture_tar(self.fixtures / "libevent.tar.gz",
                     "libevent-" + server.LIBEVENT_SRC_VERSION)
        _fixture_tar(self.fixtures / "ncurses.tar.gz",
                     "ncurses-" + server.NCURSES_SRC_VERSION)
        _fixture_tar(self.fixtures / "tmux.tar.gz",
                     "tmux-" + server.TMUX_SRC_VERSION)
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
            out=''
            prev=''
            for a in "$@"; do
              [ "$prev" = -o ] && out=$a
              prev=$a
            done
            case "$*" in
              *lv.c*)
                case " $* " in
                  *" -I$KC_PREFIX/include "*)
                    [ -f "$KC_PREFIX/include/event.h" ] || exit 1
                    ver=$(cat "$KC_PREFIX/.libevent-ver" 2>/dev/null || echo "@LIBEVENT_VER@") ;;
                  *) ver=${KC_FAKE_SYS_LIBEVENT_VER:-} ;;
                esac ;;
              *nv.c*)
                case " $* " in
                  *" -I$KC_PREFIX/include "*)
                    [ -f "$KC_PREFIX/include/curses.h" ] || exit 1
                    ver=$(cat "$KC_PREFIX/.ncurses-ver" 2>/dev/null || echo "@NCURSES_VER@") ;;
                  *) ver=${KC_FAKE_SYS_NCURSES_VER:-} ;;
                esac ;;
              *) exit "${KC_CC_RC:-1}" ;;
            esac
            [ -n "$ver" ] || exit 1
            [ -n "$out" ] || exit 1
            { printf '#!/bin/sh\\n'; printf 'printf "%%s\\\\n" "%s"\\n' "$ver"; } > "$out"
            chmod 755 "$out"
            exit 0
            """.replace("@LIBEVENT_VER@", server.LIBEVENT_SRC_VERSION)
                .replace("@NCURSES_VER@", server.NCURSES_SRC_VERSION))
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
                  : > "$KC_PREFIX/include/event.h"
                  : > "$KC_PREFIX/lib/libevent.so"
                  printf '%s\\n' "${KC_NEW_LIBEVENT_VER:-@LIBEVENT_VER@}" > "$KC_PREFIX/.libevent-ver" ;;
                ncurses)
                  mkdir -p "$KC_PREFIX/include" "$KC_PREFIX/lib"
                  : > "$KC_PREFIX/include/curses.h"
                  : > "$KC_PREFIX/lib/libncurses.so"
                  : > "$KC_PREFIX/lib/libtinfo.so"
                  printf '%s\\n' "${KC_NEW_NCURSES_VER:-@NCURSES_VER@}" > "$KC_PREFIX/.ncurses-ver" ;;
                tmux)
                  mkdir -p "$KC_PREFIX/bin"
                  { printf '#!/bin/sh\\n'; printf 'printf "tmux %s\\\\n"\\n' "${KC_NEW_TMUX_VER:-@TMUX_VER@}"; } > "$KC_PREFIX/bin/tmux"
                  chmod +x "$KC_PREFIX/bin/tmux"
                  printf '%s\\n' "${KC_NEW_TMUX_VER:-@TMUX_VER@}" > "$KC_TMUX_VER_FILE" ;;
              esac
              exit 0
            fi
            printf '  CC fake-%s.o\\n' "$comp"
            [ -n "${KC_FAKE_MAKE_SLEEP:-}" ] && sleep "$KC_FAKE_MAKE_SLEEP"
            if [ "${KC_MAKE_FAIL_FOR:-}" = "$comp" ]; then
              printf 'make: *** [%s] Error 1\\n' "$comp" >&2
              exit 2
            fi
            exit 0
            """.replace("@TMUX_VER@", server.TMUX_SRC_VERSION)
                .replace("@LIBEVENT_VER@", server.LIBEVENT_SRC_VERSION)
                .replace("@NCURSES_VER@", server.NCURSES_SRC_VERSION))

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
            for a in "$@"; do
              case $a in
                https://*|http://*) url=$a ;;
              esac
            done
            case " $* " in
              *" -fsSIL "*)
                case $url in
                  *libevent*) n=$(wc -c < "$KC_FIXTURES/libevent.tar.gz") ;;
                  *ncurses*) n=$(wc -c < "$KC_FIXTURES/ncurses.tar.gz") ;;
                  *tmux*) n=$(wc -c < "$KC_FIXTURES/tmux.tar.gz") ;;
                  *) exit 6 ;;
                esac
                printf 'HTTP/1.1 200 OK\\r\\nContent-Length: %s\\r\\n\\r\\n' "$n"
                exit 0 ;;
            esac
            while [ $# -gt 0 ]; do
              case $1 in
                -o) dest=$2; shift 2 ;;
                --retry) shift 2 ;;
                --connect-timeout) shift 2 ;;
                *) shift ;;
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
              *libevent*) src="$KC_FIXTURES/libevent.tar.gz" ;;
              *ncurses*) src="$KC_FIXTURES/ncurses.tar.gz" ;;
              *tmux*) src="$KC_FIXTURES/tmux.tar.gz" ;;
              *) exit 22 ;;
            esac
            if [ -n "${KC_CURL_SLEEP:-}" ]; then
              n=$(wc -c < "$src")
              third=$(( n / 3 + 1 ))
              head -c "$third" "$src" > "$dest"
              sleep 1
              tail -c +$(( third + 1 )) "$src" | head -c "$third" >> "$dest"
              sleep 1
              tail -c +$(( third * 2 + 1 )) "$src" >> "$dest"
            else
              cp "$src" "$dest"
            fi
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
        sockets = self.root / "tmux-sockets"
        sockets.mkdir(exist_ok=True)
        env.update({
            "PATH": path,
            "KC_LOG": self.posix(self.log),
            "KC_PREFIX": self.posix(self.prefix),
            "KC_TMUX_PREFIX": self.posix(self.prefix),
            "KC_TMUX_BUILD_DIR": self.posix(self.build),
            "KC_TMUX_VER_FILE": self.posix(self.ver_file),
            "KC_FIXTURES": self.posix(self.fixtures),
            # 安装器的阶段 0 会清 tmux socket；测试里指到临时目录，绝不碰本机 /tmp。
            "TMUX_TMPDIR": self.posix(sockets),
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


def test_the_installer_runs_from_a_staged_file():
    cmd = server._tmux_installer_run_cmd(
        "/tmp/.kc-tmux-install-abcd.sh",
        {"KC_TMUX_SRC_DIR": "/tmp/kc-tmux-src-abcd",
         "KC_TMUX_FORCE_OFFLINE": "1"})
    assert "sh /tmp/.kc-tmux-install-abcd.sh" in cmd
    assert "KC_TMUX_SRC_DIR=/tmp/kc-tmux-src-abcd" in cmd
    assert "KC_TMUX_FORCE_OFFLINE=1" in cmd
    assert "rm -f /tmp/.kc-tmux-install-abcd.sh" in cmd
    assert "base64" not in cmd


class _FakeSftpPage:
    def __init__(self, short: bool = False):
        self.puts: list[tuple[str, int, bytes]] = []
        self.short = short

    async def call(self, method, sid, *args):
        assert method == "sftpPut"
        src, remote, mode, size, _timeout = args
        data = Path(src).read_bytes()
        assert len(data) == size
        self.puts.append((remote, mode, data))
        return {"size": size - 1 if self.short else size, "md5": None}


def test_the_installer_is_staged_locally_for_a_local_tab():
    s = {"id": "e94836de", "name": "local", "protocol": "local"}
    run_path, local, remote = asyncio.run(
        server._tmux_stage_installer_target(None, s, "posix", 30, wsl=False))
    try:
        assert remote is None
        assert Path(run_path) == local.resolve()
        assert local.read_text(encoding="utf-8") == server._tmux_installer_script()
    finally:
        local.unlink(missing_ok=True)


def test_the_installer_is_uploaded_over_sftp_for_an_ssh_target():
    s = {"id": "e94836de", "name": "host", "protocol": "ssh"}
    page = _FakeSftpPage()
    run_path, local, remote = asyncio.run(
        server._tmux_stage_installer_target(page, s, "posix", 30, wsl=False))
    try:
        assert remote == run_path
        assert remote.startswith("/tmp/.kc-tmux-install-")
        assert page.puts and page.puts[0][0] == remote
        assert page.puts[0][1] == 0o700
        assert page.puts[0][2] == server._tmux_installer_script().encode()
    finally:
        local.unlink(missing_ok=True)


def test_an_incomplete_installer_upload_is_refused():
    s = {"id": "e94836de", "name": "host", "protocol": "ssh"}
    with pytest.raises(RuntimeError, match="上传不完整"):
        asyncio.run(server._tmux_stage_installer_target(
            _FakeSftpPage(short=True), s, "posix", 30, wsl=False))


def test_the_source_versions_are_the_current_stable_releases():
    assert server.TMUX_SRC_VERSION == "3.8a"
    assert server.LIBEVENT_SRC_VERSION == "2.1.13-stable"
    assert server.NCURSES_SRC_VERSION == "6.5"
    assert server.TMUX_SRC_URL.endswith("/3.8a/tmux-3.8a.tar.gz")
    assert server.LIBEVENT_SRC_URL.endswith(
        "/release-2.1.13-stable/libevent-2.1.13-stable.tar.gz")
    assert server.NCURSES_SRC_URL.endswith("/ncurses-6.5.tar.gz")
    for sha in (server.TMUX_SRC_SHA256, server.LIBEVENT_SRC_SHA256,
                server.NCURSES_SRC_SHA256):
        assert re.fullmatch(r"[0-9a-f]{64}", sha)


def test_version_and_verbose_overrides_reach_both_sides(monkeypatch):
    monkeypatch.setenv("KC_TMUX_SRC_VERSION", "3.9")
    monkeypatch.setenv("KC_TMUX_SRC_SHA256", "A" * 64)
    monkeypatch.setenv("KC_TMUX_VERBOSE", "1")
    tmux = server._tmux_src_specs()[0]
    assert tmux["version"] == "3.9"
    assert tmux["url"].endswith("/3.9/tmux-3.9.tar.gz")
    assert tmux["sha256"] == "a" * 64
    monkeypatch.delenv("KC_TMUX_SRC_SHA256")
    assert server._tmux_src_specs()[0]["sha256"] == ""   # 未提供就不拿旧校验和卡它
    script = server._tmux_installer_script()
    assert "KC_TMUX_SRC_VERSION" in script
    assert "KC_TMUX_VERBOSE" in script
    forward = server._tmux_forward_env()
    assert forward["KC_TMUX_SRC_VERSION"] == "3.9"
    assert forward["KC_TMUX_VERBOSE"] == "1"


def test_the_local_cache_dir_is_visible_and_redirectable(monkeypatch, tmp_path):
    redirect = tmp_path / "cache"
    monkeypatch.setenv(server.TMUX_SRC_CACHE_ENV, str(redirect))
    assert server._tmux_src_cache_dir() == redirect
    monkeypatch.delenv(server.TMUX_SRC_CACHE_ENV)
    default = server._tmux_src_cache_dir()
    assert default.name == "tmux-src" and "termius-mcp" in default.parts


class _Notes:
    def __init__(self):
        self.lines: list[str] = []

    async def __call__(self, text: str) -> None:
        self.lines.append(str(text))


def _file_spec(tmp_path: Path, payload: bytes = b"source tarball") -> dict:
    path = tmp_path / "pkg.tar.gz"
    path.write_bytes(payload)
    return {"key": "tmux", "file": "tmux.tar.gz", "version": "test",
            "url": path.as_uri(),
            "sha256": hashlib.sha256(payload).hexdigest(), "mirror": False}


def test_local_download_caches_and_reuses_the_source(monkeypatch, tmp_path):
    monkeypatch.setenv(server.TMUX_SRC_CACHE_ENV, str(tmp_path / "cache"))
    spec = _file_spec(tmp_path)
    monkeypatch.setattr(server, "_tmux_src_specs", lambda: [spec])
    notes = _Notes()
    first = asyncio.run(server._tmux_fetch_sources_local(notes))
    assert first is not None and first[0][1].is_file()
    assert any("本机下载完成" in line for line in notes.lines)
    notes2 = _Notes()
    second = asyncio.run(server._tmux_fetch_sources_local(notes2))
    assert second is not None
    assert any("缓存命中" in line for line in notes2.lines)


def test_a_local_download_with_a_bad_checksum_falls_back(monkeypatch, tmp_path):
    monkeypatch.setenv(server.TMUX_SRC_CACHE_ENV, str(tmp_path / "cache"))
    spec = _file_spec(tmp_path)
    spec["sha256"] = "0" * 64
    monkeypatch.setattr(server, "_tmux_src_specs", lambda: [spec])
    notes = _Notes()
    assert asyncio.run(server._tmux_fetch_sources_local(notes)) is None
    assert any("回退到目标机自行下载" in line for line in notes.lines)


def test_a_local_target_gets_the_cache_dir_and_forced_offline(monkeypatch, tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    cached = cache / "tmux-3.8a.tar.gz"
    cached.write_bytes(b"x")
    monkeypatch.setenv(server.TMUX_SRC_CACHE_ENV, str(cache))

    async def fake_fetch(notes):
        return [({"key": "tmux", "file": "tmux.tar.gz"}, cached)]

    async def no_note(p, s, shell, text):
        return None

    monkeypatch.setattr(server, "_tmux_fetch_sources_local", fake_fetch)
    monkeypatch.setattr(server, "_tmux_tab_note", no_note)
    env, remote = asyncio.run(server._tmux_prepare_sources(
        None, {"id": "x", "name": "local", "protocol": "local"},
        {"kind": "posix"}, "tag", 30, wsl=False))
    assert remote is None
    assert env["KC_TMUX_SRC_DIR"] == str(cache.resolve())
    assert env["KC_TMUX_FORCE_OFFLINE"] == "1"


def test_sources_are_delivered_over_sftp_for_an_ssh_target(monkeypatch, tmp_path):
    cached = tmp_path / "tmux-3.8a.tar.gz"
    cached.write_bytes(b"tarball bytes")
    spec = {"key": "tmux", "file": "tmux.tar.gz", "version": "3.8a",
            "url": "https://example.invalid/tmux-3.8a.tar.gz",
            "sha256": hashlib.sha256(cached.read_bytes()).hexdigest(),
            "mirror": True}

    async def fake_fetch(notes):
        return [(spec, cached)]

    calls: list[tuple[str, bool]] = []

    async def fake_exec(p, s, command, timeout, sudo=False, tag=None):
        calls.append((command, sudo))
        return {"status": "done", "rc": 0, "body": []}

    async def no_note(p, s, shell, text):
        return None

    monkeypatch.setattr(server, "_tmux_fetch_sources_local", fake_fetch)
    monkeypatch.setattr(server, "_tmux_tab_note", no_note)
    monkeypatch.setattr(server, "_exec", fake_exec)
    page = _FakeSftpPage()
    env, remote = asyncio.run(server._tmux_prepare_sources(
        page, {"id": "x", "name": "host", "protocol": "ssh"},
        {"kind": "posix"}, "tag", 30, wsl=False))
    assert remote and remote.startswith("/tmp/kc-tmux-src-")
    assert env["KC_TMUX_SRC_DIR"] == remote
    assert env["KC_TMUX_FORCE_OFFLINE"] == "1"
    assert page.puts and page.puts[0][0] == f"{remote}/tmux.tar.gz"
    assert page.puts[0][2] == cached.read_bytes()
    # 目录必须由 SFTP 用户创建；root 建的目录普通用户写不进去。
    assert any("mkdir" in command and not sudo for command, sudo in calls)


def test_a_failed_local_fetch_leaves_the_target_to_download(monkeypatch):
    async def fake_fetch(notes):
        return None

    async def no_note(p, s, shell, text):
        return None

    monkeypatch.setattr(server, "_tmux_fetch_sources_local", fake_fetch)
    monkeypatch.setattr(server, "_tmux_tab_note", no_note)
    env, remote = asyncio.run(server._tmux_prepare_sources(
        _FakeSftpPage(), {"id": "x", "name": "host", "protocol": "ssh"},
        {"kind": "posix"}, "tag", 30, wsl=False))
    assert env == {} and remote is None


def _installer_function(name: str) -> str:
    """从生成的安装器里原样抠出一个函数的定义。"""
    script = server._tmux_installer_script()
    m = re.search(rf"^{name}\(\) \{{\n(.*?)^\}}", script, re.M | re.S)
    assert m, f"{name} not found in the generated installer"
    return f"{name}() {{\n{m.group(1)}}}\n"


def _run_installer_funcs(body: str) -> subprocess.CompletedProcess:
    """只跑安装器里的版本函数，不执行安装流程。"""
    funcs = "".join(_installer_function(n) for n in ("vnum", "vge", "vok"))
    script = "MIN_MAJOR=3\nMIN_MINOR=0\n" + funcs + body
    return subprocess.run([_posix_sh()], input=script, capture_output=True,
                          encoding="utf-8", errors="replace")


def test_the_version_parser_is_defined_once_and_handles_every_shape():
    script = server._tmux_installer_script()
    assert script.count("\nvnum() {") == 1, "vnum() 只能定义一次"
    assert script.count("\nvge() {") == 1, "vge() 只能定义一次"
    for raw, expected in (("2.1.13-stable", "2.1.13"),
                          ("2.1.12-stable", "2.1.12"),
                          ("6.5", "6.5"), ("3.8a", "3.8"),
                          ("next-3.4", "3.4"), ("v3.8a", "3.8")):
        proc = _run_installer_funcs(f'vnum "{raw}"\n')
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.strip() == expected, (raw, proc.stdout)


def test_the_tmux_gate_accepts_two_and_three_segment_versions():
    for raw, expected in (("3.8a", 0), ("3.0", 0), ("3.0.1", 0),
                          ("next-3.4", 0), ("2.9a", 1), ("2.9.9", 1),
                          ("none", 1), ("", 1)):
        proc = _run_installer_funcs(f'vok "{raw}"\n')
        assert proc.returncode == expected, (raw, proc.returncode, proc.stderr)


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
        "KCSTAGE|tmux|built", f"KCSTAGE|ver|{server.TMUX_SRC_VERSION}",
        f"KCSTAGE|result|ok|{server.TMUX_SRC_VERSION}"])
    summary = server._tmux_install_summary(marks)
    joined = "\n".join(summary)
    assert "libevent：已从源码编译安装" in joined
    assert "ncurses：已从源码编译安装" in joined
    assert "tmux：已从源码编译安装" in joined


def test_the_summary_reports_the_detected_dependency_versions():
    marks = server._tmux_install_marks([
        "KCSTAGE|dver|libevent|2.1.13-stable",
        "KCSTAGE|libevent|built",
        "KCSTAGE|dver|ncurses|6.5",
        "KCSTAGE|ncurses|have",
        "KCSTAGE|tmux|built", f"KCSTAGE|ver|{server.TMUX_SRC_VERSION}"])
    joined = "\n".join(server._tmux_install_summary(marks))
    assert "libevent：已从源码编译安装 2.1.13-stable" in joined
    assert "ncurses：系统开发头文件可用（6.5）" in joined


def test_the_default_apply_path_runs_the_layered_installer(monkeypatch):
    """默认路径必须投递本地安装器，而不是再回退到上游脚本。"""
    import inspect
    source = inspect.getsource(server._install_tmux_apply)
    assert "_tmux_stage_installer_target" in source
    assert "_tmux_prepare_sources" in source
    assert "_tmux_installer_run_cmd" in source
    assert "awslabs" not in source


@pytest.mark.parametrize("version,ok", [
    ("tmux 2.9a", False), ("tmux 3.0", True), ("tmux 3.8a", True),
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
    assert server._tmux_install_value(marks, "result") == [
        "ok", server.TMUX_SRC_VERSION]
    assert (f"阶段 3/5：源码编译 libevent {server.LIBEVENT_SRC_VERSION}"
            in proc.stdout)
    assert (f"阶段 4/5：源码编译 ncurses {server.NCURSES_SRC_VERSION}"
            in proc.stdout)
    assert (f"阶段 5/5：源码编译 tmux {server.TMUX_SRC_VERSION}" in proc.stdout)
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
    assert f"/ncurses-{server.NCURSES_SRC_VERSION}" not in log


def _seed_prefix_libs(host: FakeHost, lev: str, ncur: str) -> None:
    """模拟 $PREFIX 里已有的库：头文件 + 库文件 + 版本标记。"""
    inc = host.prefix / "include"
    lib = host.prefix / "lib"
    inc.mkdir(parents=True, exist_ok=True)
    lib.mkdir(parents=True, exist_ok=True)
    (inc / "event.h").write_text("", encoding="utf-8")
    (lib / "libevent.so").write_text("", encoding="utf-8")
    (host.prefix / ".libevent-ver").write_text(lev + "\n", encoding="utf-8")
    (inc / "curses.h").write_text("", encoding="utf-8")
    (lib / "libncurses.so").write_text("", encoding="utf-8")
    (host.prefix / ".ncurses-ver").write_text(ncur + "\n", encoding="utf-8")


def test_old_dependency_versions_in_the_prefix_are_rebuilt(tmp_path):
    """$PREFIX 里已有 libevent 2.1.12 / ncurses 6.4 时必须重编升级。"""
    host = FakeHost(tmp_path)
    _seed_prefix_libs(host, "2.1.12", "6.4")
    proc = host.run()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "libevent 2.1.12" in proc.stdout
    assert "重新编译升级" in proc.stdout
    assert "ncurses 6.4" in proc.stdout
    marks = marks_of(proc)
    assert server._tmux_install_value(marks, "libevent") == ["built"]
    assert server._tmux_install_value(marks, "ncurses") == ["built"]
    assert f"libevent {server.LIBEVENT_SRC_VERSION} 编译安装完成" in proc.stdout
    assert f"ncurses {server.NCURSES_SRC_VERSION} 编译安装完成" in proc.stdout


def test_sufficient_dependency_versions_in_the_prefix_are_not_rebuilt(tmp_path):
    host = FakeHost(tmp_path)
    _seed_prefix_libs(host, server.LIBEVENT_SRC_VERSION,
                      server.NCURSES_SRC_VERSION)
    host.log.write_text("", encoding="utf-8")
    proc = host.run()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    marks = marks_of(proc)
    assert server._tmux_install_value(marks, "libevent") == ["have"]
    assert server._tmux_install_value(marks, "ncurses") == ["have"]
    log = host.log.read_text(encoding="utf-8")
    assert "libevent.tar.gz" not in log
    assert "ncurses.tar.gz" not in log


def test_a_new_enough_system_library_is_used_without_rebuilding(tmp_path):
    host = FakeHost(tmp_path)
    host.log.write_text("", encoding="utf-8")
    proc = host.run(KC_FAKE_SYS_LIBEVENT_VER=server.LIBEVENT_SRC_VERSION,
                    KC_FAKE_SYS_NCURSES_VER=server.NCURSES_SRC_VERSION)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    marks = marks_of(proc)
    assert server._tmux_install_value(marks, "libevent") == ["have"]
    assert server._tmux_install_value(marks, "ncurses") == ["have"]
    log = host.log.read_text(encoding="utf-8")
    assert "libevent.tar.gz" not in log
    assert "ncurses.tar.gz" not in log


def test_unrecognizable_system_versions_are_treated_as_unusable(tmp_path):
    """拿不到版本就按不可用处理：宁可编一次，也不误判为够新。"""
    host = FakeHost(tmp_path)
    proc = host.run()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    marks = marks_of(proc)
    assert server._tmux_install_value(marks, "libevent") == ["built"]
    assert server._tmux_install_value(marks, "ncurses") == ["built"]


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
    assert f"编译 libevent {server.LIBEVENT_SRC_VERSION}" in text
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
    assert f"编译 ncurses {server.NCURSES_SRC_VERSION}" in text
    assert server.NCURSES_SRC_URL in text


def test_a_tmux_build_failure_is_reported_as_that_layer(tmp_path):
    host = FakeHost(tmp_path)
    proc = host.run(KC_MAKE_FAIL_FOR="tmux")
    assert proc.returncode != 0
    marks = marks_of(proc)
    assert server._tmux_install_value(marks, "result") == ["failed", "tmux-src"]
    text = server._tmux_install_failure(marks, proc.returncode, "2.9a",
                                        proc.stdout.splitlines())
    assert f"编译 tmux {server.TMUX_SRC_VERSION}" in text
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
    assert server._tmux_install_value(marks_of(proc), "result") == [
        "ok", server.TMUX_SRC_VERSION]
    assert "curl" not in host.log.read_text(encoding="utf-8")


def test_a_blocked_github_falls_back_to_the_mirror(tmp_path):
    host = FakeHost(tmp_path)
    proc = host.run(KC_CURL_BLOCK_GITHUB="1")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    log = host.log.read_text(encoding="utf-8")
    assert "ghproxy.net/https://github.com/libevent" in log
    assert "直连下载失败，改用镜像" in proc.stdout


def test_force_offline_still_installs_from_preseeded_sources(tmp_path):
    """目标机完全不能下载时，预置源码仍然要装成功（离线兜底的验收点）。"""
    host = FakeHost(tmp_path)
    proc = host.run(KC_CURL_BLOCK_GITHUB="1", KC_TMUX_FORCE_OFFLINE="1",
                    KC_TMUX_SRC_DIR=host.posix(host.fixtures))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "使用预置源码" in proc.stdout
    assert "目标机下载已禁用" not in proc.stdout
    assert server._tmux_install_value(marks_of(proc), "result") == [
        "ok", server.TMUX_SRC_VERSION]
    assert "curl" not in host.log.read_text(encoding="utf-8")


def test_force_offline_without_the_package_fails_where_it_is_needed(tmp_path):
    host = FakeHost(tmp_path)
    empty = tmp_path / "empty"
    empty.mkdir()
    proc = host.run(KC_TMUX_FORCE_OFFLINE="1", KC_TMUX_SRC_DIR=host.posix(empty))
    assert proc.returncode != 0
    assert "目标机下载已禁用" in proc.stdout
    assert server._tmux_install_value(marks_of(proc), "result") == [
        "failed", "libevent"]
    assert "curl" not in host.log.read_text(encoding="utf-8")


def test_builds_show_compile_unit_lines(tmp_path):
    host = FakeHost(tmp_path)
    proc = host.run()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    for comp in ("libevent", "ncurses", "tmux"):
        assert f"  CC fake-{comp}.o" in proc.stdout


def test_a_silent_build_prints_a_heartbeat(tmp_path):
    host = FakeHost(tmp_path)
    proc = host.run(KC_FAKE_MAKE_SLEEP="2", KC_TMUX_HEARTBEAT="1")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "libevent 编译 进行中" in proc.stdout
    assert "已用" in proc.stdout


def test_verbose_mode_prints_the_raw_build_log(tmp_path):
    host = FakeHost(tmp_path)
    proc = host.run(KC_TMUX_VERBOSE="1")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "fake-configure" in proc.stdout


def test_every_executed_stage_reports_its_elapsed_time(tmp_path):
    host = FakeHost(tmp_path)
    proc = host.run()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "阶段完成：" in proc.stdout and "耗时" in proc.stdout
    assert any(name == "time" for name, _ in marks_of(proc))


def test_a_download_reports_size_and_speed(tmp_path):
    host = FakeHost(tmp_path)
    proc = host.run(KC_CURL_SLEEP="1")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "下载完成：libevent.tar.gz" in proc.stdout
    assert "/s" in proc.stdout
    assert "下载 libevent.tar.gz：" in proc.stdout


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


# ---- 升级前清理旧 tmux --------------------------------------------------------


def _posix_path(path: Path) -> str:
    """给 shell 用的路径：Windows 上转成 MSYS 形式（/d/TEMP/...）。"""
    text = str(path).replace("\\", "/")
    if os.name == "nt":
        m = re.match(r"^([A-Za-z]):/(.*)$", text)
        if m:
            return "/" + m.group(1).lower() + "/" + m.group(2)
    return text


def _run_reaper(tmp_path: Path, entries: str | None, *,
                ancestors: str = " ", uids: str = "1000"
                ) -> tuple[subprocess.CompletedProcess, Path, Path]:
    """把安装器的清理函数抠出来，在真 shell 里跑一遍。

    进程表、祖先链、uid 列表全部用桩喂进去，`kill` 换成只写日志的函数——验证的是
    uid 过滤 / 跳过祖先 server / 计数 / 删 socket 这些逻辑，不会碰到本机任何进程。"""
    log = tmp_path / "kills.log"
    log.write_text("", encoding="utf-8")
    tmuxd = tmp_path / "tmux-tmp"
    tmuxd.mkdir(exist_ok=True)
    funcs = "".join(_installer_function(n) for n in (
        "reap_tmux_uids", "reap_tmux_list", "reap_tmux_ancestors",
        "reap_tmux_kill", "reap_old_tmux"))
    stub_list = ("reap_tmux_list() { return 1; }" if entries is None else
                 f"reap_tmux_list() {{ printf '%s\\n' {shlex.quote(entries)}; }}")
    script = textwrap.dedent("""\
        say() { printf '[termius-mcp] %s\\n' "$*"; }
        mark() { printf 'KCSTAGE|%s\\n' "$*"; }
        sleep() { :; }
        """)
    script += funcs
    script += textwrap.dedent(f"""\
        reap_tmux_uids() {{ printf '%s' {shlex.quote(uids)}; }}
        {stub_list}
        reap_tmux_ancestors() {{ printf '%s' {shlex.quote(ancestors)}; }}
        kill() {{ printf 'kill %s\\n' "$*" >> {shlex.quote(_posix_path(log))}; return 0; }}
        reap_old_tmux
        """)
    env = dict(os.environ)
    env.pop("SUDO_USER", None)
    env["TMUX_TMPDIR"] = _posix_path(tmuxd)
    proc = subprocess.run([_posix_sh()], input=script, capture_output=True,
                          env=env, encoding="utf-8", errors="replace")
    return proc, log, tmuxd


def _seed_socket(tmuxd: Path, uid: str) -> Path:
    d = tmuxd / f"tmux-{uid}"
    d.mkdir(parents=True, exist_ok=True)
    (d / "default").write_text("", encoding="utf-8")
    return d


def _reap_marks(proc: subprocess.CompletedProcess) -> list[list[str]]:
    return [rest for name, rest in marks_of(proc) if name == "reap"]


def test_the_cleanup_covers_the_executor_and_the_pre_sudo_user_only(tmp_path):
    """root（sudo 后）与 daoshu（sudo 前）的 server/client 都要清；别人的不碰。"""
    tmuxd = tmp_path / "tmux-tmp"
    for uid in ("0", "1001", "4242"):
        _seed_socket(tmuxd, uid)
    entries = "\n".join(["111:0:server", "112:1001:server",
                         "113:1001:client", "999:4242:server",
                         "998:4242:client"])
    proc, log, tmuxd = _run_reaper(tmp_path, entries, uids="0 1001")
    assert proc.returncode == 0, proc.stderr
    kills = log.read_text(encoding="utf-8")
    for pid in ("111", "112", "113"):
        assert f"kill -TERM {pid}" in kills
    assert "kill -TERM 999" not in kills
    assert "kill -TERM 998" not in kills
    assert not (tmuxd / "tmux-0" / "default").exists()
    assert not (tmuxd / "tmux-1001" / "default").exists()
    assert (tmuxd / "tmux-4242" / "default").exists()
    assert ["done", "2", "1", "2"] in _reap_marks(proc)


def test_the_pre_sudo_user_is_added_to_the_cleanup_uids(tmp_path):
    """安装器经 sudo 以 root 跑时，root 看不到 daoshu 的 server，必须显式加上 uid。"""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    _exe(bindir / "id", """\
        #!/bin/sh
        if [ "$1" = -u ]; then
          case "${2:-}" in
            '') echo 0; exit 0 ;;
            daoshu) echo 1001; exit 0 ;;
          esac
        fi
        exit 1
        """)
    script = _installer_function("reap_tmux_uids") + "\nreap_tmux_uids\n"
    env = dict(os.environ)
    env.pop("SUDO_USER", None)
    env["PATH"] = os.pathsep.join([str(bindir), str(Path(_posix_sh()).parent)])

    def run(extra: dict) -> subprocess.CompletedProcess:
        return subprocess.run([_posix_sh()], input=script, capture_output=True,
                              env=dict(env, **extra), encoding="utf-8",
                              errors="replace")

    with_sudo = run({"SUDO_USER": "daoshu"})
    assert with_sudo.returncode == 0, with_sudo.stderr
    assert with_sudo.stdout.strip() == "0 1001"
    assert run({}).stdout.strip() == "0"


def test_the_server_the_installer_runs_inside_is_skipped_not_killed(tmp_path):
    """安装器自己就在 tmux 里：杀掉承载它的 server 会把安装半路打断，必须跳过。"""
    tmuxd = tmp_path / "tmux-tmp"
    _seed_socket(tmuxd, "1000")
    _seed_socket(tmuxd, "1001")
    entries = "\n".join(["111:1000:server", "112:1000:client",
                         "221:1001:server", "222:1001:client"])
    proc, log, tmuxd = _run_reaper(tmp_path, entries, ancestors=" 111 ",
                                   uids="1000 1001")
    assert proc.returncode == 0, proc.stderr
    kills = log.read_text(encoding="utf-8")
    assert "kill -TERM 111" not in kills      # 承载安装的 server
    assert "kill -TERM 112" not in kills      # 它的 client 也留在原地
    assert "kill -TERM 221" in kills
    assert "kill -TERM 222" in kills
    assert (tmuxd / "tmux-1000" / "default").exists()
    assert not (tmuxd / "tmux-1001" / "default").exists()
    reap = _reap_marks(proc)
    assert ["done", "1", "1", "1"] in reap
    assert ["skipped", "111"] in reap
    assert "tmux kill-server" in proc.stdout


def test_a_cleanup_that_cannot_enumerate_processes_only_warns(tmp_path):
    proc, _, _ = _run_reaper(tmp_path, None)
    assert proc.returncode == 0, proc.stderr
    assert _reap_marks(proc) == [["failed", "无法枚举进程"]]
    assert "继续安装" in proc.stdout


def test_a_failed_cleanup_does_not_block_the_install(tmp_path):
    """端到端：清理枚举失败只是摘要里的警告，包管理器那一层照常装完。"""
    host = FakeHost(tmp_path, tools=False)
    script = server._tmux_installer_script().replace(
        "\nreap_old_tmux\nstage_end",
        "\nreap_tmux_list() { return 1; }\nreap_old_tmux\nstage_end")
    assert "reap_tmux_list() { return 1; }" in script
    proc = host.run(script=script, KC_PM_TMUX_VER="3.5", KC_PM_RC="0")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    marks = marks_of(proc)
    assert server._tmux_install_value(marks, "result") == ["ok", "3.5"]
    assert server._tmux_install_value(marks, "reap") == ["failed", "无法枚举进程"]
    assert "继续安装" in proc.stdout


def test_the_reap_only_mode_stops_before_any_install_layer(tmp_path):
    """离线包路径先单独跑 REAP_ONLY：清理完就退出，不碰版本、不碰包管理器。"""
    host = FakeHost(tmp_path)
    proc = host.run(KC_TMUX_REAP_ONLY="1")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert server._tmux_install_value(marks_of(proc), "reap")[0] == "done"
    assert "阶段 1/5" not in proc.stdout
    assert not host.log.exists() or host.log.read_text(encoding="utf-8") == ""


def test_the_cleanup_runs_before_any_binary_is_replaced():
    script = server._tmux_installer_script()
    stage0 = script.index('stage_begin "阶段 0/5')
    reap_call = script.index("\nreap_old_tmux\n", stage0)
    stage1 = script.index('stage_begin "阶段 1/5')
    assert stage0 < reap_call < stage1
    assert stage1 < script.index("pm_tmux >/dev/null 2>&1")   # 包管理器换二进制
    assert reap_call < script.index("$MAKE install")          # 源码编译换二进制
    assert script.index('if [ "$REAP_ONLY" = 1 ]') < script.index('mkdir -p "$BD"')


def test_offline_package_installs_are_cleaned_before_the_package_command():
    for install in ("apt-get install -y /tmp/tmux.deb",
                    "curl -fsSL -o /tmp/x.rpm http://h/x.rpm && rpm -Uvh /tmp/x.rpm"):
        cmd = server._tmux_reap_then(install, "/tmp/.kc-tmux-install-abcd.sh")
        assert cmd.startswith("KC_TMUX_REAP_ONLY=1 sh /tmp/.kc-tmux-install-abcd.sh; ")
        assert cmd.index("REAP_ONLY") < cmd.index(install)
        assert cmd.endswith(install)


def test_every_offline_path_stages_the_cleanup_first():
    """两条安装函数各自的两条离线分支（package_path / package_url）都要先清理。"""
    import inspect
    apply_src = inspect.getsource(server._install_tmux_apply)
    assert apply_src.count("_tmux_reap_then(") == 2
    nosudo_src = inspect.getsource(server._install_tmux_nosudo)
    assert nosudo_src.count("await stage_reap(") == 2
    assert "_tmux_reap_then(" in nosudo_src


def test_a_cleanup_that_cannot_be_delivered_is_only_a_warning():
    """清理脚本投递失败（例如没有 SFTP）不能反过来阻断装包。"""
    line = server._tmux_reap_failed_mark(RuntimeError("a | b\nc"))
    marks = server._tmux_install_marks([line])
    assert server._tmux_install_value(marks, "reap") == [
        "failed", "清理脚本无法投递：a / b c"]
    summary = "\n".join(server._tmux_install_summary(marks))
    assert "清理脚本无法投递" in summary
    assert "继续" in summary


def test_the_summary_reports_what_the_cleanup_did():
    marks = server._tmux_install_marks([
        "KCSTAGE|reap|done|2|5|1",
        "KCSTAGE|reap|skipped|2436082",
        "KCSTAGE|pm|dnf", "KCSTAGE|pkg|0", "KCSTAGE|ver|3.5",
        "KCSTAGE|result|ok|3.5"])
    text = "\n".join(server._tmux_install_summary(marks))
    assert "旧 tmux 清理：终止 2 个旧 server、5 个旧 client，删除 1 个残留 socket" in text
    assert "2436082" in text and "tmux kill-server" in text


def test_the_summary_reports_a_failed_cleanup_as_a_warning():
    marks = server._tmux_install_marks(["KCSTAGE|reap|failed|无法枚举进程"])
    text = "\n".join(server._tmux_install_summary(marks))
    assert "旧 tmux 清理失败：无法枚举进程" in text
    assert "继续" in text


def test_the_summary_says_so_when_there_was_nothing_to_clean():
    marks = server._tmux_install_marks(["KCSTAGE|reap|done|0|0|0"])
    text = "\n".join(server._tmux_install_summary(marks))
    assert "没有发现需要清理的 tmux 进程或残留 socket" in text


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