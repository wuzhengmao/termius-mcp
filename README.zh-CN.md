# termius-mcp

**English: [README.md](README.md) · 中文安装说明：[docs/INSTALL.zh-CN.md](docs/INSTALL.zh-CN.md)**

一个 MCP 服务器，让 AI agent 在你**已经打开**的 [Termius](https://termius.com) 终端标签里干活，
并且为「多个 agent 共用一个 Termius」准备了护栏。

- agent 永远看不到密码和私钥：你照常用 Termius 登录，agent 只往标签里打字。`sudo=true` 时由
  Termius 在自己的渲染进程里输入它保存的主机密码，所以即便如此，密码也不会到达本服务器。
- 只会连 Termius 里**已保存**的主机，绝不连 agent 自己指定的地址。
- 文本从 xterm.js 的缓冲区读取，不截图、不 OCR。
- agent 执行的每条命令，在你的终端里和 agent 对话里都看得见。

> **用之前先读 [SECURITY.md](SECURITY.md)。** 它要求 Termius 以调试端口运行，而端口开着的时候，
> 你解密后的密码库对本机所有进程都是可见的。

在 macOS 的 Termius 10.1.3（Electron 43.5.1）与 Windows 11 的 Termius **10.4.1**
（Electron 43.8.1 / Chrome 150.0.7871.250）上验证通过。它依赖 Termius 的内部实现，而那些不是
公开 API，所以 Termius 一次升级就可能把它弄坏。

> 安装步骤见 [docs/INSTALL.zh-CN.md](docs/INSTALL.zh-CN.md)：覆盖 DSH 插件包与 Claude Code
> 两处接线、验证清单、升级与排障。
>
> **Claude Code 用户可直接装插件**：[plugins/claude-code/README.md](plugins/claude-code/README.md)。
> 插件发布为 npm 包 `cc-termius-mcp`，装一次同时注册 `termius` MCP 服务器与
> `termius-remote-ops` skill，首次启动自动建 venv、装依赖。

## 这是个什么样的 MCP

它是一个**基于 Chrome DevTools 协议（CDP）的应用内实现型 MCP**：像浏览器自动化 MCP 驱动网页
那样驱动一个 Electron 桌面应用，但比 DOM 还低一层。

| | 浏览器 / DOM 型 MCP（Playwright、Puppeteer） | GUI / computer-use 型 MCP | termius-mcp |
|---|---|---|---|
| 通道 | CDP 或 WebDriver | 截图、鼠标与键盘事件 | CDP（对 Termius 渲染进程执行 `Runtime.evaluate`） |
| 读取 | DOM 节点、无障碍树 | 像素（OCR / 视觉） | Termius 的 React/Redux 状态与 xterm.js 文本缓冲 |
| 动作 | 点击 DOM 节点、往节点里打字 | 移动鼠标、在屏幕上按键 | 调用终端对象的 `terminal.input()` |
| 标签必须在前台 | 是 | 是 | 否 |
| 输出 | 页面文本与元素引用 | 一张需要解读的图 | 精确文本，没有 OCR 误差 |

为什么不用 DOM：Termius 把终端画在 xterm.js 的 canvas 上，文本压根不在 DOM 里；而截图得靠 OCR
读回来，路径或 IP 里错一个字符意思就变了。所以本服务器往渲染进程注入一个小脚本
（`bridge.js`），顺着 React 内部结构找到活着的对象，直接读写它们。

实践中的含义：

- **需要一个调试端口。** Termius 必须带 `--remote-debugging-port` 启动，见 [SECURITY.md](SECURITY.md)。
- **绑定 Termius 内部实现。** 没有用到任何公开 API，所以应用一升级就可能失效。
- **不是通用浏览器工具。** 凡不是 Termius 主窗口的页面一律拒绝。
- **不是远程 shell 工具。** 它没法自己拨号：它用的是你已经登录的标签，而 `connect_host` 只能打开
  Termius 里已保存的主机、用 Termius 自己的凭据。

## 功能

| 方面 | 提供什么 |
|---|---|
| 读取 | `list_hosts`、`list_keychain`（只有名字，字段白名单）、`list_terminal_sessions`、`read_terminal`（当前屏幕、完整回滚，或只取上次读取之后新增的部分） |
| 执行 | `run_command` 输入一条命令、等提示符回来，返回这条命令的输出与退出码（回显、提示符、命令文本都已剥离）。`run_bash` 用 **bash 语义**执行一条命令：在 Windows 的 PowerShell/cmd/fish 标签上，命令经文件交给 Git Bash，所以 `&&`、`||`、管道、`$(...)`、重定向都按 bash 的含义执行；在 POSIX 标签上与 `run_command` 完全一致 |
| Shell | 交互式 shell 按标签在运行时识别——POSIX（bash/zsh/sh）、PowerShell、cmd 或 fish——绝不按连接协议猜，结果会缓存。退出码按该 shell 自己的方式取：POSIX 用 `$?`，PowerShell 用 `$LASTEXITCODE`/`$?`，cmd 用 `ERRORLEVEL`，fish 用 `$status`。`shell_info` 显示识别结果，`reset_shell` 忘掉它并重新探测 |
| 一次多台主机 | `run_on_host` 自己完成连接、claim、执行、释放，支持单台或一组主机，逐主机返回输出与退出码，可选定间隔重复采样 |
| tmux 承载 | shell 就绪后探测 tmux（Windows 探 WSL 里的，不探原生）。有 tmux 时，tab 常驻 attach 到该主机唯一、且始终叫 `agent` 的共享会话——所有客户端、所有 `session_tag` 都用它。工作窗按 `<客户端前缀>-<session_tag>` 命名（`dsh-tmux-mcp`、`cc-mti-platform`……；更多窗口加 `-2`/`-3`，无 tag 的临时标签用 `<prefix>-tmp-<token>`，旧版遗留的 `work` 窗会自动改名成新格式），每窗第 1 格固定是 dashboard、后面最多 3 个任务 pane。窗口和 pane 都带 `@agent_owner`：一个客户端绝不复用、改写或回收另一个客户端的窗口/pane。控制 pane 只在带外通道不可用时存在：优先借用本客户端主工作窗的 dashboard（先用心跳证明渲染循环是自己的），借不到或状态可疑才临时建立独立控制窗；agent 的键入只在验证切回控制 pane 之后才发出，所以人停在任意任务窗都不会被误投。完成判据只认结束标记，不认提示符。超时任务保留 pane；`tmux_status` 看池，`tmux_reclaim` 清空闲 pane。没有 tmux 就照常 plain 模式；`install_tmux` 只在用户同意后安装。`TERMIUS_TMUX=off` 关闭自动探测与承载 |
| root | `run_command`、`run_on_host`、`run_script` 支持 `sudo=true`：由 Termius 输入它保存的主机密码，本服务器既不读也不返回 |
| 文件 | `put_file` 与 `get_file` 走 Termius 自己的 SFTP 通道：终端零输出、没有 256KB 键盘上限、只有密码的主机也能用（复用 Termius 已持有的 SSH 连接）。`run_script` 在 POSIX 主机上仍通过终端上传脚本；在本地 PowerShell 标签上则把脚本写到本机文件再执行 |
| session_tag | 所有标签类工具都接受可选的 `session_tag`。完整身份是 `(客户端前缀, session_tag)`：前缀取自进程（`TERMIUS_CLIENT` / `CLAUDECODE` / `DSH_SESSION_ID`，都没有时是 `agent`），tag 取自调用。标签只在完全相同的这一对之内复用与隔离，所以 dsh 调用方和 cc 调用方即便传同一个 tag，也永远看不见、claim 不了、复用不了、关不掉对方的标签。不传 tag 时只能做一次性工作：`run_command` / `run_script`（以及带 `host=` 的 `run_on_host` / `put_file` / `get_file`）开一个临时标签或连接，跑完无论成功失败超时都关掉；`open_local_tab`、claim、读取、发送、`rename_tab` 和 `close_*` 会直接报错并点名 `session_tag` |
| 底层输入 | `send_text`（不带回车）、`send_key`（enter、ctrl-c、ctrl-u、方向键……） |
| 连接 | `connect_host` 给调用身份一个**已保存**主机的标签：它会复用**本身份**此前 `connect_host` 打开、且没被别的身份 claim 的同主机标签，否则在当前窗口开一个新标签。人或其他身份打开的标签永远不会被隐式复用。标签归该身份 claim，新标签还会探测其 OS、内核、架构、shell 与 iproute2 版本。不传 tag 时只允许 `dry_run=true`；`run_on_host` 是不传 tag 时的自关闭路径 |
| 本地终端 | `open_local_tab` 在**本身份空闲的本地终端标签**处于提示符时直接复用；若该标签正忙或是脏的，会短暂有限地等待，然后另开一个，绝不打断正在跑的程序。`new_tab=true` 强制另开。**用户自己的**本地终端永不被复用、claim 或触碰。新标签自动命名为 `<客户端前缀>-<session_tag>`（Claude Code 是 `cc-`，DSH 是 `dsh-`，其余是 `agent-`），更多标签加 `-2`/`-3`；`rename_tab` 才显式改标题。复用保留该标签的工作目录与 shell 变量（一个连续的工作标签），想要干净 shell 就传 `new_tab=true`。开新标签会把 Termius 窗口带到前台——这正是设计意图，你得看得见 agent 在干什么。必须传 tag |
| 连接失败诊断 | 会按标签自身的文字分类：无任何回应、端口被拒、凭据被拒、卡在 host-key 提示、域名解析不了。什么都没打印的标签会被判为「报文在出网路上被丢弃」 |
| 多 agent 安全 | `claim_terminal` / `release_terminal` 按 `(客户端前缀, session_tag)` 身份占用；每个标签同一时刻只允许一个输入调用；同身份的调用由一把身份锁串行化；标签列表不完整（多窗口）时拒绝输入 |
| 标签清理 | `close_tab` 关一个，`close_all` 关本身份开过的全部，`run_on_host(close_after=true)` 只关这次调用自己新开的那些。用户的标签、别的身份的标签一律拒绝 |
| 输出过滤 | 剥掉 ANSI、去掉行尾空白、合并连续空行；超过 200 行保留头尾并给出省略行标记 |
| 宽字符 | 软换行的多行会重新拼成逻辑行，中日韩字符与 emoji 都处理了（用跨多行的 130 个宽字符验证过） |
| 后台标签 | 标签是通过 Termius 的终端池定位的，所以不在屏幕上的标签也能读、能打字（经模拟验证，见 SECURITY.md） |
| 工具注解 | 读取类工具标为只读，`run_command` 标为破坏性，客户端因此可以只自动放行安全的那几个 |

不包含：开新窗口、连非已保存地址、改变窗口大小。

## 工具

每个工具都还接受一个可选的 `session_tag`（见 **Claim 与 session_tag**）。完整身份是
`(客户端前缀, session_tag)`；前缀由进程推导，永远不是工具参数。下表的签名为了可读性省略了
`session_tag`，必需的地方在描述里写明。

| 工具 | 类别 | 说明 |
|---|---|---|
| `list_hosts(query?)` | 读取 | 已保存主机：名称、`user@address:port`、分组、认证方式（`key`/`password`/`none`）、跳板层数，以及 Termius 记录过的系统。`query` 按名称、地址或分组过滤。第一行是 `[server <版本>]`，用于确认本进程加载的是哪份 server.py |
| `list_keychain()` | 读取 | 身份（只说明有没有存密码）、SSH 密钥名、硬件密钥名、known-host 的密钥类型 |
| `list_terminal_sessions(session_tag?)` | 读取 | 该身份可见的标签：id 前缀、名称、协议、地址、连接状态、`active`、`background`、claim 持有者。带 tag 时：同一 `(客户端前缀, session_tag)` 的标签加上用户标签（标 `user tab`）；其他前缀/其他 tag、临时标签、旧版记录完全隐藏。不带 tag 时：只列用户标签，并说明 agent 标签无法识别。第一行是 `[server <版本>]`，用于确认本进程加载的是哪份 server.py |
| `read_terminal(session?, lines=40, scrollback=false, new_only=false, session_tag?)` | 读取 | 屏幕最后 `lines` 行、完整历史（上限 200 行），或只取本身份上次读取之后新增的部分。必须传 tag |
| `shell_info(session?, session_tag?)` | 读取 | 该标签被识别成什么 shell（种类、家族/版本、识别时间，以及 shell 自己产出的那行证据）。从不参考连接协议。必须传 tag |
| `reset_shell(session?, detect=true, session_tag?)` | **执行** | 忘掉标签缓存的 shell 识别结果；`detect=true` 立即重新探测（标签必须由该 tag claim），`detect=false` 则留给下一条命令去探测。tmux 模式下拒绝 `detect=true`：探测可能打进用户正在看的任务 pane；attach 之前的缓存仍然有效。必须传 tag |
| `connect_host(host, dry_run=false, wait=30, new_tab=false, probe=true, session_tag?)` | **执行** | 针对名称等于 `host`（不区分大小写）的已保存主机：复用本身份此前 `connect_host` 打开、且无人 claim 或本就属于你的已连接标签，并 claim 它；否则开一个新标签，最多等 `wait` 秒（上限 120）等它连上并 claim。被别的身份持有的标签绝不接管，也不会背着它再开一个重复的（调用会失败并点出持有者）。存在多个空闲标签属于歧义，同样失败。`new_tab=true` 总是另开。`dry_run` 不开也不 claim，只报告会复用还是新开。新标签会探测 `os`、`kernel`、`arch`、`shell` 与 iproute2 版本，除非 `probe=false`；始终连不上的标签按其自身文字分类。新标签自动命名 `<前缀>-<session_tag>-<主机>`，复用的标签不改名。不带 tag 时只允许 `dry_run` |
| `open_local_tab(new_tab=false, session_tag?)` | **执行** | 拿到一个属于本身份的本地终端标签。默认在其处于提示符时**复用本身份已有的本地终端标签**；若它正在跑前台程序，会短暂有限地等待后另开一个，绝不打断。`new_tab=true` 总是另开。用户自己的本地终端永不被复用、claim 或触碰。新标签自动命名为 `<前缀>-<session_tag>`，更多标签加 `-2`/`-3`；复用不改名。**新开**标签会把 Termius 窗口带到前台，好让你看得见；复用标签绝不抢焦点；`close_all` 把焦点还回去。必须传 tag。返回的会话 id 可用于 `run_command`、`shell_info`、`rename_tab`、`close_tab`、`close_all` |
| `rename_tab(session, name, session_tag?)` | **执行** | 重命名**本身份打开的**一个标签；用户标签、别的身份的标签、本身份但被另一个活身份 claim 的标签都会被拒。新标题会被记住，供后续自动编号使用。必须传 tag |
| `claim_terminal(session, session_tag?)` | claim | 以本身份取得某标签的独占输入权。必须传 tag |
| `release_terminal(session, session_tag?)` | claim | 交还输入权（只有持有身份能交）。必须传 tag |
| `close_tab(session, session_tag?)` | **执行** | 关闭一个标签，但仅限**本身份打开的**。用户标签、别的身份的标签会得到明确的错误；被另一个活身份 claim 的标签同样如此。该标签的归属/claim/shell/脏状态一并清除，于是之后的 `connect_host` 会新开而不是复用一个已死的标签。关闭一个已经关掉的标签也是明确错误。必须传 tag |
| `close_all(session_tag?)` | **执行** | 关闭本身份打开的所有标签并返回数量。用户或别的身份开的标签永不触碰；本身份但被另一活身份 claim 的标签会报告为未关闭。必须传 tag |
| `send_text(text, session, session_tag?)` | 输入 | 输入文本但不按回车；含换行会被拒。该 tag 必须持有 claim。tmux 模式下先切回并确认控制 pane（借用的 dashboard 或兜底控制窗），再输入 |
| `send_key(key, session, pane?, session_tag?)` | 输入 | 发送一个固定清单里的控制键。该 tag 必须持有 claim。tmux 模式下先切回并确认控制 pane；ctrl-c / q / esc 投给正在跑的任务 pane（或显式 `pane='%N'`），其余键投给控制 pane。tmux tab 不会因为认不出提示符而被关闭 |
| `run_command(command, session?, timeout=30, sudo=false, session_tag?)` | **执行** | 一条命令（不含换行），`timeout` 1–600 秒。返回输出与 `exit=N`；命令文本不会回显。PowerShell、cmd、POSIX 与 fish 都可用（标签的 shell 在第一次使用时识别一次）；`sudo=true` 以 root 执行，密码由 Termius 自己输入，且仅限 POSIX shell。tmux 模式下在任务 pane 里执行，多个调用可并行；超时返回已有输出并标记 `status=running`，保留 pane。带 tag 时：复用本身份的空闲标签，或开一个带 tag 的。不带 tag 时：开一个临时本地终端，跑完总是关掉（所以 `session=` 需要 tag） |
| `run_bash(command, session?, timeout=30, sudo=false, session_tag?)` | **执行** | 用 **bash 语义**执行一条命令（不含换行），`timeout` 1–600 秒。命令里含 `&&`、`\|\|`、管道、`$(...)`、重定向或 bash 引号，而目标标签不一定是 POSIX shell 时，用它代替 `run_command`。POSIX 标签与 `run_command` 完全一致；本机 PowerShell、cmd 或 fish 标签则通过一个私有文件把命令交给 Git Bash，标签自己的 shell 从不解析命令文本（引号、`$VAR`、反斜杠、`!`、中文都原样到达 bash）。经 Git Bash 执行后，标签的当前目录会同步为 bash 结束时的目录，下一条 `run_bash` / `run_command` 从这里开始。`exit N` 返回 `exit=N`，命令不存在则返回 bash 的 127。`sudo=true` 仅支持 POSIX。标签选择与临时标签规则和 `run_command` 相同（`session=` 需要 tag）。tmux 模式下同样在任务 pane 里执行 |
| `run_on_host(hosts, command, timeout=60, sudo=false, repeat=1, interval=0, keep=false, close_after=false, goal?, stage?, session_tag?)` | **执行** | 一次调用在一台或最多 20 台主机上跑一条命令：连接（或复用）、claim、执行、释放。逐主机输出与 `exit=N`；某台失败会被报告，其余照跑。`repeat`/`interval` 采样 N 次，第 1 轮跑遍所有主机，然后等 `interval` 秒再进第 2 轮。`keep=true` 让带 tag 的标签保持 claim，需要 tag。`close_after=true` 在所有轮次结束后关掉本次调用新开的带 tag 标签；复用的标签永不关闭，始终连不上的标签保持打开以便诊断。标签处于 tmux 模式时，命令在任务 pane 里执行。不带 tag 时每台主机用一个临时连接，跑完立即关闭。`goal` / `stage`（语义同 `progress`）会在命令执行前写入**每台主机自己的** dashboard，tmux 标签没有面板时创建一个；都不传时只更新已有面板，把截断 80 字符并脱敏后的命令摘要写成最近动作，绝不新建。面板更新只走带外通道（不可用则跳过并附一行说明），绝不影响命令结果 |
| `run_script(script \| local_path, host \| session, args, interpreter, timeout=120, sudo=false, keep=false, session_tag?)` | **执行** | 运行多行脚本并返回输出与 `exit=N`。在 POSIX 主机上，脚本被上传成临时文件、就地执行、随后删除（有 `#!` 行就按它走，否则用 `sh`，或用 `interpreter` 指定）。tmux 模式下脚本先上传成临时文件（SSH 走 SFTP，本机直接落盘），再在任务 pane 里执行，多行脚本不会拼进 `send-keys` 字符串。在**本地 PowerShell 标签**上，脚本被写到本机文件再由一个小包装器执行，所以脚本文本永远不经过 PowerShell 的解析器（内联时 PowerShell 会重新加引号，脚本失败也可能报 exit 0）；用 `interpreter=`（"powershell"、"bash"、"python3"）指定解释器，或给脚本一个 `#!` 行，两者都没有就直接拒绝——不会拿一个没人指定的语言去跑。带 tag 时复用本身份的空闲标签或开一个带 tag 的；不带 tag 时用临时远程/本地标签并在脚本结束后关闭。`session=` 与 `keep=true` 需要 tag |
| `put_file(remote_path, content \| local_path, host \| session, mode?, timeout=60, keep=false, session_tag?)` | **执行** | 通过标签已有的 SSH/SFTP 连接把文件流式写入主机。终端不打任何字，也没有 256KB 键盘上限；只有密码的主机也能用，因为 Termius 已持有凭据。远端大小总会校验，64MB 以内的文件还会读回 md5 比对。`mode` 写完 chmod。不带 tag 时，`host=` 用一个传完就关的临时连接；`session=` 需要 tag |
| `get_file(remote_path, host \| session, max_bytes=256*1024*1024, timeout=60, inline=false, keep=false, session_tag?)` | **执行** | 通过 SFTP 把文件流到本机（`TERMIUS_FILE_DIR`，0600），返回路径、大小与 md5；`inline=true` 时小文本也会一并返回。下载前先拿远端大小和 `max_bytes` 比；256MB 的默认值是防误下载的护栏，不是 SFTP 上限，真要拿大文件可以调高。不带 tag 时，`host=` 用一个读完就关的临时连接；`session=` 需要 tag |
| `tmux_status(session?, session_tag?)` | 读取 | 当前标签的 tmux 状态：会话、`control-mode`（`borrowed-dashboard` / `independent-window` / `none`）、活动窗口，以及每个 pane 的 control/dashboard/idle/busy、前台命令、copy-mode、空闲时长与任务 id。用于确认超时任务是否还在跑、pane 池是否收敛。plain 标签会明确报告没有 tmux 状态 |
| `progress(title, steps?, note?, session?, session_tag?, focus=true)` | 面板 | 更新本客户端工作窗口第 1 格的 dashboard：一句话标题、`steps=[{text, status: done\|doing\|todo, note}]`、以及一条可选的最近信息。服务端渲染步骤序号 + ✅/▶/⬜ + 备注 + 更新时间，按中文显示宽度换行，并原子写入状态文件；**不往任何 pane 里键入**，跑着的任务不受影响。更新后可能把 client 焦点切到 dashboard，但仅当每个 attached client 都停在带 `@agent_owner` 的 pane 上、且最近约 3 秒内没有键盘输入；否则只刷新文件、不动焦点。`session_tag` 必传。plain 模式 / `TERMIUS_TMUX=off` 返回 no-op。不传 `session=` 时**不跟随 active tab**：只用本 tag 唯一的 tab，或多个 tab 里唯一一个记录了 dashboard 的；其余情况会按「名称 (id 前 8 位)：有无 dashboard」列出候选并要求传 `session=`。用户自己开的 tab 永远不是目标 |
| `stop_dashboards(session_tag?)` | **执行** | 一次停掉该身份所有主机上的 dashboard 刷新循环，并把每个 dashboard pane 交还给 shell。运行中的循环通过状态文件里的 `@@STOP@@` 标记停止：打印最后一帧"已停止"面板、写入 `@agent_dash_paused=1` 后退出；状态文件写不了（带外通道不可用）时改用定向 C-c。前台跑着用户程序的 pane 绝不被中断。每台主机各占一行结果（已停止 / 本来已停 / 无需停止 / plain 模式 / 标签已关 / 失败），单台失败不影响其余。普通 `progress` 永远不会顺手停止任何东西；停止后下一次 `progress` 会重新接管。`session_tag` 必传 |
| `tmux_reclaim(session?, close_session=false, session_tag?)` | **执行** | 立即销毁空闲任务 pane（busy、copy-mode、dashboard、用户手开的 pane 一律不碰）。`close_session=true` 时，若没有任务在跑且没有外来 pane，连会话一起关 |
| `install_tmux(host? \| session? \| session_tag?, package_path?, package_url?, timeout=300)` | **执行** | **先征得用户同意**再安装 tmux。默认是分层安装器（以 root 运行）：先用发行版包管理器；装不到 tmux >= 3.0 就从源码编译 tmux 3.8a，发行版没有对应开发头文件时连 libevent 2.1.13-stable 和 ncurses 6.5 一起编。每层之后都重新探测 `tmux -V`，只有探测到 `>= 3.0` 才算成功——安装器退出码为 0 但版本仍是 2.9 的，会作为失败报出「卡在哪一层」和下一步。依赖库会同时检查系统与安装前缀并比较版本：libevent 低于 2.1.13-stable、ncurses 低于 6.5 时重编并在安装后复验，不再只看头文件是否存在。下载会显示已下载字节/总量、百分比与速度，换镜像与重试都有明确提示；configure/make 期间显示编译单元摘要，并且最多约 10 秒必有一行心跳；每个阶段结束报告耗时（`KC_TMUX_VERBOSE=1` 输出全量原始日志）。源码包先在**本机**下载并缓存（位置可见：Windows `%LOCALAPPDATA%\termius-mcp\tmux-src`、macOS `~/Library/Caches/termius-mcp/tmux-src`、Linux `~/.cache/termius-mcp/tmux-src`；删掉目录或用 `KC_TMUX_CACHE_DIR` 重定向即可清理/搬迁），再经 Termius 的 SFTP 通道投递，所以目标机完全没有外网也能装；只有本机也下载不到时才让目标机自行下载。版本、URL 与 SHA256 可用 `KC_TMUX_SRC_VERSION`、`KC_TMUX_LIBEVENT_VERSION`、`KC_TMUX_NCURSES_VERSION` 及对应的 `_URL` / `_SHA256` 覆盖，读取的是本机环境并原样传给安装器。有保存的 Termius 密码就由它输入，失败会说明原因而不是假装成功。离线可传 `package_path`（本机 .deb/.rpm/.tar.gz）或 `package_url`（在主机上下载），此时跳过分层安装器，装完同样按 `>= 3.0` 验收。Windows 只装进 WSL，不装原生。装完重新探测并直接进入 tmux 模式，不需要重连 |

`session` 接受 id 前缀、标签名（主机名；本地标签则是 `Local Terminal`）、地址，或 `list_hosts`
里的 `#<local_id>`，都不区分大小写。命中多个会连候选一起拒绝。恰好只有一个打开标签时可以省略；
有多个时，读取类工具会退回活动标签，但**输入类工具与 claim 永远要求显式指定**。

`session` 只在调用身份可见的集合内解析：即同一 `(客户端前缀, session_tag)` 的标签加上用户打开的
标签。属于其他前缀或 tag 的标签会被报成 `matches no session`，而不是被操作。不传 `session` 时，
`run_command` / `run_bash` / `run_script` 复用本身份的空闲标签或开一个带 tag 的标签；`open_local_tab` 复用本
身份的空闲本地终端。完全省略 `session_tag` 时走的就是上面那条临时、自关闭的路径。

`run_command` 用 `exit=N` 报告退出码；`run_bash` 相同（命令不存在时是 bash 的 127）。命令在 `timeout` 前没跑完（`timeout`），或者看起来在等输入
（`waiting-for-input`，例如一个不是它创建的密码提示）时，此刻还没有退出码，返回 `exit=?` 与那个
状态；接着用 `read_terminal` 看、用 `send_key` 送键。没跑完的命令还会把标签堵住：在
`send_key('ctrl-c')` 被确认真的把干净提示符换回来之前，下一个输入调用会被拒。

## tmux 承载

`connect_host`、`open_local_tab`（新标签）或 `run_on_host`（新标签）拿到 shell 后，会先探测
tmux。Windows 上探测的是 **WSL 里的 tmux**（`wsl.exe -e sh -c ...`），从不探测原生安装。

- **有 tmux**：tab 常驻 attach 到该主机唯一、且始终叫 `agent` 的共享会话——所有客户端、
  所有 `session_tag` 都用它。工作窗按 `<客户端前缀>-<session_tag>` 命名（如
  `dsh-tmux-mcp`、`cc-mti-platform`；更多窗口加 `-2`/`-3`，无 tag 的临时标签用
  `<prefix>-tmp-<token>`）。旧版本留下的 `work` 窗口会在重连或下一次 tmux 查询时自动改名到
  新格式，只动自己 owner 的 work 窗口。窗口和 pane 都带 `@agent_owner`，一个客户端绝不碰另一个
  客户端的窗口或 pane。状态栏带有 `[[KCTMUX]]`、`>>KC:<窗口><<` 与 `>>KCP:<pane><<`，
  服务器靠它们判断 client 当前在哪个窗口、哪个 pane。
- **任务 pane**：`run_command` / `run_bash` / `run_script` / `run_on_host` 分配一个 pane，
  用 `tmux send-keys` 把包装后的命令投进去，再轮询 `tmux capture-pane` 等与 plain 模式相同的
  `kcrc` 结束标记。每窗口第 1 格固定是 dashboard，后面最多 3 个任务 pane，顺序是左右 → 右侧上下 → 左侧上下；第 4 个并发任务
  开新窗口。**完成判据只认 marker**：窗格边框和状态栏不能被误当成“提示符没回来”。
- **打字安全**：控制 pane 只在带外通道不可用时存在。在该路径上，服务器先尝试借用本客户端
  主工作窗的 dashboard 作控制 pane：只有连续两次心跳时间不同（证明渲染循环确实是自己的）
  才停它；没有可借的 dashboard 或状态可疑时，才退回临时独立控制窗。每次键入前服务器用从
  `tmux show-options -g prefix` 读到的 prefix（从不假设是 `C-b`）和从 `tmux list-windows`
  读到的序号（从不假设 0/1）切回这个控制 pane，再读状态栏确认。确认不了就返回错误，
  **不会向任何 pane 键入**。用户随时可以切到任务窗看输出，agent 下一条命令会自动切回
  控制 pane。tmux 模式下 `send_key` 把 ctrl-c / q / esc 投给正在跑的任务 pane（或显式
  `pane=`），而不是当前屏幕上的那个窗格。
- **超时与复用**：任务在 `timeout` 时仍在跑，就返回已产生的输出并标记 `status=running`，
  **保留 pane**。空闲 pane 会被复用；超过 `TERMIUS_TMUX_IDLE_TTL`（默认 600 秒）自动回收，
  也可用 `tmux_reclaim` 立即清理。busy、copy-mode、用户手工 split、以及属于另一个客户端的
  pane 永不销毁。
- **没有 tmux**：照常 plain 模式，行为完全不变，返回里会说明缺失。`install_tmux` 只在用户
  同意后安装：分层安装器（包管理器 → 源码编译 tmux 3.8a，必要时连 libevent 2.1.13-stable /
  ncurses 6.5 一起编），支持离线包，Windows 装进 WSL；源码包先缓存在本机、再经 SFTP 投递，
  目标机没有外网也能装。只有重新探测到 `>= 3.0` 才算装成，否则报出卡在哪一层。
  装完直接继续 tmux 模式，不需要重连。`TERMIUS_TMUX=off` 关闭自动探测与承载。
- **tmux 版本过低或无法识别**：承载要求 tmux >= 3.0，按数字比较（`3.0a`、`3.1b`、
  `next-3.6` 都算；`1.8` 不算）。低于 3.0、版本字符串无法识别、或命令存在但 `tmux -V`
  没有输出时都留在 plain 模式；提示会如实给出检测到的版本、`3.0` 最低要求和升级指引，
  不会说成「没有 tmux」。`install_tmux` 的默认脚本仍要求 >= 3.0，旧版本会进入安装/升级
  流程，而不是被当成「已经安装」复用。

**不要自己驱动 tmux**：不要执行 `tmux attach`、`tmux new-session`、`split-window`、
`send-keys`、`capture-pane`；也不要为了并行自己多开 tab——布局和 pane 池由服务器管理。
**看到 tmux 状态栏不代表命令没跑完**，完成判据是结束标记。

### 任务总览面板（dashboard）

每个工作窗口的第 1 个 pane 固定保留为 **dashboard**（`@agent_state=dashboard`）：里面跑一个
常驻循环，每 0.25 秒（宿主 `sleep` 不支持小数时退回整秒）清屏并重新读取按 tab + 客户端
身份区分状态文件。因此单窗任务槽变成
**dashboard + 最多 3 个任务 pane**；第 4 个并发任务照旧开下一个工作窗口。dashboard
不会被派任务，`send_text` / `send_key` 会拒绝它，`tmux_reclaim` 也不统计、不回收它。
它随新工作窗口一起创建；用户手动 `kill-pane` 后由下一次派发/快照重建；Termius 重连换了
tab id 后也能认回来——tab id 是状态文件名的一部分，live 快照发现路径变了就重启渲染循环。

带外通道不可用时，这个 pane 会被**借作屏幕通道的控制 pane**，不再新建 `kcctl-*` 窗口：
只有连续两次 `刷新: HH:MM:SS` 心跳不同（证明渲染循环确实活着）才会停它；否则原样不动，
退回独立控制窗。带外恢复后它会被恢复成 `@agent_state=dashboard` 并重启循环，状态文件
保留，**绝不 kill**。借用期间 `progress` 仍照常写状态文件，恢复的瞬间就能看到最新面板。

agent 用 `progress(title, steps, note, session_tag, focus=true)` 维护面板：
`steps` 是 `{text, status: done|doing|todo, note}` 的列表。服务端渲染步骤序号、✅/▶/⬜、
备注、最近一条重要信息和更新时间，按**中文显示宽度**（不是 `len()`）对齐与换行，并原子地
写状态文件。更新只写文件、不往任何 pane 里键入，所以跑着的任务不受影响。

循环会在任务全部完成（`@@END@@`）时自停，也会在**闲置**时自停：状态文件超过
`TERMIUS_TMUX_DASH_IDLE` 秒（默认 30 分钟；`0`/`off` 关闭自停）没有被重写，就打印停止原因、
写入 `@agent_dash_paused=1` 后退出，把 pane 交还给 shell。状态文件**从未出现**同样算闲置，
所以没人更新的种子面板不会永远空转。`progress` 会重写文件，从而续期并让已停止的循环重新
接管。`stop_dashboards(session_tag)` 是显式的"现在全停"入口，覆盖该身份连接的所有主机。

tab 进入 tmux 模式时会顺手清理该主机上过期的 dashboard 状态文件（仅限同一 uid 所有、
24 小时未改动的 `/tmp/termius-mcp-dash-*`，绝不碰活跃客户端正在写的文件）。读不了的文件
静默跳过，清理失败只在连接结果里留一句 note。

更新后服务端**尝试**把焦点切到 dashboard，但必须同时满足：该会话的每个 attached client
都停在带 `@agent_owner` 的 pane 上（没有该标记的 pane 属于用户），且最近约 3 秒内没有
键盘输入（读 tmux 的 `client_activity`）。任一不满足就只刷新文件、不动焦点，返回里会说明
是哪个条件拦住了；copy-mode 也不打扰。`TERMIUS_TMUX=off` 或没有 tmux 时没有 dashboard，
`progress` 会直接说明并返回。

### 一个 tab 被多个客户端共用

一旦 tab 成功进入 tmux 模式，它的**标题**就不再编码身份：本机改名为 `tmux`，远程主机改名为
`tmux <地址>`（例如 `tmux 10.168.4.160`），`<客户端前缀>-<session_tag>` 转而成为 tmux 里那个
工作窗口的名字，成员关系写进
`<tab_id>.shared`。这样第二个身份才能复用同一块屏——不同的 `session_tag`、不同的客户端前缀
（`dsh-` 与 `cc-`）、另一个 MCP 进程都会**加入**它，而不是各开一个 tab；于是一台主机真的只有
一个 tab，DSH 与 Claude Code 可以互相看着对方干活。

`open_local_tab`、`connect_host`、`run_on_host` 以及直接执行类工具都参与，顺序是：同 scope 的
共享 tab → 自己的空闲 tab → 新开 tab。只要目标主机存在可加入的共享 tab 就进那一个，哪怕本身份
自己有别的空闲 tab——否则两个客户端各留一个 tab，「共享」就只是名义上的。加入过程不键入、不读屏：
会话级字段从状态文件里取，自己的 `<前缀>-<session_tag>` 窗口由第一条命令通过既有的 pane 池自动
建出来，claim 仍按原规则取得。`new_tab=true` 永不加入；它新开的 tab 进入 tmux 后自己也会变成共享
tab（`tmux-2`、`tmux-3`…）。
`list_terminal_sessions` 会标 `[shared <标题> members=N]`。

两个 agent 同时冷启动时，新 tab 在改名前会再查一次同名共享 tab：已有就加入它、关掉自己刚建的
那个，命令落在已有的那个上。极端情况下两者几乎同时改名，仍可能各留一个 tab（`tmux` 与
`tmux-2`）——这是这条竞态窗口的残余；成员记录与 `@agent_owner` 仍保证两边不会踩到对方的窗口。

共享 tab 因此有对应的保护：别的身份还在用时 `close_tab` 拒绝关闭（最后一个成员离开后记录才消失），
自动收敛绝不关它，卡死自救把它标成 blocked 而不是关掉，任何成员都可以接管别人的 claim（后写者
持有）。它还**拒绝**降级到屏幕通道：带外通道不可用时直接报错并指向 `new_tab=true`，因为往一块多人
共用的屏里键入，靠轮流是换不出安全的。

Termius 重连会给 tab 新 id 并丢掉它的分文件，而 tmux 会话还活着。标题是 `tmux` / `tmux <主机>`
却没有记录的 tab 会被重新收编，但前提是带外 `tmux has-session -t agent` 成功：状态栏在就直接加入，
停在干净提示符说明 tab 被 detach 了，先重新 attach 再加入。纯粹被人改名叫 `tmux`、而会话并不存在
的 tab，仍然不会被接管。

## 输入安全模型

输入类工具（`run_command`、`run_bash`、`send_key`、`send_text`）依次过这些检查；任何一项不过就拒绝调用，且
**一个字都不会打进去**。

1. **单窗口。** 如果打开了多个 Termius 主窗口，输入与 claim 全部拒绝（见 [多窗口](#多窗口)）。
2. **目标显式。** 有多个标签时必须点名，绝不猜活动标签。
3. **每标签调用锁。** 跨进程地保证每个标签同一时刻只有一个输入调用。第二个调用者最多等 5 秒，
   然后被拒，而不是排进一条长命令后面。
4. **Claim。** 标签必须已被本会话 claim。
5. **提示符检查**（仅 `run_command`）。光标必须紧贴在一个提示符符号加空格之后（`$ `、`% `、
   `# `、`> `、`❯ ` 或 oh-my-zsh 默认值），右侧不能再有内容；或者紧贴在 cmd.exe 的默认
   `C:\path>` 之后（它没有尾随空格）。并且屏幕必须在 0.3 秒内保持不变。如果命令还在跑、已经打了
   字、或者有程序正在绘制（`Downloading... 45%`），调用会被拒：否则按键会落进正在运行的程序
   的 stdin，并在某个不可预期时刻被执行。这道检查只决定「什么时候打字是安全的」；一条命令算
   不算结束取决于它的退出码标记回来没有，而不是看屏幕上有没有提示符。
6. **回显检查**（仅 `run_command`）。先打字，只有在回显停止变化后才按回车；如果始终不稳定，就把
   这一行清掉（ctrl-u），什么也不执行。
7. **完整性检查**（`run_command` 与 `run_on_host`）。只拒绝毫无歧义的情形：引号或转义不配对、
   结尾是 `|`、`&&`、`||`、`|&`、`<&`、`>>&`、`>&`、`&>`、`&>>`，以及出现在词首的 `#` 注释
   （它会吞掉退出码标记）。其余一律交给 shell。
8. **标签阻塞。** 到 `timeout` 还没回到标记的命令，或者正在等输入的命令，会让标签进入阻塞态。
   所有输入工具都拒绝向阻塞标签打字——包括被别的会话堵上的标签——只接受 `send_key('ctrl-c')`。
   只有在打断真的把标签还原成干净、不变的提示符之后才解除；否则保持阻塞。真正把下一条命令挡在
   续行提示符或仍在运行的程序之外的，是这道机制，而不是某个 shell 语法模型。

### sudo

`sudo=true` 是两条命令，不是一条。

1. **校验。** 单独执行 `SUDO_PROMPT=<标记> sudo -v`，其中 `<标记>` 随机生成、只属于这一次调用。
   当屏幕上出现一行**正是**该标记时，服务器请 bridge 在渲染进程内部输入 Termius 为该主机保存的
   密码；密码在这里读不到，也不出现在任何返回值里。
2. **执行。** 命令随后经过 `sudo -n -- sh -c '<command>'`。`-n` 无法发问，所以这条命令启动的
   任何东西都不可能再被索要密码。

为什么拆成两步：标记不是秘密。`sudo -p <标记>` 会把它放进 argv，本机任何账户都能从 `ps` 或
`/proc/<pid>/cmdline` 里读到，而且在该 sudo 下运行的程序可以打印这个标记，然后就被喂了密码。
`SUDO_PROMPT` 生存在一个 setuid 二进制的环境里，别的账户读不到；先做校验也保证了在应答提示的那
一刻，调用方的代码一行都没在跑。

- 整行必须是标记本身，仅仅以它结尾不算；出现第二行标记意味着 sudo 又问了一次。
- 被拒绝的密码不会重试：用 ctrl-c 打断该行并让调用失败。重试只会把一个已知错误的密码继续消耗
  登录次数，而 `pam_faillock` 三次就锁账户。在 `run_on_host` 里，被拒的主机会跳过剩余轮次，按
  折叠大小写的名称匹配，所以 `web-1` 与 `WEB-1` 是同一台。
- 没有保存密码的主机会被打断并报告，而不是留在无人应答的提示符上。
- 本服务器没有创建的提示符既不应答也不干等。如果 `sudoers` 保留了 PAM 自己的提示符
  （`passprompt_override` 关掉），或者某个 PAM 模块在问别的东西（比如 OTP），标记永远不会出现；
  该行被打断、调用失败，于是下一条命令不会落进那个正在读输入的东西里。这类主机请你在 Termius
  里自己应答。
- 命令仍然经过单个 `sh -c`，所以引号规则与不用 sudo 时相同。要跑不止一行，用
  `run_script(sudo=true)`。

### Claim 与 session_tag

完整的 agent 身份是 `(客户端前缀, session_tag)` 这一对。客户端前缀由进程环境推导
（`TERMIUS_CLIENT`，其次 `CLAUDECODE` → `cc`、`DSH_SESSION_ID` → `dsh`，都没有则是 `agent`）；
tag 来自调用。一个 claim 让这样一个身份独占某个标签的输入权。它存在的理由：每次调用的锁无法阻止
agent B 在 agent A 的两次调用之间塞进一条命令（A 的 `cd /srv/app`，然后 B 的 `cd /tmp`，然后 A 的
`rm -rf cache/`）。

- 持有者就是 claim 里记下的 `(客户端前缀, session_tag)`。用同一个 tag 的 dsh 调用方和 cc 调用方
  仍是不同身份，所以它们从不会共享 claim、标签或自动标题。一个 MCP 进程可以服务多个身份。只要
  前缀与 tag 不变，进程重启不会丢归属。
- claim 在持有身份调用 `release_terminal` 时结束，或者在没有输入调用的 15 分钟后过期
  （`TERMIUS_CLAIM_IDLE`，比 `run_command` 的 600 秒上限更长）。
- 旧版本写下的 `.opened` 或 `.claim` 记录没有客户端前缀字段，不属于任何身份：每个前缀都把它当孤儿
  （看不见、不复用、不可关、不可 claim）。这是刻意的，服务器从不猜前缀。
- 不传 tag 时，调用方只能用一次性临时标签：`run_command` / `run_script` 开一个，执行，然后无论
  成功、失败还是超时都关掉；`run_on_host`、`put_file`、`get_file` 在 `host=` 时用临时连接，用完
  关闭。需要持久身份的工具（`open_local_tab`、claim/释放、读取/发送、`shell_info`、`reset_shell`、
  `rename_tab`、`close_tab`、`close_all`）会被拒。
- `list_terminal_sessions(session_tag=...)` 显示本身份的 agent 标签加上用户标签（标 `user tab`）；
  属于其他前缀或 tag 的标签、临时标签、没有客户端前缀的旧记录完全隐藏。不带 tag 时只列用户标签，
  并说明 agent 标签无法识别。
- 在可见集合内，读取永不受限。只有持有身份能释放。刻意没有「接管他人 claim」的工具；人可以删除
  `<TERMIUS_LOCK_DIR>/<标签id>.claim`。
- 关不掉的临时标签（例如终端是脏的）绝不强制关闭；调用返回
  `临时 tab <id> 未能关闭，原因 <reason>`，留给你查看。用户打开的标签绝不由 agent 关闭。

### 多窗口

服务器只跟一个 Termius 渲染进程对话。开了多个主窗口时，其他窗口里的标签是看不见的，而像 `web-1`
这样的名字可能在两个窗口里都存在。所以：

| 情形 | 行为 |
|---|---|
| 恰好一个主窗口 | 正常工作 |
| 多于一个主窗口 | `claim_terminal`、`run_command`、`send_key`、`send_text` 被拒，返回 `Nothing was sent.`，即便标签是先前就 claim 过的 |
| 多于一个主窗口，读取类工具 | `read_terminal` 与 `list_terminal_sessions` 仍可用，并追加一条 `WARNING:` 说明视图不完整 |
| 窗口选择 | 取目标 URL 字典序最小的那个，重复调用因此落在同一个窗口 |
| 设置窗口、Termius 后台进程、占用该端口的其他 Electron 应用 | 忽略且不计入；只使用 `file:///Applications/Termius.app/` 之下、`type=primary` 的目标 |
| 标签 id | 会话 id 跨窗口唯一，所以按标签 id 记录的 claim 与锁不会撞车 |
| 不同 agent 会话 | claim 与锁放在一个固定目录里，由所有服务器进程共享，与各会话的 `TMPDIR` 无关 |

Termius 能否同时显示多个 *primary* 窗口，在 10.1.3 上没观察到（只出现一个 `type=primary` 目标）；
这道护栏存在的意义是：万一能，输入会按失败关闭处理。

## 输出过滤与永不返回的内容

`bridge.js` 被注入 Termius 渲染进程，那里的 Redux store 持有已解密的密码与私钥。每个 bridge
函数都**只返回白名单字段**；主机与密钥链条目从不作为对象整体传出。测试会断言：在主机、身份、
SSH 密钥、硬件密钥与 known-host 记录里种下的秘密，不会出现在任何输出中。

## 安装

> **中文完整安装说明（含 DSH 插件与 Claude Code 两处接线）：[docs/INSTALL.zh-CN.md](docs/INSTALL.zh-CN.md)**
>
> 下面是最小步骤；中文文档额外覆盖了 DSH 的插件包配置、`TERMIUS_CLIENT` 身份、Claude Code 的
> 工具权限放行（漏了会静默拒绝）、验证清单、升级与故障排查。

1. 带调试端口启动 Termius（先看 [SECURITY.md](SECURITY.md)）。必须是**彻底重启**——运行中的
   实例会忽略该参数，而第二次启动只是把第一个窗口切到前台：

   macOS：

   ```bash
   osascript -e 'quit app "Termius"'; sleep 2
   open -na Termius --args --remote-debugging-port=9222
   ```

   Windows（PowerShell）：

   ```powershell
   Get-Process Termius -ErrorAction SilentlyContinue | Stop-Process -Force
   Start-Process "$env:LOCALAPPDATA\Programs\Termius\Termius.exe" `
     -ArgumentList '--remote-debugging-address=127.0.0.1','--remote-debugging-port=9222'
   ```

   用 `Invoke-RestMethod http://127.0.0.1:9222/json/version`（或 `curl`）确认。关闭方式：退出，
   然后正常启动 Termius。

2. 在你的 MCP 客户端里注册服务器。脚本以内联方式声明依赖（PEP 723，`requires-python >= 3.11`），
   所以 [uv](https://docs.astral.sh/uv/) 会在首次运行时装上：

   ```json
   {
     "mcpServers": {
       "termius": {
         "command": "uv",
         "args": ["run", "--quiet", "--script", "/path/to/server.py"],
         "autoApprove": ["list_hosts", "list_keychain", "list_terminal_sessions", "read_terminal", "shell_info"]
       }
     }
   }
   ```

   没有 uv 的话，用任意 Python >= 3.11 装上 `mcp==1.27.0` 与 `websockets==17.2`，让客户端直接
   指向该解释器（Claude Code 的项目级 `.mcp.json` 也适用）：

   ```json
   {
     "mcpServers": {
       "termius": {
         "command": "/path/to/venv/bin/python",
         "args": ["/path/to/server.py"]
       }
     }
   }
   ```

   多个客户端可以同时共用一个 Termius。归属按 **(客户端前缀, session_tag)** 身份登记，持久化在
   标签的 `.opened` 标记里，所以前缀不同、tag 相同的客户端永远不会复用或关闭对方的标签；各自的
   `close_tab` / `close_all` 只能触及自己身份开的东西。旧版本写下、没有客户端前缀的记录被视为
   孤儿。不传 tag 时只有临时/一次性路径可用（见 Claim 与 session_tag）。身份也能跨进程重启存续，
   所以被恢复的客户端还拿得回它的工作标签。

   只自动放行读取类工具。把 `connect_host`、`open_local_tab`、`claim_terminal`、
   `release_terminal`、`rename_tab`、`close_tab`、`close_all`、`send_text`、`send_key`、
   `run_command`、`run_on_host`、`run_script`、`put_file`、`get_file` 和 `reset_shell` 留在手动
   批准，这样每条命令执行前人都能看见。

3. 在 Termius 里打开你想让 agent 用的标签。优先给它一个专属标签，而不是你正在打字的那一个。

### 技能文件（可选）

`skills/termius-remote-ops/SKILL.md` 是一份**复制过去就能用**的技能说明，给操作本服务器的
agent 读：该用哪个工具、身份与标签标题怎么算、传文件保证什么又不保证什么、本地终端有哪些
约定。它写成了 DeepSeek Harness 和 Claude Code 通吃的形式——真正有差异的三处（文件工具、
shell 工具、标签前缀）在文首的对照表里点明。

安装就是把这一个文件复制到你的客户端查找技能的位置：

| 客户端 | 路径 |
| --- | --- |
| Claude Code | 装了下面的 Claude Code 插件就**不用复制**，插件自带并自动发现这个技能；只有手工接线时才复制到 `~/.claude/skills/termius-remote-ops/SKILL.md` |
| DeepSeek Harness | 装了下面的插件 bundle 就**不用复制**，它自己会注册这个技能；只有手工接线时才复制到 `~/.dsh/skills/termius-remote-ops/SKILL.md` |

Claude Code 与 DeepSeek Harness 两个插件还会把这条约定作为短的常驻策略（`POLICY.md`）随包携带，
在会话开始时注入——装了插件就生效，不依赖 `AGENTS.md`。

服务器本身不读这个文件。它是给 agent 的提示材料，不是配置——可以随便改、随便删，
也可以复制到任意多台机器上。

### Claude Code 插件包

`plugins/claude-code/` 是一个 Claude Code 插件，**一次安装把整套线接完**：`.mcp.json` 注册
`termius` MCP 服务器，`skills/termius-remote-ops/` 自带技能，启动器在首次启动时自动准备
Python 运行时（venv + `mcp` + `websockets`）。插件发布为 npm 包 `cc-termius-mcp`。

```
/plugin marketplace add wuzhengmao/termius-mcp
/plugin install termius-mcp@termius-mcp
```

venv 在 `~/.claude/termius-mcp/.venv`，引导日志在 `~/.claude/termius-mcp/logs/launch.log`。
前置条件、引导流程与排障见 [plugins/claude-code/README.md](plugins/claude-code/README.md)。

### DeepSeek Harness 插件包

`plugins/deepseek-harness/` 是一个 DSH 插件 bundle，**一次安装把整套线接完**：注册 `termius`
MCP 服务器、注册 `termius-remote-ops` 技能、首次启动时自动准备 Python 运行时（venv +
`mcp` + `websockets`）——不用手写 `mcpServers` 条目，不用复制 `SKILL.md`，也不用自己建 venv。

```bash
dsh plugin add dsh-termius-mcp
```

> 不写版本号即安装最新发布版；要固定某个版本就在包名后加 `@<版本>`。
> 包发布在公网 npmjs。若本机 npm 指向国内镜像（例如腾讯镜像）且尚未同步到最新版，
> 可对这一次安装临时指定官方源：
>
> ```bash
> dsh plugin add dsh-termius-mcp --registry=https://registry.npmjs.org
> ```

发布包里已包含 `runtime/server.py` 与 `runtime/bridge.js`（打包时从仓库根生成）；
引导日志写在 `<DSH_HOME>/logs/termius-mcp.log`。前置条件、引导流程与排障见
[plugins/deepseek-harness/README.md](plugins/deepseek-harness/README.md)。

维护者把两个插件包都发布到 npm。推送 `v<MCP 版本>` tag（版本取自 `server.py` 的
`__version__`）会触发仓库的 `Publish to npm` GitHub Action
（`.github/workflows/publish.yml`），一次发布两个包，各自按自己的 `package.json` 版本；
同一份 workflow 也保留了 `workflow_dispatch` 手动兜底用于单包发布（`package` 输入选择
`claude-code`、`deepseek-harness` 或 `both`），每个发布 job 都会先跑 `npm run verify`。
详细步骤见
[plugins/deepseek-harness/README.md](plugins/deepseek-harness/README.md) 与
[plugins/claude-code/README.md](plugins/claude-code/README.md) 的「发布」章节。

### 配置

| 变量 | 默认 | 含义 |
|---|---|---|
| `TERMIUS_CDP_PORT` | `9222` | 调试端口 |
| `TERMIUS_LOCK_DIR` | `/tmp/termius-mcp-locks-<uid>`，Windows 下为 `%LOCALAPPDATA%\termius-mcp\locks` | claim 与锁文件；所有 agent 会话必须一致 |
| `TERMIUS_FILE_DIR` | `/tmp/termius-mcp-files-<uid>`，Windows 下为 `%LOCALAPPDATA%\termius-mcp\files` | `get_file` 的落盘目录（目录 0700，文件 0600） |
| `TERMIUS_LOCK_WAIT` | `5` | 等待每标签调用锁的秒数 |
| `TERMIUS_SETTLE` | `0.3` | `run_command` 打字前屏幕必须保持不变的秒数 |
| `TERMIUS_SHELL_PROBE_TIMEOUT` | `12` | 一次性的 shell 识别探测最多花多少秒，超时即判为无法识别 |
| `TERMIUS_CLAIM_IDLE` | `900` | 多少秒没有输入调用后 claim 过期 |
| `TERMIUS_HOSTKEY` | `add` | `connect_host` 与首次 host-key 提示：`add` 按「Add and continue」，`once` 按「Continue」，`ask` 什么都不按。变更过的密钥永不接受 |
| `TERMIUS_CONNECT_ALLOW` | 未设 | 逗号分隔的主机名清单，限定 `connect_host` 能打开哪些；不设即允许所有已保存主机 |
| `TERMIUS_CLIENT` | 未设 | 覆盖自动推导的前缀，用作本服务器所开标签的标记（见 [标签标题](#标签标题)） |
| `TERMIUS_TMUX` | `auto` | 自动探测并承载 tmux。`off`（以及 `0`/`no`/`false`/`disable`/`disabled`）让所有标签保持 plain 模式 |
| `TERMIUS_TMUX_EARLY_DASH` | `1` | 标签进入 tmux 时立即创建工作窗口与 dashboard。`off` 恢复旧行为：由第一次 `progress` 按需创建 |
| `TERMIUS_TMUX_DASH_IDLE` | `1800` | 状态文件多少秒没有因 `progress` 重写就停止刷新循环并交还 pane；`0`/`off` 关闭自停，也接受 `30m` / `1h` |

#### 标签标题

本服务器打开的标签命名为 `<前缀>-<session_tag>`，你可以一眼看出是哪个 agent 在打字。前缀取自
MCP 进程的环境：

1. `TERMIUS_CLIENT`，在启动服务器的宿主愿意设置它时。这是唯一可靠的信号，因为有些宿主会把
   自己的变量从子进程里抹掉：DSH 会丢弃**所有** `DSH_*` 变量，所以 `DSH_SESSION_ID` 永远到不了，
   标签就会退化成 `agent-`。它的 `cordis.patch.yml` 里设了 `TERMIUS_CLIENT: dsh`。
2. `CLAUDECODE`，表示一次裸 Claude Code 启动。它排在前面检查，因为 DSH 会把 Claude Code 作为
   子进程启动，子进程会同时继承两套变量。
3. `DSH_SESSION_ID`，在宿主确实透传它时。
4. 以上都没有，用 `agent-`。

标题里带的是**调用方的 tag**，绝不是进程 id：前缀不同、tag 相同的两个客户端分别得到
`dsh-default-workspace` 与 `cc-default-workspace`，是两个一眼就能分开的标签。不传 tag 的调用方
沿用旧的进程身份标题 `<前缀>-<短 id>`，其中短 id 取客户端会话 id 的前八个字母数字——先剥掉
`session-`——或者在没有可见会话 id 时取本进程自己的 token。同一身份的更多标签加 `-2`/`-3`，远程
标签再追加主机名：`dsh-a8e82b1e-192.0.2.10`。复用的标签永不改名。

唯一的例外：成功 attach 到 tmux 的 tab 会被改名一次，本机叫 `tmux`、远程叫 `tmux <地址>`。
原因是此时它属于一个 scope 而不是某个身份，必须能被别的身份按标题发现（见
[一个 tab 被多个客户端共用](#一个-tab-被多个客户端共用)）；`<前缀>-<session_tag>` 这个名字移到
tmux 里的工作窗口上。

## 测试

```bash
# Python：工具、claim、锁、多窗口护栏（假 Termius，不需要 GUI）
uv run --with pytest --with mcp==1.27.0 --with websockets==17.2 python -m pytest tests -q

# JavaScript：bridge.js 跑在假的 React/xterm 树上
node --test tests/

# 手工，对真实 Termius；只往本地标签里打回显命令
uv run --script tests/smoke_live.py "Local Terminal"
```

| 套件 | 覆盖 |
|---|---|
| `tests/test_filters.py` | ANSI 剥离、空行合并、头尾截断、提示符与光标位置检测、按键表 |
| `tests/test_claims_and_locks.py` | claim 归属、死掉的持有者、空闲过期、损坏的 claim 文件、跨进程锁、崩溃后锁释放、锁目录权限 |
| `tests/test_tools.py` | 未 claim 时所有输入工具被拒且一个字未打；目标解析与有上限的错误 id 提示；`run_command` 返回退出码但不含命令文本、每次调用独立的标记、打印出形似标记的行、在打字前就拒绝的明确不完整命令、未跑完的命令阻塞标签且只有还原干净提示符的 ctrl-c 才解除、续行提示符不被当成空闲 shell、吞掉标记的注释被拒、停滞的进度行不被误判为完成；sudo 在独立命令中校验且标记不进 argv、仅仅以标记结尾的提示符不被理会、被拒的密码不重试、没有保存密码的主机被打断、密码不出现在服务器打过的任何内容与任何返回值中；命令活得比 claim 长时 claim 不被人抢走 |
| `tests/test_connect.py` | `connect_host`：复用本会话自己开的标签（登记表），绝不碰人开的标签、别的会话的标签或已被他处 claim 的标签；`list_terminal_sessions` 显示谁开的标签；`new_tab` 总是新开、只开并 claim 新标签；未知/重复名称与允许清单在开标签前就被拒；dry run 什么都不开；多窗口被拒；no-new-tab 与歧义标签不被 claim；先前由人打开的标签永不被接管；跨四种 shell 与三个发行版文件的探测；连接失败按层分类，空白标签被判为报文丢弃而不是丢给 `read_terminal` |
| `tests/test_run_on_host.py` | 一次调用按顺序覆盖多台主机且从不并行；一台失败不影响其余；阻塞标签只让它自己那台失败；第二轮复用标签；`repeat`/`interval` 轮次及其单次睡眠；`keep` 保留 claim；调用方已持有的 claim 不被重复释放；拒绝 sudo 的主机跳过剩余轮次 |
| `tests/test_files.py` | 对命令真的走 `/bin/sh` 的标签测 `put_file` / `get_file` / `run_script`（含退出码后缀）：带引号、`$VAR`、反引号、中日韩字符与 emoji 的载荷逐字节返回；md5 两端比对并带 `command -v md5sum` 分支；等长的损坏与截断的下载被拒；正在增长的日志仍能校验；目标与暂存文件以 0600 创建且显式 `mode` 仍然生效；上传失败后 `/tmp` 不留残留；没有退出码的步骤按失败处理；每个参数都拒绝换行 |
| `tests/test_hygiene.py` | 标记以 0600 原子写入；消失标签的标记被清理；别人还持着的 `.lock` 永不删除；活会话的 claim 永不回收而亡者的会被回收；第二个 Termius 窗口遮住部分标签列表时完全不清理；`claims.mutex` 与 `connect.lock` 不受触碰 |
| `tests/test_multi_window.py` | 窗口计数与选择；多窗口时输入/claim 被拒；读取时的部分视图警告 |
| `tests/bridge.test.js` | `hosts`/`keychain`/`sessions` 里没有秘密；未挂载标签的池查找；不跨标签投递；宽字符行拼接；用于提示符检测的光标位置文本；`connectHost` 解析唯一的已保存主机、绝不新开窗口、绝不返回主机数据；`typeHostPassword` 把保险库密码打进了标签，既不返回密码也不返回其长度，会报告没有密码的主机，也绝不取用同名同地址的另一台已保存主机的密码或身份 |
| `tests/smoke_live.py` | 在真实本地标签上端到端（12 项检查，含一行正在运行的进度） |

测试无法消除的已知限制（停在 `> ` 的 REPL 看起来就像提示符）列在
[SECURITY.md](SECURITY.md#limits-that-remain)。

## 工作原理

`server.py` 通过 Chrome DevTools 协议连上 Termius 的渲染进程，并注入 `bridge.js`（内容哈希变了
就重新注入）。bridge 从应用的 Redux store 里读主机与标签，并通过 Termius 的中介池
（`singletons.mediatorPool.mediatorMap`，按会话 id 索引，标签在不在屏幕上都在）定位每个终端，
找不到时退回扫描已挂载的 `.xterm` 元素。它用 `buffer.active.getLine()` 读，用 `terminal.input()`
打字；两者都不要求标签可见。

### 为什么传文件不开第二条连接

`put_file` 与 `get_file` 既不自己起 SSH 客户端，也不经过终端。Termius 的连接对象在同一个 `ssh2`
客户端上把 `sftp()` 和 `shell()` 并列暴露，所以 SFTP 子系统是作为新通道开在标签已经持有的那条
连接上的。由此得出三件事，也正是实现长成这样的原因：

- **凭据永不被触碰。** 会话早已认证完毕，SFTP 通道继承它。这才使得 `put_file` 在 59 台只有密码
  的已保存主机上可用——本地 `scp` 用不了那些，而本服务器从不读取或返回密码。
- **终端保持安静。** 独立通道意味着没有字节经过 shell，所以上传 5MB 和上传 5 字节在屏幕上完全
  一样。POSIX 主机上的 `run_script` 是例外：它的脚本仍从终端进去，仍受 256KB 上限约束。在本地
  PowerShell 标签上，脚本被写到本机文件从那里执行，脚本文本同样不经过终端。
- **连接必须活着。** 通道活在标签的连接上，所以标签必须仍然连着；bridge 会确认连接在 SSH 客户端
  池里，遇到本地终端直接拒绝，而不是含糊地失败。

bridge 只关 SFTP 通道（`c.fs.close()`），绝不关客户端（`c.end()` 会把标签的 SSH 会话掉线）。文件
字节也不走 CDP：`content` 被写成 0600 的暂存文件，交给渲染进程的只是一个路径，于是 DevTools 通道
上只流动路径、大小和 md5。