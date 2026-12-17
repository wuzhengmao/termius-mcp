# 安装说明（DSH + Claude Code）

在一台新机器上装好 termius-mcp，让 **DSH** 和 **Claude Code** 都能通过已经开着的 Termius 操作终端会话。

DSH 与 Claude Code **手工接线**共用**同一个** `server.py`、**同一个** `.venv`，只是各自注册一次。
Claude Code **插件**是例外：`server.py` 与运行时副本随插件分发，venv 建在 `~/.claude/termius-mcp/.venv`，
不需要你手工准备（见第 5 章）。它们靠环境变量区分身份，tab 不会互相打架（见「身份与 tab」）。

全篇以 Windows 为主，macOS / Linux 的差异单独标注。

---

## 目录

1. [前置：Termius 必须开调试端口](#1-前置termius-必须开调试端口)
2. [拿代码](#2-拿代码)
3. [Python 环境](#3-python-环境)
4. [接入 DSH](#4-接入-dsh)
5. [接入 Claude Code](#5-接入-claude-code)
6. [验证清单](#6-验证清单)
7. [身份与 tab](#7-身份与-tab)
8. [使用约定](#8-使用约定)
9. [常见问题](#9-常见问题)
10. [升级](#10-升级)
11. [卸载](#11-卸载)

---

## 1. 前置：Termius 必须开调试端口

这一层是整个方案的地基。**做错了后面全废，而且 MCP 看起来还会「连上了」。**

Termius 必须**彻底退出后重启**，带上调试端口参数：

```powershell
# Windows
Get-Process Termius -ErrorAction SilentlyContinue | Stop-Process -Force
Start-Process "$env:LOCALAPPDATA\Programs\Termius\Termius.exe" `
  -ArgumentList '--remote-debugging-address=127.0.0.1','--remote-debugging-port=9222'
```

```bash
# macOS
osascript -e 'quit app "Termius"'; sleep 2
open -na Termius --args --remote-debugging-port=9222
```

验证：

```powershell
Invoke-RestMethod http://127.0.0.1:9222/json/version
# 或者
curl http://127.0.0.1:9222/json/version
```

拿到一段 JSON 才算通过。**拿不到 JSON 就不要往下走。**

两个必须知道的坑：

- **正在运行的 Termius 会忽略这个参数。** 只 `Start-Process` 而不先 `Stop-Process`，等于什么都没做。
- **二次启动只会把已有窗口切到前台**，不会新开一个带端口的进程。所以「改端口 → 重新双击图标」是不生效的，必须先杀干净。

> 调试端口会把**解密后的 vault** 暴露给本机每一个进程，只要 Termius 开着就一直是敞开的。用之前读一遍 [SECURITY.md](../SECURITY.md)。端口只绑 `127.0.0.1`，不对局域网开放。

想省掉每次手打参数：把上面那两条命令存成 `.ps1`，或者改快捷方式的「目标」末尾追加两个参数。

---

## 2. 拿代码

```bash
git clone https://github.com/wuzhengmao/termius-mcp D:/git/termius-mcp
```

**不要用 `dk23lhl/termius-mcp`。** 两个仓库都公开，但是两份不同的代码。本仓库（`wuzhengmao/termius-mcp`）才有：

- `open_local_tab` —— 主动开一个干净的本机 tab
- `(客户端前缀, session_tag)` 身份隔离 —— 多个客户端共用一个 Termius 时互不干扰

原版这两个功能都没有。

---

## 3. Python 环境

> 用 Claude Code **插件**的读者可以跳过本章：插件会在首次启动时自己建 venv、装依赖。
> 本章适用于 DSH 与 Claude Code 手工接线。

`server.py` 头部用 PEP 723 声明了依赖（`requires-python >= 3.11`），两种装法二选一。

### 3a. 有 uv（推荐，零安装）

不用建 venv，MCP 客户端直接配：

```json
{
  "command": "uv",
  "args": ["run", "--quiet", "--script", "/path/to/server.py"]
}
```

依赖会在首次运行时自动拉进 uv 的缓存。

### 3b. 没有 uv（显式 venv）

```powershell
# Windows
python -m venv D:\git\termius-mcp\.venv
D:\git\termius-mcp\.venv\Scripts\pip install "mcp==1.27.0" "websockets==17.2"
```

```bash
# macOS / Linux
python3 -m venv D:/git/termius-mcp/.venv
D:/git/termius-mcp/.venv/bin/pip install "mcp==1.27.0" "websockets==17.2"
```

记录两个路径，后面两处注册都要用：

| 平台 | 解释器 | 脚本 |
| --- | --- | --- |
| Windows | `D:\git\termius-mcp\.venv\Scripts\python.exe` | `D:\git\termius-mcp\server.py` |
| macOS / Linux | `D:/git/termius-mcp/.venv/bin/python` | `D:/git/termius-mcp/server.py` |

Python 需要 ≥ 3.11（本机基准 3.12.3）。`pydantic`、`httpx` 等是 `mcp` 的传递依赖，不用手写。

> `.venv` **不能跨平台拷贝**。Windows 的 `.venv\Scripts\` 到 macOS 上是 `.venv/bin/`，必须重建。

---

## 4. 接入 DSH

DSH 不通过全局配置注册 MCP，而是走**插件包**（bundle）。推荐直接装 npm 上的
`dsh-termius-mcp`；只有想改插件目录里的路径或本地开发时，才用后一种「本地插件目录」方式。

### 4a. npm 安装（推荐）

```bash
dsh plugin add dsh-termius-mcp
```

不写版本号即安装最新发布版；要固定某个版本就在包名后加 `@<版本>`。
包内自带 `runtime/server.py`、`runtime/bridge.js` 与技能。首次启动会自动建 venv、装依赖，
并自动设好 `TERMIUS_CLIENT=dsh`、工具超时与 `failOnStartupError`，**不需要**手写任何配置。
装完重启 DSH。

> 包发布在公网 npmjs。若本机 npm 指向国内镜像且尚未同步到最新版，可对这一次安装临时指定官方源：
>
> ```bash
> dsh plugin add dsh-termius-mcp --registry=https://registry.npmjs.org
> ```

引导日志在 `<DSH_HOME>/logs/termius-mcp.log`（Windows 一般是 `C:\Users\<你>\.dsh\logs\termius-mcp.log`）。
前置条件、引导流程与排障见 [plugins/deepseek-harness/README.md](../plugins/deepseek-harness/README.md)。

### 4b. 本地插件目录（开发 / 离线）

仓库里的 `plugins/deepseek-harness/` 本身就是一个可安装的 DSH bundle，不需要改任何路径：

```bash
dsh plugin add "file:D:/git/termius-mcp/plugins/deepseek-harness"
```

也可以在 DSH 界面用 **Plugins → Add plugin** 选择该目录。装完**重启 DSH**——
DSH 是单进程，插件加载只在启动时发生。

本地方式与 npm 方式的运行时引导完全一致：`server.py` 与 `bridge.js` 由包内副本提供，
venv 建在 `<DSH_HOME>/termius-mcp/.venv`，日志写 `<DSH_HOME>/logs/termius-mcp.log`。
插件内部已经设好 `TERMIUS_CLIENT=dsh`、180 秒工具超时与 `failOnStartupError: false`，
不需要手写 `cordis.patch.yml`。

> 旧版本要求复制 `@local/termius-mcp` 目录并手改 `cordis.patch.yml` 的三个绝对路径；
> 现在的 bundle 已自包含，那种接法不再需要。

---

## 5. 接入 Claude Code

### 5a. 插件安装（推荐，自动）

仓库里的 `plugins/claude-code/` 是一个 **Claude Code 插件包**（发布为 npm 包 `cc-termius-mcp`）：
装一次同时拿到 `termius` MCP 服务器和 `termius-remote-ops` skill。Python 运行时（venv + 依赖）
由插件在首次启动时自动准备，**不需要**第 3 章的 `.venv`。

```
/plugin marketplace add wuzhengmao/termius-mcp
/plugin install termius-mcp@termius-mcp
```

marketplace 条目指向 npm 上的固定版本，所以不需要 clone 仓库。升级时先
`/plugin marketplace update termius-mcp`，再 `/plugin update termius-mcp@termius-mcp`。

本地开发直接加载 checkout（先同步不入 git 的运行时副本）：

```bash
cd plugins/claude-code && npm run sync
claude --plugin-dir D:/git/termius-mcp/plugins/claude-code
```

装完重开会话（或 `/reload-plugins`）。首次启动要建 venv、装依赖，约需一分钟；这个会话里 MCP 若因启动超时
没连上，装完后在 `/mcp` 里重连一次，或再开一个会话即可。

如果之前按 5b 手工接过：

- `claude mcp remove termius` 删掉旧注册，否则同名 server 会冲突；
- 删除 `~/.claude/skills/termius-remote-ops/`，插件已自带同名 skill。

### 5b. 手工注册（不用插件时）

```bash
claude mcp add --scope user termius -- "D:\git\termius-mcp\.venv\Scripts\python.exe" "D:\git\termius-mcp\server.py"
```

`--scope user` 表示写进 `~/.claude.json`，所有项目通用。macOS / Linux 把解释器换成 `.venv/bin/python`。

验证：

```bash
claude mcp get termius     # 期望 ✓ Connected
```

### 5c. 放行工具权限（必做）

往 `~/.claude/settings.json` 加：

```json
{
  "permissions": {
    "allow": ["mcp__termius__*"]
  }
}
```

**不加这一步，headless 模式下 CC 会静默拒绝每一个 termius 调用**，报错长这样：

```
Claude requested permissions to use mcp__termius__list_hosts, but you haven't granted it yet.
```

这不是「没连上」，是「连上了但没权限」，很容易误判。实际经验是：连内建 `Bash` 都会间歇性被拦，而 termius 通道反而更稳。

### 5d. 写 `~/.claude/CLAUDE.md`

CC 不会自己知道「该用 termius」。要有一份约定告诉它用哪个通道、`session_tag` 怎么填。最小内容：

```markdown
## Termius MCP：每次调用都必须传 session_tag

本机有 MCP server `termius`（`mcp__termius__*`），驱动已经开着的 Termius 桌面应用。

**硬规则：每一个 tab 类工具都要传 `session_tag`，值为当前工作目录的末级目录名。**

- 传 tag：tab 持久复用（标题 `cc-<tag>`），跨调用保持 cwd 和环境变量。
- 不传 tag：`run_command` / `run_script` / `run_on_host` 会开一次性临时 tab，跑完就关，
  用户看不见过程；`open_local_tab`、`claim_terminal`、`read_terminal`、`close_all`
  会直接报错。

**工具是延迟加载的**：第一次用之前要先 `ToolSearch` 查 `termius` 取 schema，
否则会误以为工具不存在。
```

需要更完整的版本，直接复制基准机上的 `~/.claude/CLAUDE.md`。

---

## 6. 验证清单

按顺序过，哪一步断了就停在那里查。

| # | 检查 | 期望 |
| --- | --- | --- |
| 1 | `curl http://127.0.0.1:9222/json/version` | 返回 JSON |
| 2 | 手工接线：`claude mcp get termius`；插件：`/mcp` 里看 `termius` | `✓ Connected` |
| 3 | DSH 里调 `mcp__termius__list_hosts` | 列出该机器上保存的主机 |
| 4 | DSH 里调 `mcp__termius__list_terminal_sessions` | 能看到已打开的 tab |
| 5 | DSH 里调 `mcp__termius__open_local_tab` | 开出一个 `dsh-<tag>` tab，且能在 Termius 界面看到 |
| 6 | CC 里 `ToolSearch "termius"` 后再调 `list_hosts` | 正常返回 |
| 7 | CC 调 `open_local_tab` | 开出一个 `cc-<tag>` tab |

第 5 和第 7 条特意分开：两个客户端的 tab 前缀不同，能各自开出来才算真的隔离装对了。

---

## 7. 身份与 tab

在任意一台机器上，身份都是 **`(客户端前缀, session_tag)`** 这个二元组。

**前缀来自进程环境**，不是调用参数：

| 来源 | 前缀 | 说明 |
| --- | --- | --- |
| `TERMIUS_CLIENT` | 任意值 | 最高优先级。DSH 的插件配置把它设成 `dsh` |
| `CLAUDECODE` | `cc` | Claude Code 启动时自带。优先级高于 `DSH_SESSION_ID`，因为 DSH 会把 CC 当子进程拉起，两套变量都在 |
| `DSH_SESSION_ID` | `dsh` | harness 把变量透传下来时才可用 |
| 都没有 | `agent` | 兜底 |

**`session_tag` 是调用方显式传的**，约定取当前工作区目录名。

后果：

| 情况 | 结果 |
| --- | --- |
| 同一对 `(前缀, tag)` | tab 持久复用，第二个起叫 `-2`；跨调用保持 cwd 与环境变量 |
| 不同前缀，同 tag | **完全隔离**：看不见、关不掉、抢不走、不复用。所以 DSH 和 CC 传同一个 tag 是对的 |
| 不同 tag | 同上，按 tag 各自隔离 |
| 不传 tag | 退化：一次性临时 tab（看不见过程），或直接报错 |

**用户手开的 tab 在任何情况下都不可复用、不可关闭、不可抢占。**

旧版本写入的、没有前缀字段的 `.opened` / `.claim` 记录一律视为无主，谁也接管不了。

**跨机器完全不互通。** 调试端口是本机 `127.0.0.1`，锁目录也在本机（Windows 是 `%LOCALAPPDATA%\termius-mcp\locks`，其他平台是 `/tmp/termius-mcp-locks-<uid>`），Termius 会话各是各的。A 机的 DSH 无法操作 B 机的 Termius —— 那种需求要走 SSH，是另一回事。

---

## 8. 使用约定

装好之后，日常操作的建议口径（DSH 和 CC 一致）：

| 做什么 | 走哪 |
| --- | --- |
| 远程任何操作 | `mcp__termius__*` |
| 本机文件读写 | `ops_*` / 读写工具直接做（不产生副作用，不必刷到终端） |
| 本机其余一切命令，**包括只读的** | `open_local_tab` + `run_command` / `run_script` |
| Termius 本身坏了 | 才用 bash 应急，且要在回答里点明 |

**为什么连只读命令也要走终端**：一是每条命令都落在用户眼前的真实 tab 里，能看见、能打断、能接管；二是 tab 跨调用保持 cwd 与环境变量，后续命令接着跑。

**`run_script` 在 PowerShell tab 上必须显式给 `interpreter=`**（`powershell` / `bash` / `python3`），不要指望默认值；脚本自带 `#!` 行则不用传。另外 `run_command` **拒绝多行**（会提示 `one command per call (no newlines); use run_script for a script`），多行任务一律走 `run_script`。

---

## 9. 常见问题

**工具列表里没有 `mcp__termius__*`**
先查第 1 步的 `curl`。
- DSH：检查插件是否真的 `applied`，以及有没有重启 DSH。
- Claude Code 插件：首次启动要建 venv、装依赖，可能超过 MCP 启动超时；看
  `~/.claude/termius-mcp/logs/launch.log`，装完后 `/mcp` 重连或重开会话。
- 手工接线：确认注册存在并重启客户端。

**CC 报 `haven't granted it yet`**
少了 5c 的 `permissions.allow`。这是静默拒绝，不是连接失败。

**Claude Code 插件装完，`/mcp` 里 `termius` 是 failed**
看 `~/.claude/termius-mcp/logs/launch.log`。首次安装的那次会话连不上是预期——装完后重开会话，
或在 `/mcp` 里重连一次。日志停在「找不到 Python 3.11+」就装 Python 后重试。

**`claude mcp list` 报 `Conflicting scopes`**
手工注册与插件提供了同名 `termius`。删掉手工那份：`claude mcp remove termius -s user`
（或 `-s project`），重开会话。

**CC 说找不到 termius 工具**
工具是延迟加载的，先 `ToolSearch "termius"`。

**`open_local_tab` 抢走了我的前台焦点**
正常行为——它就是要让你看见 agent 在动。`close_all` 会把焦点还回去。

**`run_command` 报 `not claimed`**
先 `claim_terminal` 占用该 tab。claim 空闲 900 秒会过期，过期后重新 claim。

**命令一直不返回**
远程主机在等输入（密码、确认提示）。先用 `read_terminal` 看当前画面，不要盲目重试。

**`git diff` 之类的命令把 tab 卡死**
进了 pager。用 `--no-pager`，或者卡住后 `send_key` 发 `q`。

**刚连上就报 `cursor is not at a shell prompt`**
新 tab 的 shell 还没出提示符。等一秒重试，或先 `read_terminal` 确认出现了 `#` / `$`。

**`run_script` 报 `needs a POSIX shell, or an explicit interpreter=`**
本机 tab 是 PowerShell，必须显式点名解释器，例如 `run_script(script="...", interpreter="powershell", session=..., session_tag=...)`。脚本里带 `#!` 行则不用传。不做任何语言猜测——猜错语言会得到另一个答案。

实测（PowerShell tab，`interpreter="powershell"`）：多行脚本正常执行，**退出码原样透传**（脚本 `exit 7` → `exit=7`），不会被静默吃成 0。

**lock 目录里那些文件能删吗**
`<tab>.lock`（0 字节）和 `<tab>.shell`（约 137 字节的 shell 探测缓存）是**正常状态文件**，不是垃圾。

---

## 10. 升级

升级方式取决于安装方式：

| 安装方式 | 怎么升级 |
| --- | --- |
| DSH npm 插件 | `dsh plugin add dsh-termius-mcp@<新版本>`，然后重启 DSH |
| Claude Code 插件 | `/plugin marketplace update termius-mcp` → `/plugin update termius-mcp@termius-mcp`，然后重开会话 |
| 手工接线 / DSH 本地插件目录 | `git pull` 换代码，重启客户端 |

MCP 进程是客户端启动时拉起的；不重载、不重启，跑的仍是内存里的旧代码。

手工接线时：

```bash
cd D:\git\termius-mcp
git pull
```

**依赖没变就不用碰 venv。** `server.py` 顶部的 PEP 723 头写死了 `mcp==1.27.0` 和
`websockets==17.2`，只有这两个版本号变了才需要重装：

```powershell
# 走 3b（显式 venv）的那条路
.\.venv\Scripts\python.exe -m pip install "mcp==1.27.0" "websockets==17.2"
```

### 重启客户端

| 客户端 | 怎么让它用上新代码 |
| --- | --- |
| DSH（npm 插件） | 先 `dsh plugin add dsh-termius-mcp@<新版本>`，再退出 DSH 重开 |
| DSH（本地插件目录） | 退出 DSH 再打开。MCP 子进程由它拉起，DSH 一退，子进程跟着退 |
| Claude Code（插件） | `/plugin marketplace update termius-mcp` → `/plugin update termius-mcp@termius-mcp`，再重开会话 |
| Claude Code（手工注册） | 会话内 `/mcp` → 重连 `termius`；或直接重开一个 CC 会话 |

### 什么时候才需要重装 DSH 插件

用 npm 包时，升级就是 `dsh plugin add dsh-termius-mcp@<新版本>` 再重启，不需要改任何文件。

只有**本地插件目录**方式、且改过该目录自己的 `package.json` / `cordis.patch.yml` 时才需要重装：
工作区里的目录重启 DSH 就够；已经装进 profile 的目录要卸载再装，patch 才会重新应用。

### 0.11 及更早升到 0.12+：会出现孤儿 tab

0.4.8 把身份从「一个 `session_tag` 字符串」换成了「`(客户端前缀, session_tag)` 二元组」。
升级后有两件事看起来像 bug，其实都是设计如此：

1. **第一次调用会新开一个 tab**。新身份在旧 tab 上没有登记，所以不复用——你在
   `dsh-default-workspace` 旁边会多看到一个。
2. **旧 tab 变成孤儿**。旧的 `.opened` / `.claim` 文件没有客户端前缀字段，新代码一律当无主
   处理：看不见、不复用、不可 claim、`close_tab` 也关不掉。**在 Termius 里手动关掉。**

清空状态目录也能达到同样效果，但会连带清掉所有 claim：

```powershell
Remove-Item "$env:LOCALAPPDATA\termius-mcp\locks\*" -Force
```

### 换机器 / 换 DSH profile

- **锁和 claim 不跨机器共享**（`TERMIUS_LOCK_DIR` 是本机目录），所以换机器等于全新安装，
  直接走第 2 章。旧机器上开着的 tab 带不过来，那边手动关掉即可。
- 换 DSH profile 时插件要重新装到目标 profile（第 4 章），两个 profile 各有一份配置。
- `~/.claude/settings.json` 里的 `permissions.allow` 是用户级的，CC 那边换 profile 不用重配。

---

## 11. 卸载

```bash
# Claude Code（插件）
/plugin uninstall termius-mcp@termius-mcp

# Claude Code（手工注册）
claude mcp remove termius

# DSH（npm 插件）
dsh plugin remove dsh-termius-mcp

# DSH（本地插件目录）
#   Plugins → 找到 Termius 会话 → 卸载；或
dsh plugin --profile <name> remove @local/termius-mcp
```

然后重启对应客户端。插件卸载**不会**删除运行时：Claude Code 的在 `~/.claude/termius-mcp/.venv`，
DSH 的在 `<DSH_HOME>/termius-mcp/.venv`，要彻底清理就手动删掉。

状态文件残留在 `%LOCALAPPDATA%\termius-mcp\`（其他平台 `/tmp/termius-mcp-*`），可以直接删。

Termius 那边不用管：quit 之后照常启动，调试端口就没了。

---

## 附：环境变量

完整清单见 [README.md](../README.md#configuration)。常用的几个：

| 变量 | 默认 | 含义 |
| --- | --- | --- |
| `TERMIUS_CDP_PORT` | `9222` | 调试端口 |
| `TERMIUS_CLIENT` | 未设 | 覆盖自动推导的客户端前缀 |
| `TERMIUS_LOCK_DIR` | Windows `%LOCALAPPDATA%\termius-mcp\locks`，其他 `/tmp/termius-mcp-locks-<uid>` | claim 与锁文件。**所有客户端必须一致** |
| `TERMIUS_FILE_DIR` | Windows `%LOCALAPPDATA%\termius-mcp\files`，其他 `/tmp/termius-mcp-files-<uid>` | `get_file` 的落盘目录 |
| `TERMIUS_CLAIM_IDLE` | `900` | claim 空闲多少秒后过期 |
| `TERMIUS_HOSTKEY` | `add` | 首次连接主机时的 host key 策略 |
| `TERMIUS_TMUX` | `auto` | 自动探测并承载 tmux；`off`（或 `0`/`no`/`false`/`disable`/`disabled`）让所有标签保持 plain 模式 |
| `TERMIUS_TMUX_EARLY_DASH` | `1` | 标签进入 tmux 时立即创建工作窗口与 dashboard；`off` 恢复由第一次 `progress` 按需创建 |
| `TERMIUS_TMUX_DASH_IDLE` | `1800` | 面板状态文件多少秒没有因 `progress` 更新就自停并交还 shell；`0`/`off` 关闭，支持 `30m` / `1h` |