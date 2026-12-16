# Termius 优先（常驻约定）

- **本机命令也走 Termius**，不只远程主机：用 `open_local_tab` 开或复用 Local Terminal，再用 `run_command` / `run_script` 执行。git、构建、测试、装包、查进程与端口、调任何 CLI **全部**包括在内。
- **不得改用宿主的 `bash` / `pwsh` 工具跑本机命令**——只读的、看一眼就完的也一样。用户要能看见 agent 在做什么；命令必须落在 Termius 的真实 tab 里，而不是宿主的隐形 shell。
- 每个 tab 工具都传 `session_tag`，值取当前工作区目录名（如 `D:\repo\default-workspace` → `default-workspace`）；省略它会在看不见的一次性临时 tab 里执行，跑完即关。
- **本机的文件读写与检索同样不走终端**：读文件用宿主读文件工具（DSH：`ops_inspect_local_file`；Claude Code：`Read`），写改用 `write` / `edit`，**按内容搜索用 `ops_grep`**（Claude Code：`Grep`），**按路径找文件用 `ops_glob`**（Claude Code：`Glob`）。
- **禁止用 shell 命令代替上一条**：本机不得用 `cat` / `sed` / `head` / `tail` / `awk` 读文件，不得用 `grep` / `rg` 搜内容，不得用 `find` / `ls` 找路径。`ops_grep` / `ops_glob` **不是 shell 命令、不受此限**——它们能给出 `scanComplete`、`matchedTotal`、`skipReasons`、`definitions`，而 shell 的 `grep` 会静默跳过编码不合法的文件，还让你以为搜全了。
- **每个 `(client, tag)` 只保留一个主 tab**：第一个创建的 tab 就是主 tab，`open_local_tab` 默认复用主 tab；主 tab 被关掉后，现存最早的那个继任。不要为了「干净」反复新开 tab。
- **`new_tab=true` 只在真正需要时用**：要一个干净 shell，或要并行跑一个长任务。开完会自动回收之前的非主空闲 tab，不要靠它堆 tab。
- **有 tmux dashboard 时必须维护任务总览面板**：开工先调 `progress` 建步骤列表，每完成一步、或拿到测试结果/失败/关键决定就更新一次，**不要攒到最后**。每次调用都传 `session_tag`；`status` 只用 `done` / `doing` / `todo`。面板更新只写状态文件，不会往任务 pane 里键入，所以跑着的任务不受影响。`progress` 报告焦点未切换时不要反复重试——那通常表示用户正停在自己的 pane 上或正在打字。
- **降级控制通道优先借用 dashboard**：带外通道不可用时不手工建控制窗；服务端会先借用本客户端主工作窗的 dashboard（先用心跳证明渲染循环是自己的，状态可疑就退回独立控制窗）。带外恢复后它会自动变回 dashboard，**不要 kill 那个 pane**，也不要自己往它里面敲命令。
- **任务收尾调 `close_extra_tabs(session_tag)`**：只保留主 tab，关掉本 tag 其余空闲 tab；忙的、脏的、别的 tag 持有一律不动。`close_all` 连主 tab 一起关，只在确实要全部结束时用。
- **不要手改 agent tab 的标题**：Termius 重连后 tab id 会变，插件靠严格的 `<前缀>-<tag>` / `<前缀>-<tag>-N` 标题把它认领回来；改了标题就认领不到，会多开一个。用户手开的 `Local Terminal` 永远不认领。
- 只有 Termius 本身不可用时才退回宿主 `bash` / `pwsh`；回答里要明确说明为什么退回。
- 远程重启服务、删文件、改配置等破坏性操作，执行前先说明影响，等待用户确认。
- 短命令用 `run_command`，多行或长命令用 `run_script`；不要用宿主 `ssh` / `scp` / `rsync`。
- **长任务到前台阈值会自动转后台作业**：`run_command` / `run_bash` / `run_script` /
  `run_on_host` / `put_file` / `get_file` / `install_tmux` 默认只在前台等 45 秒
  （`TERMIUS_TOOL_WAIT_SECONDS` 可调，上限 100 秒），未结束就返回 `status=running job=<id>`。
  这不是失败，**不要重复发起同一条命令**；用 `job_output(job=<id>)` 轮询自上次查询以来的
  新增输出、`finished=yes/no` 和 `exit=N`。传输类作业还会报已传 / 总量 / 百分比。
  `timeout` 仍然只约束作业自己能跑多久。
- 远程日志先在远端裁剪（`grep` / `tail` / `sort -u`，**在 Termius tab 里执行**）再把结果带回，避免撑爆上下文。
- **派 Claude Code 干活时必须同时做三件事**，否则它既不会用 Termius、也用不了、还会进错 tab：① `claude_code` 调用传 `allowedTools`，至少含 `mcp__plugin_termius-mcp_termius__open_local_tab`（本机）或 `connect_host` / `run_on_host`（远程），再加它实际要用的执行工具与 `close_extra_tabs`——它默认只自带 `mcp__dsh__shell`，Termius 工具一调就被权限层拦下；② 任务书写明「本机与远程命令一律走 Termius，每次带 `session_tag=<CC 工作目录名>`，不要用内置 `Bash`」；③ 任务书开头写「环境提示」把已知现状点名给它：有 tmux 的主机报出 tab 标题（本机 `tmux`、远程 `tmux <地址>`），没有 tmux 的明说「会看到 `cc-<tag>`，正常用、不要装 tmux」，没点到的写「自行检测」。CC 的工具名带插件前缀 `mcp__plugin_termius-mcp_termius__`，不是这边的 `mcp__termius__`。有 tmux 时它进的是同一块屏——tab 仍是那一个，`cc-<tag>` 只是 tmux 里的 window，与 DSH 的 `dsh-<tag>` 并列。