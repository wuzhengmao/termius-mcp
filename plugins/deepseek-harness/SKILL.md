---
name: termius-remote-ops
description: "在 Termius 会话里操作远程主机和本机：连服务器、跑本机或远程命令（构建、测试、git、ls）、查日志、部署、传文件。Use when the task involves SSH to a remote host; running local shell commands such as builds, tests, git, or read-only checks; checking local or remote logs; deploying to or running diagnostics on Linux servers; or inspecting saved hosts. Prefer Termius when the user wants to see or take over what the agent is doing."
---

# 用 Termius 会话操作远程主机

用户有一批已保存的主机（公司内网为主，生产与测试环境混在一起）。所有远程操作都走
`mcp__termius__*`，在用户眼前那个真实的 Termius 终端里进行，而不是终端里一条看不见的
ssh 管道。

## 适用环境

这份技能同时供 **DeepSeek Harness（DSH）** 和 **Claude Code** 使用。正文只在三处依赖环境，
都已就地注明对应关系：

| | DSH | Claude Code |
| --- | --- | --- |
| 文件读写 | `ops_*` / `write` / `edit` | `Read` / `Write` / `Edit` / `Grep` / `Glob` |
| shell 工具 | `bash` / `pwsh` | `Bash` |
| tab 前缀 | `dsh-` | `cc-` |

其余内容完全一致，不要按自己所在的环境去改别的部分。

## 前置检查（每次会话首次调用前做一次）

Termius 必须以 CDP 参数运行，否则所有 `mcp__termius__*` 工具都会连不上：

```
netstat -ano | grep 9222          # 有监听就正常
```

没监听时按顺序查：

1. Termius 根本没开 → 让用户双击桌面图标（三个快捷方式都已带参数）
2. Termius 开着但没带参数 → 需要**完全退出** Termius 再重开。在已运行的实例上再双击只唤醒旧进程，参数不生效
3. 端口被别的程序占了 → `curl -s http://127.0.0.1:9222/json/version` 看返回的是不是 Termius

## 工具速查

| 要做的事 | 怎么调 |
| --- | --- |
| 找主机 | `list_hosts`，可传 `query` 按标签/地址/分组过滤 |
| 一台/多台跑一条命令 | `run_on_host`（**首选**，自己连、自己跑、自己释放） |
| 长任务转后台后查询 | `job_output(job=...)`：自上次查询以来的新增输出、是否结束、退出码；`put_file` / `get_file` 还报已传 / 总量 / 百分比 |
| 多行脚本 | `run_script`，脚本原文直接传，不要折成一行、不要 base64；本机 PowerShell tab 上要写明解释器（`interpreter="powershell"` 或脚本自带 `#!`） |
| bash 语义的一条命令 | `run_bash`：`&&`、`\|\|`、管道、`$(...)`、重定向在 PowerShell / cmd / fish 标签上也按 bash 解释；POSIX 标签等同 `run_command`；跑完把标签目录同步到 bash 结束处 |
| 接管已开的 tab | `claim_terminal` → `run_command` → `release_terminal` |
| 看 tab 现状 | `list_terminal_sessions`、`read_terminal` |
| 传文件 | `put_file`（写入）、`get_file`（取回），走 Termius 自己的 SFTP 通道：终端零输出、无 256KB 上限、密码主机也能用 |
| 关闭自己开的 tab | `close_tab(session)` 关一个；`close_extra_tabs()` 收尾时只留主 tab；`close_all()` 连主 tab 一起关；用户手开/别的 agent 开的 tab 会拒绝 |
| 跑完就关 | `run_on_host(..., close_after=true)` 只关这次**新开**的 tab；复用 tab 不关 |
| 看 tmux pane 池 | `tmux_status`：会话、`control-mode`（借用 dashboard / 独立控制窗 / 无）、每个 pane 的状态/前台命令/空闲时长 |
| 更新任务总览面板 | `progress(title, steps, note, session_tag)`：开工、每完成一步、拿到重要结果时调用；只写状态文件，不打扰任务 pane |
| 立即回收空闲 pane | `tmux_reclaim`：只杀空闲、非 copy-mode、非用户手开的 pane；busy 的一律留下 |
| 装 tmux | `install_tmux`：**先征得用户同意**再调用；默认分层安装器（包管理器 → 源码编译 tmux 3.8a，缺头文件时连 libevent 2.1.13-stable / ncurses 6.5 一起编），源码包先缓存在本机再经 SFTP 投递，支持离线包；只有重探到 `>= 3.0` 才算装成；Windows 装进 WSL。版本可用 `KC_TMUX_SRC_VERSION` 等覆盖，`KC_TMUX_VERBOSE=1` 输出全量构建日志 |
| 自己开本地 tab | `open_local_tab()`：默认**复用本会话空闲的** Local Terminal；忙/脏时等一小会再新开，绝不打断；`new_tab=true` 强制新开。自动命名 `<客户端前缀>-<session_tag>`（`dsh-` / `cc-` / `agent-`），可 `run_command` / `shell_info` / `rename_tab` / `close_tab`；不碰用户的 tab |
| 给 tab 改名 | `rename_tab(session, name)`，只能改本会话自己开的 tab |

**每个 tab 类工具都必须传 `session_tag`**，取值见下面的「身份」一节；不传会退化成看不见的
一次性临时 tab，或直接报错。

### 长任务：到阈值就转后台作业

`run_command`、`run_bash`、`run_script`、`run_on_host`、`put_file`、`get_file`、
`install_tmux` 不会硬等到底。一次调用最多在前台等 `TERMIUS_TOOL_WAIT_SECONDS` 秒
（默认 45，上限 100），任务还没结束就**立刻**返回：

```
[web-1] status=running job=job-a1b2c3d4 (前台等待 45s 后仍未结束，已转交后台作业)
...
(用 job_output(job='job-a1b2c3d4') 取回自上次查询以来的新增输出、运行状态和退出码；作业不会因为这次返回而中止)
```

之后用 `job_output(job=...)` 轮询即可：它只返回**自上次查询以来**的新增输出，并给出
`finished=yes/no`、`exit=N`；`put_file` / `get_file` 的作业还会报
`进度：已传/总量 字节（百分比）`。作业结束后的查询仍可继续调用，会明确显示已完成。
作业保留 2 小时，并按 `session_tag` 隔离（创建时带 tag 的作业，查询时也要带同一个 tag）。

`timeout` 没有变：它约束**作业自己能跑多久**（`run_command` / `run_on_host` 默认 30 秒，
`run_script` 默认 120 秒），到达后作业按原来的方式报告 `status=timeout/running`。
前台等待阈值只决定这次调用什么时候返回句柄，不再和 MCP 客户端的 180 秒硬时限冲突；
阈值可用环境变量 `TERMIUS_TOOL_WAIT_SECONDS` 调整，不用改代码。

## tmux 承载：一个主机一个 tab，任务在 pane 里并行

连接主机 / 打开本机 tab 后，工具会先探测 tmux（Windows 探 WSL 里的，不探原生）：

- **有 tmux**：tab 常驻 attach 到该主机唯一、且始终叫 `agent` 的共享会话——所有客户端、
  所有 `session_tag` 都用它。工作窗按 `<客户端前缀>-<session_tag>` 命名（`dsh-…` /
  `cc-…` / `agent-…`；更多窗口加 `-2`/`-3`，无 tag 的临时标签用 `<prefix>-tmp-<token>`），
  窗口和 pane 都带 `@agent_owner`：一个客户端绝不复用、改写或回收另一个客户端的窗口或
  pane。旧版本留下的 `work` 窗口在重连或下一次 tmux 查询时会自动改名到新格式（只动自己
  owner 的 work 窗口）。命令在任务 pane 里跑：每窗口第 1 格固定是 dashboard，后面最多 3 个
  任务 pane（左右 → 右侧上下 → 左侧上下），第 4 个并发任务开新窗口。带外通道不可用时，优先把本客户端主工作窗的 dashboard 借作控制 pane（先用心跳证明渲染循环是自己的，状态可疑就退回）；只有确实借不到时才临时建立独立控制窗。带外恢复后借用的 dashboard 会自动变回 dashboard 并重启面板，**绝不 kill 那个 pane**。
- **共享 tab**：attach 成功后 tab 会改名为 `tmux`（本机）或 `tmux <地址>`（远程主机，
  例如 `tmux 10.168.4.160`），`<客户端前缀>-<session_tag>` 转而作为 tmux 里的**窗口名**。
  这条 tab 因此可以被别的身份复用——不同的 `session_tag`、不同的客户端（`dsh-` 与 `cc-`）、
  甚至另一个 MCP 进程，都会加入同一个 tab 而不是各开一个，所以一台主机真正只有一个 tab，
  DSH 与 Claude Code 能一起看着同一块屏工作。加入不键入、不读屏：会话级字段从状态文件里
  取，自己的 `<前缀>-<tag>` 工作窗口由第一条命令自动建出来。**共享 tab 优先**：只要目标
  主机存在可加入的共享 tab，`run_command` / `run_bash` / `run_script` / `put_file` /
  `get_file` / `connect_host` / `run_on_host` 就直接进那一个，哪怕本身份自己有别的空闲
  tab；`open_local_tab` 在复用不到自己的空闲 tab 时同样先加入。`new_tab=true` 是显式例外：
  永不加入，它新开的 tab attach 后自己也会变成共享 tab（`tmux-2`、`tmux-3`…）。
  两个 agent 同时冷启动时，新 tab 在改名之前会再查一次：已有同名共享 tab 就加入它、关掉
  自己刚建的那个，命令落在已有的那个上。极端情况下两者几乎同时改名，仍可能各留一个 tab
  （`tmux` 与 `tmux-2`）——这是这条竞态窗口的残余，靠成员记录与 `@agent_owner` 仍然不会
  互相踩到对方的窗口。
  `list_terminal_sessions` 会标 `[shared <标题> members=N]`。共享 tab 还有几条硬规矩：
  `close_tab` 在别的身份还在用时会拒绝；自动收敛绝不关它；带外通道不可用时它**拒绝**
  走屏幕通道（直接报错让你用 `new_tab=true` 单独开），因为往一块多人共用的屏里键入没法
  靠轮流来保证安全。
- **没有 tmux**：不报错，照常 plain 模式，返回值里会说明。需要安装时**先问用户**，再调用
  `install_tmux`（分层安装器会自己编 tmux 3.8a，必要时连 libevent 2.1.13-stable / ncurses 6.5 一起编；源码包先缓存在本机、再经 SFTP 投递，目标机没有外网也能装；也可传离线安装包；Windows 只装进 WSL）。它只认重探到的 `tmux -V >= 3.0`，装不成会说明卡在哪一层。

### Windows 主机：tmux 一律走 WSL

Windows 没有原生 tmux，它只可能在 WSL 里。所以连上一台 Windows 主机时，探测会做两步：
先问本机（`tmux -V`），没有再问 `wsl.exe -e sh -c 'tmux -V'`，**只有 `uname -s` 报
MINGW/MSYS/CYGWIN 时才会去问 WSL**——Linux 主机上绝不会去碰 WSL。

这一点很容易被误判：SSH 连 Windows 时 Termius 给的默认 shell 往往是 **Git Bash**，它是
POSIX、能跑 `sh -c`，可 `tmux` 并不在里面。早期版本只按 shell 种类判断，于是在 Git Bash
上直接报「该主机没有 tmux」，而 WSL 里其实装着一个。现在探测结果会带上「tmux 只在 WSL 里」
这个事实，之后所有 tmux 命令——attach、configure、pick/kill session、带外通道——都自动
经 `wsl.exe`，不需要调用方额外做什么。

对你的影响只有一条：**tmux 里的命令跑在 WSL 的 Linux 里，不在 Git Bash 里**。于是

- 路径是 WSL 视角：Windows 的 `C:\Users\me` 在那边叫 `/mnt/c/Users/me`。
- `run_script` 的脚本会先落到 Windows 的临时目录、再用 `/mnt/...` 名字执行（两边各算一份，
  否则 SFTP 写进去的文件 pane 根本看不见）。问不出 Windows 临时目录时会明确报错，不会瞎猜
  一个 `/tmp`。
- WSL 里能跑 Linux 工具链，但**看不到 Git Bash 的 PATH**；需要 Windows 侧的命令就显式
  `wsl.exe ...` 或 `cmd.exe /c ...`。
- 装了多个发行版时，`wsl.exe` 用的是**默认发行版**；要和 tab 里 attach 的那个一致，就在
  `/etc/wsl.conf` 里设好默认发行版。

agent 的键入**只落在控制 pane**（借用的 dashboard 或兜底独立控制窗）：每次键入前工具会切回它并读状态栏标记确认，确认不了就返回错误、绝不盲打。所以用户随时可以自己切到任务窗看输出，agent 下一条命令会自动回到控制 pane。

**不要做的事**：

- 不要手工 `tmux attach`、`tmux new-session`、`split-window`、`send-keys`、`capture-pane`。
  会话、窗口、pane 池都由工具管理；自己敲会绕开控制 pane 确认。
- 不要因为 tab 里有 tmux 状态栏、窗格边框，或 tab 看起来「忙」就以为命令没跑完：
  **完成判据是结束标记，不是提示符**。看到状态栏不代表任务没结束。
- 不要为了并行自己开多个 tab：同一主机的任务用 pane 并行；只有确实要独立 shell 时才
  `new_tab=true`。

**超时与回收**：任务超时会返回已产生的输出并**保留 pane**（`status=running`）；用
`send_key('ctrl-c', pane='%N')` 中断，用 `tmux_status` 看 pane 池。空闲 pane 会被复用，
超过 `TERMIUS_TMUX_IDLE_TTL`（默认 10 分钟）自动回收；`tmux_reclaim` 可立即清理。
`TERMIUS_TMUX=off` 关闭自动探测与承载。关闭 tab 时只会清理空闲 pane；还有任务在跑就保留
会话，让任务继续。

### 任务总览面板（dashboard）

每个工作窗口的第 1 个 pane 固定是 **dashboard**（`@agent_state=dashboard`），里面跑一个
每秒刷新的渲染循环，读一个按 tab + 客户端身份区分状态文件。它不参与任务分配，所以单窗任务
槽是 **dashboard + 3 个任务 pane**；3 个都忙时照旧开下一个工作窗口。dashboard 被用户
`kill-pane` 掉、或 Termius 重连换了 tab id 时，下一次派发/快照会自动重建或重启渲染循环。

**agent 干活时必须维护这个面板**——它是给旁边看着 Termius 的人用的，不是最后交作业用的
装饰：

- **开 tab / 连上主机后先报预备期**：还没拆出任务清单之前，先调一次 `progress`，
  用 `stage="正在调查 …"` 说明当前在做什么，需要时用 `activity=["读了 …", "核对了 …"]`
  列出最近几步。调查期间持续更新，不要让人对着空白面板等。等任务清单成型后，再改用
  `tasks=[…]`；预备期的阶段与动作会被整块清掉，不会留在任务面板里。
- **委派长时间任务前先更新面板**：派 `claude_code`、后台作业等长任务之前，先调一次
  `progress` 把当前进度和下一步写上，否则面板会停在旧帧。
- **开工先建步骤列表**：任务清单成型后，把「要做什么」写成 3–6 步的 todo 列表。
- **每完成一步就更新一次**：把刚做完的标 `done`、当前那步标 `doing`，需要时补一句
  `note`（比如「已确认 pane 分配逻辑」）。不要攒到最后一次性写。
- **拿到重要结果立刻更新**：测试结果、构建失败、关键决定，放进 `note`（例如
  `note="699 passed / 7 failed"`），人会先看到这一行。
- 参数：`progress(title, steps=[{text, status, note}], note, session_tag, focus=true)`。
  `status` 只能是 `done` / `doing` / `todo`；`title` 一句话说清当前在干什么；
  `note` 是最新的一条重要信息。预备期用
  `progress(stage="正在调查 …", activity=["…"], goal="…", session_tag="…")`；
  `tasks` 一旦出现，阶段与动作就不再显示。每次调用都必须带 `session_tag`。
- 更新只写状态文件，**不会往任何 pane 里 send-keys**，跑着的任务不受影响。不要自己往
  dashboard pane 里敲命令、也不要尝试手动刷新它。
- 焦点策略：更新后服务器**尝试**把焦点切到 dashboard，但只有同时满足「每个 attached
  client 当前都不在用户自己的 pane 上（没有 `@agent_owner` 的 pane 属于用户）」和「最近
  约 3 秒内没有键盘输入（读 tmux 的 `client_activity`）」才会切；任一不满足就只刷新文件、
  不动焦点，返回里会说明原因。用户明确说过「除非我在自己的 pane 上」，这两条就是它的
  可执行化。`focus=false` 可以显式跳过切焦点。
- plain 模式、或 `TERMIUS_TMUX=off` 时没有 dashboard，`progress` 会直接说明并返回，
  这不是错误。

## 主机的三种写法

`list_hosts` 每行末尾是 `#<local_id>`。三种写法都可以传进 `hosts`：

- `#142` —— 精确，**推荐**
- `192.0.2.10` —— 按地址匹配，多台同地址时会报错列候选
- `devbox` —— 按 label 匹配，重名会报错

**坑**：多数主机没有 label，`list_hosts` 第一列对这类主机显示的是地址。
所以看到第一列是 IP，不代表它是地址写法，用它当 label 传也能命中。

`run_on_host` 的 `hosts` 可以是一个字符串，也可以是数组（多台主机依次执行，一台失败不影响其他）。

## 身份：`(客户端前缀, session_tag)`

MCP 协议层拿不到调用方的会话身份，而 DSH 是**单进程多会话**共用一份 termius-mcp，
所以身份只能由调用方显式传。

- **前缀**由进程环境自动推导，不是参数：`TERMIUS_CLIENT` 最优先，其次 `CLAUDECODE`（→ `cc`）、
  `DSH_SESSION_ID`（→ `dsh`），都没有则 `agent`。
- **tag** 取**当前工作目录的末级目录名**：在 `D:\work\myproject` 里工作就传 `myproject`。
  同一台机器上不同项目各自成 tag，tab 也各自分开。
- 完整身份是这一对。同一对的 tab 会持久复用（跨调用保持 cwd 与变量）；跨前缀或跨 tag
  完全隔离——看不见、关不掉、抢不走、不复用。
- **有没有 tmux 决定 tab 的形状。** 目标主机有 tmux 时，两个前缀进的是同一块屏：tab 叫
  `tmux`（本机）或 `tmux <地址>`（远程），`dsh-` / `cc-` 只是 tmux 里的**窗口名**；只有
  **没有** tmux 的主机才各开各的 tab，叫 `dsh-default-workspace` 与 `cc-default-workspace`。

## 派子代理：让 Claude Code 也走 Termius

把活派给 Claude Code（`claude_code` 工具）时，它**默认既不会用 Termius，也用不了**。
这是两层独立的原因，必须各自处理——只写任务书解决不了权限，只给权限解决不了习惯。

### 第一层：权限（不处理就根本调不动）

`dsh-claude-delegate` 起子进程时 `allowedTools` 默认是**空数组**，只自动补一个
`mcp__dsh__shell`。于是 Claude Code 里那 28 个 Termius 工具**装了、加载了，但一调就被拦下**：

```
Claude requested permissions to use mcp__plugin_termius-mcp_termius__run_command,
but you haven't granted it yet.
```

派活时必须显式预授权，否则任务书里写再多「走 Termius」都是空话。

### 第二层：工具名不一样

| | DSH | Claude Code |
| --- | --- | --- |
| Termius 工具 | `mcp__termius__run_command` | `mcp__plugin_termius-mcp_termius__run_command` |

Claude Code 装的是它自己插件市场里的 termius-mcp，server 名带 `plugin-<包名>_<server>` 前缀。
**任务书里的工具名要按接收方写**——给 CC 的任务书写 `mcp__termius__*`，它找不到。

### 派活的准确写法

```js
claude_code({
  task: "……（含下面那段硬约束）",
  cwd: "/home/wuzm/git/tmux-mcp",
  allowedTools: [
    "Read", "Write", "Edit", "Glob", "Grep", "Bash",
    "mcp__plugin_termius-mcp_termius__open_local_tab",
    "mcp__plugin_termius-mcp_termius__run_command",
    "mcp__plugin_termius-mcp_termius__run_script",
    "mcp__plugin_termius-mcp_termius__job_output",
    "mcp__plugin_termius-mcp_termius__close_extra_tabs",
  ],
  maxTurns: 300,
  run_in_background: true,
})
```

内置工具按需给；Termius 侧至少要 `open_local_tab`（本机）或
`connect_host` / `run_on_host`（远程），加上它实际要用的执行工具与 `close_extra_tabs`；
跑长任务还要 `job_output`。远程主机还要按需加 `put_file` / `get_file` / `list_hosts`。

### 第三层：告诉它 tab 已经在哪

权限和工具名解决的是「能不能用」，还差一件「该进哪个」。主 agent 通常早就连过那台机器，
共享 tab 已经在跑，而 Claude Code **完全不知道**：它要么把「加入」说成「新开」，要么在
没有共享 tab 的主机上误以为漏了什么、跑去装 tmux。

所以任务书里要把**已知现状**点名写进去，有 tmux 的报出标题，没 tmux 的也要明说：

````markdown
## 环境提示（已探测过，不要重复探测）
- 本机有 tmux，Termius 里那个 tab 的标题是 `tmux`；直接用 `run_command`，会落进去，不要新开。
- 10.168.4.160 有 tmux，tab 标题是 `tmux 10.168.4.160`；用 `run_on_host` 直接进。
- 172.22.160.103 上没有 tmux，会看到 `cc-<session_tag>` 这样的 tab，正常用，不要装 tmux。
- 上面没点到的机器，你连上去时工具会自动探测：有 tmux 就复用 `tmux <地址>` 那个 tab，
  没有 tmux 才会出现 `cc-<session_tag>`。
````

三条要点：

- **有 tmux 就报出标题**（`tmux` / `tmux <地址>`），它一眼就能认出该进哪个，不必再猜。
- **没有 tmux 也要明说**，并且写清「不要装 tmux」——否则它会把这当成环境缺陷去补。
- **没点到的机器明确写「自行检测」**，并告诉它检测结果长什么样（有 tmux → `tmux <地址>`，
  没有 → `cc-<tag>`），这样它看返回值里的 tmux 汇报就知道自己落在哪一种。

### 任务书里要抄的硬约束

````markdown
## 命令执行（硬约束）
- 本机与远程的所有命令一律走 Termius MCP，工具名前缀是
  `mcp__plugin_termius-mcp_termius__`（不是 `mcp__termius__`）。
- 每次调用都传 `session_tag="<当前工作目录名>"`。不传会跑进看不见的一次性临时 tab，跑完即关。
- 本机用 `open_local_tab(session_tag=...)` 拿 tab，再 `run_command` / `run_script`；
  远程用 `connect_host` / `run_on_host`（同样带 `session_tag`）。
- 目标主机有没有 tmux、tab 叫什么，见任务书开头的「环境提示」。没点到的自己看工具
  返回值里的 tmux 汇报；无论哪种情况都不要另开 tab、不要装 tmux。
- 不要用内置 `Bash` 跑命令。只有 Termius 本身不可用（CDP 连不上）才退回，
  并在报告里写明退回原因。
- 命令可能超过阈值（构建、测试、装包）也不用硬等：调用默认在前台等 45 秒，未结束就
  返回 `status=running job=<id>`；用 `job_output(job=<id>)` 轮询新增输出和退出码。
  `timeout` 只约束作业自己能跑多久（`run_command` / `run_on_host` 默认 30 秒，
  `run_script` 默认 120 秒），不会让一次调用被 MCP 客户端截断。
- 文件读写与检索仍用 `Read` / `Write` / `Edit` / `Grep` / `Glob`，不要用 `cat` / `sed` /
  `grep` / `find` 代劳。
- 收尾调 `close_extra_tabs(session_tag=...)`，只保留主 tab。
````

### 它会落在哪个 window

CC 的身份前缀是 `cc`（`CLAUDECODE`），所以它进共享 tmux 会话 `agent` 后拿到自己的
`cc-<tag>` window，`@agent_owner=cc/<tag>`。**同一个主机、同一个 Termius tab**，与 DSH 的
`dsh-<tag>` 窗口并列——多派几个 CC 也不会多开 tab，这正是「一主机一 tab、任务在 pane 里并行」。

反过来也成立：CC 看不见、也关不掉 `dsh-` 的窗口，DSH 也看不见它的。这是设计，不是缺陷。

### 怎么确认它真的走了 Termius

`tmux_status` 只列**本客户端自己的**窗口，看不到 CC 的。要核对就跑一条原生 tmux 命令：

```
tmux list-windows -a -F '#{session_name}:#{window_index} #{window_name} #{@agent_owner}'
```

出现 `cc-<tag>` 那一行，说明它确实接进来了。

更直接的证据是让它自己报告：任务书里要求把 `TMUX=` 与 `TMUX_PANE=` 的实测值写进回复。
非空且 `TMUX_PANE` 形如 `%N`，就证明命令落在 tmux pane 里，而不是它自己的进程树。

派完没看到 `cc-<tag>` 窗口，通常只有两种原因：忘了传 `allowedTools`（权限拦截），
或它偷懒用了内置 `Bash`（任务书约束没写到位）。

## 典型工作流

**查日志**

```
run_on_host(hosts="192.0.2.10", command="tail -100 /var/log/xxx/app.log")
```

在远端就把量降下来：`grep`、`awk`、`tail`、`sort | uniq -c`。工具的输出有上限，
一次拉回几百 MB 日志既慢又没用。

**部署**

1. `put_file` 传包（本地路径用 `local_path`，几 MB 的包直接传，没有 256KB 上限）
2. `run_on_host` 跑部署命令
3. `run_on_host` 验证：端口在听、进程在、健康检查 200

## 传文件

`put_file`（写入远端）和 `get_file`（取回本机）走 **Termius 自己的 SFTP 通道**：在 tab 已经建立的 SSH 连接上
开一个独立的 SFTP channel，**终端没有任何输出**——传 70MB 和传 7 字节一样安静。

这也是它比本机 `scp` 强的地方：这批主机里多数密钥没配好，本机 `scp` 直连不通，
而密码保存的主机照样能 `put_file`，因为连接在 Termius 里已经认证过了，SFTP 只是继承它。
**不要为了"保险"退回 `scp`。**

### put_file：没有大小上限

旧的 256KB 限制只作用于 `run_script`，`put_file` 不经过那条路径。实测 70MB 一次传完，md5 一致。

| 传什么 | 怎么传 |
| --- | --- |
| 文本、配置、几 KB 的脚本 | `content="..."` 直接给内容 |
| 二进制、安装包、任意大小的文件 | `local_path="D:\\path\\to\\file"`，**几百 KB 以上一律用这个** |

- `content=` 会把内容整个塞进 MCP 的 JSON 消息里驻留内存，大文件用它又慢又占内存
- `mode="755"` 上传后 chmod，给可执行脚本用
- `timeout` 默认 60 秒。几十 MB 的包要放大——实测 70MB 用了 `timeout=300`
- **超过 64MB 时远端 md5 回读会跳过**，只校验精确字节数，返回里写 `md5 read-back skipped`。
  数据本身没错，但工具不再替你核对 md5；要确认就自己 `run_on_host` 跑一次 `md5sum`

### get_file：默认放行 256MB

默认 `max_bytes` 是 **256MB**。这是一道防止误拉超大文件的护栏，**不是传输能力上限**——超过就在
**下载前**拒绝，不会白传一遍。要更大的文件就显式传更大的 `max_bytes`。

- `inline=true` 时 4KB 以内的文本直接把正文带回来，省一次读本地文件
- 落到 `TERMIUS_FILE_DIR`（默认 `%LOCALAPPDATA%\termius-mcp\files`），权限 0600
- 大文件同样要放大 `timeout`

### 传整个目录

`put_file` 只传单个文件。传目录就打包成单文件，不要因此在本地开 `scp`：

```
run_on_host:  tar czf /tmp/pkg.tgz -C /path/to/dir .
put_file:     传 /tmp/pkg.tgz
run_on_host:  tar xzf /tmp/pkg.tgz -C /目标目录
```

### 失败时的行为

上传是**直接写目标路径**，没有先写临时文件再 rename。中途失败会在远端留下**部分文件**。
所以传完要看返回值里是不是 `verified on both sides`，拿不准就自己 `wc -c` / `md5sum` 确认。
`get_file` 用的是 `.part` 临时文件，失败会清掉，不会留下半个目标文件。

### run_script：POSIX 走终端，本机 PowerShell 走本地文件

**POSIX 主机**上脚本内容是**通过终端**上传的（base64 分块打进 shell），**保留 256KB 上限**。
脚本超过这个量就先 `put_file` 落盘，再 `run_on_host` 执行。

**tmux 模式下**：脚本先上传成临时文件（SSH 走 SFTP，本机直接落盘），再在任务 pane 里执行；
多行脚本不会拼进 `send-keys` 的字符串，也没有 256KB 的键入上限。执行完删除临时文件。

**本机 PowerShell tab**（`open_local_tab()` 开的）上，`run_script` 走另一条路：脚本和参数写到
**本机**的临时目录（`%LOCALAPPDATA%\termius-mcp\files\kcscript-xxxx\`），再由一个小包装脚本执行。
脚本正文**不进终端**，也不经过 PowerShell 的解析层——内联传参会被重新加引号，失败的脚本会报
exit 0 而不是它自己的退出码（实测）。

- **必须写明解释器**：`interpreter="powershell"` / `"bash"` / `"python3"`，或脚本自带 `#!`
  行（`#!/bin/sh` 走 Git for Windows 的 bash，`#!/usr/bin/env python3` 走 PATH 里的 python3）。
  两个都不写就明确报错拒绝——不替调用方猜语言。
- `args` 按 Windows 规则切分（空白分隔、引号成组、反斜杠原样保留），逐个传给脚本。
- 解释器不存在就报错说明找过哪里，不会换一个解释器跑出别的结果。
- 目录每次调用唯一（`mkdtemp`），调用结束即删；两个 session 不会互相覆盖。

**多机批量**

```
run_on_host(hosts=["#142", "#145", "devbox"], command="uptime", repeat=3, interval=5)
```

`repeat` / `interval` 是轮流采样 N 轮，适合观察负载变化。

## 会话与被占用的 tab

`list_terminal_sessions` 的 `opened by agent` 标记说明这个 tab 是本 agent 进程开的。
**有没有这个标记不影响能不能用**——用户手动开的空闲 tab，`claim_terminal` 一样能接管。

但有两种情况会被拒绝，这是对的，不要绕过：

- tab 里正在跑前台程序（`tail -f`、`vim`、一个没跑完的安装）→ 报 `not at a shell prompt`。
  接管它意味着发 `ctrl-c` 打断用户正在看的东西，工具拒绝得正确。
- tab 已被另一个活跃会话 claim → 报已占用。

**永远不要**为了"接管"而给用户正在看的 tab 发 ctrl-c / ctrl-d。

## 一个工作 tab，不要开开关关

用户 2026-12-06 明确要求：**同一个会话尽量只用一个 agent tab**，只要它没有命令在跑，就继续
在里面执行，不要每条命令都新开/关闭。`open_local_tab()` 默认就是复用，并且有一个持久的主 tab：

- **每对 `(client, tag)` 的第一个 tab 是主 tab**，在 `.opened` 记录里标记 `primary`。
  复用顺序是：**主 tab 绝对优先**；主 tab 忙 / dirty / 被别的 live tag 占用，才考虑其它
  非主 tab；都没有才新开。主 tab 被关掉后，现存最早的那个继任。
- 如果 tab 正在跑前台程序（`Start-Sleep`、构建、`tail -f`），**不会打断**：先等最多
  `REUSED_PROMPT_WAIT`（5 秒）看它是否回到 prompt；还没回就**另开一个**新 tab，原来的
  程序继续跑。绝不发 ctrl-c。tmux 模式下不适用：控制通道始终可用，新任务直接进任务 pane。
- **tmux 模式下「tab 忙」是正常态**：tab 常驻 attach，不会回到普通提示符。不要因为 attach
  没返回、或提示符认不出来就关 tab；完成判据是结束标记。任务 pane 的并行与回收见上一节。
- **每次 open 成功后自动收敛**：本 tag 其余「已连接、光标在 prompt、非 dirty、没被别的
  live tag claim」的非主 tab 会被关闭；忙的、脏的、别人的不动。返回文案会说明用了哪个
  tab、关了哪些、哪些因为什么没关。
- `new_tab=true` 只在两种场景用：**要一个干净 shell**（复用会保留 cwd 和变量），或
  **要并行跑长任务**。开完同样回收之前的非主空闲 tab，总数不会无限增长。
- 复用会保留当前工作目录和 shell 变量：上一条命令的 `cd`/`export` 会影响下一条，
  这正是"一个连续工作 tab"的预期。
- `close_tab` / `close_extra_tabs` / `close_all` 是**收尾**用的，不是每步之间用；命令之间不要关 tab。
- 用户手开的 Local Terminal 永远不参与复用；只认 `.opened` 记录是本会话的 tab。
- 如果用户手动把 agent tab 关了，下次 `open_local_tab()` 会新开一个，不会报"复用失败"。

### 重连后的标题兜底认领

Termius 重连 / 重启会给 tab 换一个新的 id，旧 `.opened` 记录随之失效。`open_local_tab` 和
`close_extra_tabs` 会按**严格完整标题**兜底认领：

- 只认 `<客户端前缀>-<session_tag>` 或 `<客户端前缀>-<session_tag>-N`（N ≥ 2）；模糊匹配、
  前缀匹配都不算，`cc-foo-1` / `cc-foo-02` 也不认。
- 用户手开的 `Local Terminal`、别的 tag 的 tab、正被别的 live tag claim 的 tab 永不认领。
- 认领会把 tab 写回本 tag 的归属记录，并继承同标题旧记录的创建顺序和主 tab 标记；
  认领后等同本 tag 自己开的，可正常复用和回收。
- 因此**不要手动把 agent tab 改成别的名字**，否则重连后认领不到，插件会另开一个。

### 自动命名与 rename

新开的 tab 自动命名为 `<客户端前缀>-<session_tag>`：

| 客户端 | 前缀 |
| --- | --- |
| 显式声明（`TERMIUS_CLIENT`） | `<TERMIUS_CLIENT>`，值会被清理成 `[A-Za-z0-9._-]` |
| Claude Code（`CLAUDECODE`） | `cc` |
| DSH（`DSH_SESSION_ID`） | `dsh` |
| 识别不出 | `agent` |

标题里的 tag 是**调用方传的 session_tag**，不是进程 id。同一目录下两种 agent 的写法并列：

- DSH：`dsh-default-workspace`、第二个 `dsh-default-workspace-2`、远程 tab
  `dsh-default-workspace-192.0.2.10`
- Claude Code：`cc-default-workspace`、`cc-default-workspace-2`、远程 tab
  `cc-default-workspace-192.0.2.10`

**不传 tag 的旧调用方**才退回 `<前缀>-<短 id>`（客户端会话 id 去掉 `session-` 后的前 8 位，
没有会话 id 时用进程 token 的前 8 位）。

- **`TERMIUS_CLIENT` 最优先**：宿主愿意设置它时以它为准。
  在 DSH 下它是**唯一可靠信号**——DSH 会把 MCP 子进程里所有 `DSH_` 开头的变量清掉
  （`dsh-subprocess` 的 `scrubbedParentEnv`），`DSH_SESSION_ID` 永远到不了 server，
  所以要靠插件侧在 `cordis.patch.yml` 里设 `env: {TERMIUS_CLIENT: dsh}`。
  Claude Code 自带 `CLAUDECODE`，不需要额外声明。
- **判定顺序 `CLAUDECODE` 优先于 `DSH_`**：DSH 委托出去的 Claude Code 同时带两组变量，
  反了会把 CC 错标成 `dsh-`。
- 复用已有 tab **不会**重写标题；只有新 tab 或标题为空/仍是 `Local Terminal` 时才命名。
- `rename_tab(session, name)` 显式改名；只能改本会话自己的 tab，用户 tab/别人的 tab 会拒绝。
- 实现上标题走 Termius 的 `UPDATE_TAB_TITLE` action，`payload.tabId` 必须是
  `state.terminal.tabs[].id`（`/tabs/terminals/<uuid>`），不是 session uuid。不要用
  `PATCH_TERMINAL_TAB` 或 `UPDATE_TERMINAL_TITLE`——它们看起来成功但 tab 栏不变。

`open_local_tab()` 的底层 action 仍是 `OPEN_LOCAL_TERMINAL`（`payload.windowId`），
不是点 `+`（这个 build 的 `+` 会开占位 New Tab）。

## 关闭 tab

- `close_tab(session)`：只允许关**本 `(client, tag)` 打开过的** tab（判断依据是 `.opened`
  记录）。用户手开的 `Local Terminal`、别的 session_tag 开的 tab，都会明确拒绝；已被别的
  活跃 session claim 的本会话 tab 也拒绝，避免把别人正在用的 tab 拉走。
- `close_extra_tabs()`：**任务收尾首选**。关闭本 tag 的全部非主 tab，保留主 tab；只关
  「光标在 prompt 且非 dirty」的，忙的 / 脏的 / 被别的 live tag claim 的逐个报告原因。
  用户 tab 和别的 tag 的 tab 永不触碰。返回 `closed N extra tab(s)` 加未关闭清单。
- `close_all()`：一次关闭本 tag 打开的全部 tab（**包括主 tab**），返回 `closed N tab(s)`。
  没有就返回 `closed 0 tab(s)`，不会误伤用户 tab。只在确实要全部结束时用。
- `run_on_host(..., close_after=true)`：跑完把这次调用**新开**的 tab 关掉；复用已有 tab
  时不会关。连不上的 tab 会留着看诊断信息，`close_after` 也不把它偷偷关掉。
- `session` 参数可用 tab id 前缀、host name/label、address，也可用 `#<local_id>`；同一主机
  有多个 tab 时 `#<local_id>` 会提示歧义，选具体 id。
- 关闭动作走 Termius tab-bar 的 React `onCloseTab(tabPath)`。注意 `tabPath` 是
  `state.terminal.tabs[].id`（形如 `/tabs/terminals/<uuid>`），不是 tab/session uuid；
  传错 uuid 会静默无效。当前实现会先按 `terminalId` 找到 path，关闭后校验
  `state.terminal.all` 和 `state.terminal.tabs` 都已移除，否则报错而不是假装成功。
- 关闭成功后会清理该 tab 的 `.opened` / `.claim` / `.dirty` / `.shell` / `.lock` 状态文件，
  之后 `connect_host` 同一主机会开一个干净的新 tab。

## Local Terminal 也能用 `run_command`

Termius 的 Local Terminal 是 **PowerShell 5.1**。`run_command` 原本只按 POSIX 的 `$?` 取退出码，
在 PowerShell 里取不到，于是超时并把 tab 标成 blocked。**这个限制已经修掉。**

server.py 会在第一次用到某个 tab 时探测它的**真实 shell**，之后按该 shell 自己的方式取退出码：

| shell | 退出码怎么取 |
| --- | --- |
| POSIX（bash / zsh / sh） | `$?` |
| PowerShell | `$LASTEXITCODE`，未设置时回落 `$?` |
| cmd | `ERRORLEVEL` |
| fish | `$status` |

探测命令写成了三种 shell 各自解释出不同结果的形式（`${VAR:-default}` 是 POSIX 展开，
PowerShell 当整体变量名、cmd 原样不展开），再把探测痕迹从屏幕和 scrollback 里清掉，用户看不见。

识别结果缓存在 `LOCK_DIR/<tab>.shell`：

- `shell_info` 看当前这个 tab 被判成了什么、依据是哪一行
- `reset_shell` 忘掉结论并重新探测 —— 在 tab 里手打了 `bash`、`wsl`、`cmd` 之后必须重探

所以本机 PowerShell tab 现在可以直接 `run_command`。要隔离用户的 tab，就先 `open_local_tab()`，
拿到它返回的 session id 再 `run_command`，收尾时 `close_tab`。

**需要 `&&`、管道或 `$()` 时用 `run_bash`，不要用 `run_command`。** PowerShell 5.1 不认 `&&`。
`run_bash` 把整条命令写进本机临时文件交给 Git Bash，标签自己的 shell 从不解析命令正文——引号、
`$VAR`、反斜杠、`!`、中文都原样到达 bash。非 POSIX 标签经 Git Bash 执行后，标签的当前目录会同步到
bash 结束处（下一条 `run_bash` / `run_command` 从这里开始）；`sudo=true` 仅限 POSIX；远程非 POSIX
标签会被拒绝，而不是在本机错跑。多行脚本仍用 `run_script(interpreter="bash")`。

**本机命令走哪边的取舍**（用户 2026-12-06 明确要求「local 也能走 Termius，让我可以看到 agent 的行为」）：

- **文件读写**走各自环境的文件工具（见开头表格），不必刷到终端。
- **其余本机命令一律走 `open_local_tab()`**，包括只看不改的 `ls`、`git status`——没有
  「太琐碎不值得开个终端」这个台阶。构建、跑脚本、git 提交/推送、启停进程尤其如此。
- `open_local_tab()` 新开 tab 时会把新 tab 置为前台；复用已有 tab 时不会强行切焦点。
  在用户正打字时开新 tab 前先说一声。

### 什么时候值得借 Local Terminal

用户想**看见** agent 在本机做什么时。shell 工具的输出只在对话里，用户看不到执行过程；
走 Local Terminal 的每条命令都落在他眼前的真实终端里，他能看见、能接管、能叫停。

实测可用的能力（2026-12-06 验证）：

| 项 | 结果 |
| --- | --- |
| PowerShell 命令 | ✅ 退出码正确 |
| 中文 / 特殊符号（`✓ ★ →`） | ✅ |
| 管道、`Format-Table`、`Out-String` | ✅ |
| 120 行长输出 | ✅ 一行不丢 |
| 跨命令保持工作目录 | ✅ `Set-Location` 之后的下一条仍在 |
| `run_script` 多行脚本 | ✅ 写明解释器（`interpreter="powershell"`）或脚本自带 `#!` 行 |

**三个必须知道的限制：**

1. **优先 `open_local_tab()` 自开一个**，别去抢用户正在用的那个 tab；只有用户明确说
   「用我现在这个」时才 `claim_terminal` 接管他的 tab。
2. **借用用户 tab 会占用他的窗口、污染他的命令历史和工作目录。** 用完必须 `Set-Location` 还原。
3. **多行脚本**用 `run_script` 并写明解释器（见上一节）。

因此：**本机除文件读写外，一律走 Local Terminal。** 用完的 tab 不必每条命令都关，
收尾时 `close_tab`（自开的）或 `release_terminal`（借用的）。

## 权限与安全

- `sudo=true` 时 Termius 会用它自己保存的密码，密码不经过我、也不回传。密码被拒不会重试
  （三次会锁账号）。
- **会改变远程状态的操作先问用户**：重启服务、删文件、改配置、`kill` 进程、跑安装。
  工具能跑通不代表该跑。
- 只读诊断（`df`、`free`、`ps`、`uptime`、`tail`、`grep`）可以直接做。

## 与 shell 工具的分工

**判断规则：按命令名，不按动作。** 同样一件事「搜索文件内容」，shell 里叫 `grep`（禁止），宿主工具里叫 `ops_grep` / `Grep`（应当用）。看到 `grep` 字样不等于该用 shell。

| 要做的事 | 用什么 | 不许用什么 |
| --- | --- | --- |
| 读本机文件 | `ops_inspect_local_file` / `Read` | `cat`、`sed`、`head`、`tail`、`awk` |
| 按内容搜索 | `ops_grep` / `Grep` | `grep`、`rg` |
| 按路径找文件 | `ops_glob` / `Glob` | `find`、`ls` |
| 写文件、改文件 | `write` / `edit` | 任何 shell 重定向 |
| 本机其余命令（git、构建、测试、装包、查进程与端口、调 CLI） | `open_local_tab()` 后 `run_command` / `run_script` | 宿主的 `bash` / `pwsh` 工具 |
| 一切远程操作、传文件 | `mcp__termius__*` | `ssh`、`scp`、`rsync` |

### 为什么 `ops_grep` / `Grep` 不是「被禁的 grep」

它们是检索**工具**，返回结构化结果并带上扫描完整性信息，能力上有 shell `grep` 拿不到的东西：

- `scanComplete` / `pageComplete` / `skipReasons`：明确告诉你这次扫描是否完整、跳过了多少文件、为什么跳过。实测在一个含 107 个文件的目录里报告 `scanComplete=false`、`skippedFiles=39`（其中 37 个编码不合法）、`matchedObserved=0` 并注明这是下界——shell 的 `grep` 会静默跳过那 37 个文件，然后斩钉截铁地告诉你没找到。
- `matchedTotal`（完整扫描后的精确总数）对 `matchedObserved`（下界），shell 的 `grep -c` 只给单文件、`-r | wc -l` 在二进制与编码错文件上不可靠。
- `definitions` 输出模式：只返回函数 / 方法 / 类型 / 变量的声明行，跳过注释与字符串体，shell `grep` 只能靠编正则猜。
- `continuation` cursor 稳定分页，`head` 一截断就漏且接不上。
- 失败时返回 `{status:error, code}`，不像 `grep` 那样 exit 1 分不清「没命中」还是「出错」。

结论：**搜内容一律用 `ops_grep`，找路径一律用 `ops_glob`**，不要因为名字里有 grep 就回避。

例外只有两种，且要在回答里点明：宿主文件工具读不了的临时探查；Termius 本身不可用（CDP 断了）时的应急。