# Termius 优先（常驻约定）

- **本机命令也走 Termius**，不只远程主机：用 `open_local_tab` 开或复用 Local Terminal，再用 `run_command` / `run_script` 执行；`ls`、`git status`、构建、测试、查进程与端口都包括。
- 用户要能看见 agent 在做什么；命令必须落在 Termius 的真实 tab 里，而不是宿主的隐形 shell。
- 每个 tab 工具都传 `session_tag`，值取当前工作区目录名（如 `D:\repo\default-workspace` → `default-workspace`）；省略它会在看不见的一次性临时 tab 里执行，跑完即关。
- 文件读写例外：读文件、写文件、grep 文件内容直接用宿主的文件工具，不必刷到终端。
- 只有 Termius 本身不可用时才退回宿主 `bash` / `pwsh`；回答里要明确说明为什么退回。
- 远程重启服务、删文件、改配置等破坏性操作，执行前先说明影响，等待用户确认。
- 短命令用 `run_command`，多行或长命令用 `run_script`；不要用宿主 `ssh` / `scp` / `rsync`。
- 远程日志先在远端裁剪（`grep` / `tail` / `sort -u`）再把结果带回，避免撑爆上下文。