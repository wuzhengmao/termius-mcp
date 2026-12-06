# dsh-termius-mcp

把 [termius-mcp](https://github.com/wuzhengmao/termius-mcp) 接进 DeepSeek Harness 的 **DSH Bundle**。
装一次，两样东西一起到位：

| 得到什么 | 怎么来的 |
| --- | --- |
| `termius-remote-ops` skill | 包内 `SKILL.md`，装载时通过 `ctx.skills.register()` 同步注册 |
| `termius` MCP 服务器（`mcp__termius__*` 工具） | 先自动准备 Python 运行时，就绪后通过 `ctx.mcpManager.register()` 交给 DSH 托管 |

**不需要**手动配 `MCP_HOST` / `MCP_PORT` / `PATH`，**不需要**预装 `uv`，**不需要**单独克隆仓库。
`server.py` 与 `bridge.js` 已随包附带，运行时与仓库根文件逐字节一致（`npm run sync:check` 会校验）。

## 安装

```bash
# 锁定提交（推荐，升级时显式改 SHA）
dsh plugin install "github:wuzhengmao/termius-mcp#<40位commit-sha>&path:plugins/deepseek-harness"

# 跟随默认分支
dsh plugin install "github:wuzhengmao/termius-mcp#path:plugins/deepseek-harness"

# 本地开发
dsh plugin install "file:D:/git/termius-mcp/plugins/deepseek-harness"
```

> `#path:` 片段由 pnpm 解析，DSH 的 `parseInstallSpec` 会把它规范成固定的 git origin，
> 所以「锁定提交」和「跟随分支」是**两个不同的安装来源**，切换方式等于重装。

装完**重启 DSH**（或重载 profile），工具才会出现在会话里。

## 前置条件

1. **Termius 桌面版，且开着调试端口**
   ```bash
   # Windows
   "%LOCALAPPDATA%\Programs\Termius\Termius.exe" --remote-debugging-address=127.0.0.1 --remote-debugging-port=9222
   # macOS
   open -a Termius --args --remote-debugging-port=9222
   ```
   参数只在**首次启动**生效：Termius 已在运行时再次带参启动只会聚焦已有窗口，必须先彻底退出。
   默认端口可在宿主侧用 `TERMIUS_CDP_PORT` 覆盖。

2. **Python 3.11+**（含 Windows 的 `py` 启动器，或 PATH 上的 `python` / `python3`）。

`mcp` 与 `websockets` 两个依赖会被装进 `<DSH_HOME>/termius-mcp/.venv`，首次启动需要联网。
依赖清单与最低 Python 版本**只从 `runtime/server.py` 顶部的 PEP 723 头读取**，不在 JS 侧另存一份。

## 运行时引导

```
apply()
 ├─ skill          → 同步注册，不依赖 Python
 └─ bootstrap (后台)
     ├─ parsePep723(server.py)        → requires-python / dependencies
     ├─ 探测 venv 解释器 → 已能 import 全部依赖就跳过
     ├─ 否则找 3.11+ 解释器 → python -m venv <DSH_HOME>/termius-mcp/.venv
     ├─ <venv>/python -m pip install <deps>
     └─ ctx.mcpManager.register('termius', { transport:'stdio', ... })
```

- 探测顺序：`py -3.11` → `py -3` → `python` → `python3`，逐个校验实际版本
- 幂等：依赖已齐时只做一次 `import` 探测，不重复装
- **失败只降级**：缺 Python / 装不上依赖时写一条 warn 日志并保留 skill，绝不从 `apply` 抛出——
  否则插件行会变成 failed，连带 skill 一起失效
- 卸载时：先标记已卸载（异步引导据此放弃注册），再 `abort` 在跑的子进程，最后撤 MCP 注册

## 文件结构

```
plugins/deepseek-harness/
├── cordis.patch.yml      # bundle patch：insert 一行 Host 插件
├── package.json          # dsh.manifestVersion + dsh.bundle.patch
├── lib/index.js          # apply：注册 skill + 引导并注册 MCP
├── lib/provision.mjs     # PEP 723 解析 / venv 定位 / 依赖安装（全部依赖注入，可离线测）
├── lib/skill.mjs         # 解析 SKILL.md frontmatter
├── runtime/server.py     # ← 仓库根同位文件的副本
├── runtime/bridge.js     # ← 仓库根同位文件的副本
├── SKILL.md              # ← skills/termius-remote-ops/SKILL.md 的副本
├── scripts/sync-runtime.mjs
├── locale/{zh,en}.json   # 插件目录里的标题与简介
└── tests/                # node:test，全部离线
```

改完 `server.py` / `bridge.js` / `SKILL.md` 记得在包内同步：

```bash
npm run sync          # 从仓库根复制最新版本
npm run verify        # 语法检查 + 副本一致性 + 全部单测
```

## 排障

引导过程的每一步都同时写入 `<DSH_HOME>/logs/termius-mcp.log`（Windows 一般是
`C:\Users\<你>\.dsh\logs\termius-mcp.log`），GUI 启动时看不到控制台输出，直接看这个文件：

```
2026-12-06T17:14:41.478Z bootstrap 开始 pid=17748 dshHome=C:\Users\Mingy\.dsh dshHomeEnv=undefined
2026-12-06T17:14:43.820Z 运行时就绪 provisioned=false python=...\.venv\Scripts\python.exe
2026-12-06T17:14:43.821Z ctx.get('mcpManager') → McpServerManager register=true
2026-12-06T17:14:43.822Z 已注册 MCP 服务器
```

| 现象 | 原因与处理 |
| --- | --- |
| 工具列表里没有 `mcp__termius__*` | 先看上面那个日志文件；`已注册 MCP 服务器` 之后仍没有工具，说明是**本会话**的工具清单早就定好了——新开会话即可 |
| 日志停在 `ctx.get('mcpManager') → undefined` | 宿主没提供 mcpManager 服务（profile 里没有 `@deepseek-ai/dsh-mcp-server-manager`），把日志内容报给插件作者 |
| 日志里 `找不到 Python 3.11+` | 本机没有可用解释器，装一个官方 Python 3.11+ 后重试；装在非默认目录时把它加进 PATH |
| `无法连接 Termius 调试端口` | Termius 没带 `--remote-debugging-port` 启动，或没彻底退出重启 |
| `mcp-manager: server "termius" is already configured` | 还有旧的手工 `mcpServers` 条目或旧本地插件占着同一个名字，先删掉那份配置 |
| 依赖装到一半失败 | 删掉 `<DSH_HOME>/termius-mcp/.venv` 后重启 DSH 重试 |

## 卸载

```bash
dsh plugin remove dsh-termius-mcp
```

venv 不会被删除；要彻底清理，手动删 `<DSH_HOME>/termius-mcp/.venv`。

## 许可

MIT，见 [LICENSE](./LICENSE)。