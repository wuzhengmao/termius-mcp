# Termius 优先（常驻约定）

- **本机命令也走 Termius**，不只远程主机：用 `open_local_tab` 开或复用 Local Terminal，再用 `run_command` / `run_script` 执行。git、构建、测试、装包、查进程与端口、调任何 CLI **全部**包括在内。
- **不得改用宿主的 `bash` / `pwsh` 工具跑本机命令**——只读的、看一眼就完的也一样。用户要能看见 agent 在做什么；命令必须落在 Termius 的真实 tab 里，而不是宿主的隐形 shell。
- 每个 tab 工具都传 `session_tag`，值取当前工作区目录名（如 `D:\repo\default-workspace` → `default-workspace`）；省略它会在看不见的一次性临时 tab 里执行，跑完即关。
- **本机的文件读写与检索同样不走终端**：读文件用宿主读文件工具（DSH：`ops_inspect_local_file`；Claude Code：`Read`），写改用 `write` / `edit`，**按内容搜索用 `ops_grep`**（Claude Code：`Grep`），**按路径找文件用 `ops_glob`**（Claude Code：`Glob`）。
- **禁止用 shell 命令代替上一条**：本机不得用 `cat` / `sed` / `head` / `tail` / `awk` 读文件，不得用 `grep` / `rg` 搜内容，不得用 `find` / `ls` 找路径。`ops_grep` / `ops_glob` **不是 shell 命令、不受此限**——它们能给出 `scanComplete`、`matchedTotal`、`skipReasons`、`definitions`，而 shell 的 `grep` 会静默跳过编码不合法的文件，还让你以为搜全了。
- 只有 Termius 本身不可用时才退回宿主 `bash` / `pwsh`；回答里要明确说明为什么退回。
- 远程重启服务、删文件、改配置等破坏性操作，执行前先说明影响，等待用户确认。
- 短命令用 `run_command`，多行或长命令用 `run_script`；不要用宿主 `ssh` / `scp` / `rsync`。
- 远程日志先在远端裁剪（`grep` / `tail` / `sort -u`，**在 Termius tab 里执行**）再把结果带回，避免撑爆上下文。