# dsh-termius-mcp

把 [termius-mcp](https://github.com/wuzhengmao/termius-mcp) 接进 DeepSeek Harness 的 **DSH Bundle**。
装一次，三样东西一起到位：

| 得到什么 | 怎么来的 |
| --- | --- |
| `termius-remote-ops` skill | 包内 `SKILL.md`，装载时通过 `ctx.skills.register()` 同步注册 |
| 常驻 Termius 优先约定 | 包内 `POLICY.md`，装载时通过 `ctx.systemPrompt.section()` 注册为系统提示段，每轮都在；不依赖 skill 命中或 `AGENTS.md` |
| `termius` MCP 服务器（`mcp__termius__*` 工具） | 先自动准备 Python 运行时，就绪后通过 `ctx.mcpManager.register()` 交给 DSH 托管 |

**不需要**手动配 `MCP_HOST` / `MCP_PORT` / `PATH`，**不需要**预装 `uv`，**不需要**单独克隆仓库。
`server.py`、`bridge.js`、`SKILL.md` 与 `POLICY.md` 在打包时由 `scripts/sync-runtime.mjs` 从仓库源文件同步进包，随 npm 包一起分发，
并与源文件逐字节一致（`npm run sync:check` 会校验）。

## 安装

```bash
# 从 npm 安装（推荐；不写版本号即装最新发布版，要固定版本就在包名后加 @<版本>）
dsh plugin add dsh-termius-mcp

# 本地开发
dsh plugin add "file:D:/git/termius-mcp/plugins/deepseek-harness"
```

> 包发布在公网 npmjs。若本机 npm 指向国内镜像（例如腾讯镜像），新版本同步可能有延迟；
> 装不到最新版时，对这一次安装临时指定官方源：
>
> ```bash
> dsh plugin add dsh-termius-mcp --registry=https://registry.npmjs.org
> ```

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
├── lib/index.js          # apply：注册 skill、常驻约定 + 引导并注册 MCP
├── lib/provision.mjs     # PEP 723 解析 / venv 定位 / 依赖安装（全部依赖注入，可离线测）
├── lib/skill.mjs         # 解析 SKILL.md frontmatter
├── lib/limits.mjs        # limits.json 的候选加载与大小关系校验
├── runtime/server.py     # 构建产物：打包时从仓库根生成，不入 git
├── runtime/bridge.js     # 构建产物：打包时从仓库根生成，不入 git
├── limits.json           # 源文件（仓库根 limits.json 的副本），随包分发
├── SKILL.md              # ← skills/termius-remote-ops/SKILL.md 的副本
├── POLICY.md             # ← skills/termius-remote-ops/POLICY.md 的副本
├── scripts/sync-runtime.mjs
├── locale/{zh,en}.json   # 插件目录里的标题与简介
└── tests/                # node:test，全部离线
```

`runtime/` 是构建产物，不需要手动维护：`npm test`、`npm pack` 与 `npm publish` 前会自动执行
`scripts/sync-runtime.mjs`，从仓库根同步 `server.py` / `bridge.js` / `limits.json`，并从
`skills/termius-remote-ops/` 同步 `SKILL.md` 与 `POLICY.md`。
改完这些文件后跑：

```bash
npm run verify        # 语法检查 + 副本一致性 + 全部单测
```

## 长任务与超时预算

MCP 客户端给一次工具调用的硬时限是 `toolCallTimeoutMs`（当前 180 秒）。插件侧不再让任何
执行/传输工具在前台等满这个时限：

- `limits.json` 是两边共用的唯一来源：仓库根一份源文件，包根一份随包分发的副本；
  `mcpToolCallTimeoutMs`（MCP 客户端时限）、`maxWaitSeconds`（插件侧前台等待上限）、
  `defaultWaitSeconds`（默认阈值）、`minTimeoutMarginMs`（余量）。
  加载时按候选路径依次查找，某一路径缺失不影响下一个。
  JS 与 Python 在加载时都会校验 `mcpToolCallTimeoutMs > maxWaitSeconds * 1000 +
  minTimeoutMarginMs`，配置自相矛盾时直接拒绝启动。
- `run_command` / `run_bash` / `run_script` / `run_on_host`、`put_file` / `get_file`、
  `install_tmux` 在前台等 `TERMIUS_TOOL_WAIT_SECONDS` 秒（默认 45，上限 100）后仍未结束，
  就立刻返回 `status=running job=<id>`，任务留在后台继续跑。
- `job_output(job=<id>)` 返回自上次查询以来的新增输出、`finished=yes/no`、`exit=N`；
  传输类作业还返回已传 / 总量 / 百分比。作业保留 2 小时，并按 `session_tag` 隔离。
- `timeout` 参数语义不变：它约束作业自己能跑多久，而不是这次调用愿意等多久。
- 默认阈值可用环境变量 `TERMIUS_TOOL_WAIT_SECONDS` 调整，不需要改代码；超过
  `maxWaitSeconds` 会按上限截断。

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

## 发布

插件发布到公网 npm（包名 `dsh-termius-mcp`）。仓库里的 `.github/workflows/publish.yml`
在推送 `v<MCP 版本>` 标签（版本取自 `server.py` 的 `__version__`）时自动发布：一次发
dsh 和 cc 两个包，各自按自己的 `package.json` 版本；单包发布用手动 `workflow_dispatch`
（`package` 选 `deepseek-harness`）。每个发布 job 都会先跑 `npm run verify`
（`check && test && sync:check`），测试或 runtime 产物不一致时不会 publish。

### 通过 GitHub Action 发布

1. **配置 secret（首次使用前）**：在仓库 **Settings → Secrets and variables → Actions**
   里添加名为 `NPM_TOKEN` 的 secret。
   - 必须是 npm 的 **Automation** 类型 token；
   - 或使用 Granular token，并勾选 **Bypass 2FA**。
   - 账号开启 2FA 时，普通 token 在 CI 里会直接 403：
     `Two-factor authentication or granular access token with bypass 2fa enabled is required to publish packages`。
2. **bump 版本**：先在 `package.json` 里把 `version` 改成新版本。workflow 会在发布前
   主动检查该版本是否已存在于 registry；已存在就失败并提示 bump，避免白跑发布步骤。
   MCP 项目版本（`server.py` 的 `__version__`）与两个插件包的版本相互独立。
3. **发布**（任选一种）：
   - **tag 自动触发**：推送 `v<MCP 版本>`（例如 `v0.5.0`），tag 必须等于
     `server.py` 的 `__version__`；两个包都会按各自 `package.json` 的版本发布。
   - **手动兜底（单包发布）**：GitHub 仓库页面 → **Actions** → 左侧 **Publish to npm**
     → **Run workflow**，`package` 选 `deepseek-harness`（发两个包就选 `both`），
     再选 npm dist-tag（`latest` / `next`，默认 `latest`），然后运行。

workflow 用 `--provenance` 发布，因此需要 `permissions: id-token: write`（workflow 里
已配置）和 `package.json` 的 `repository` 字段（已配置）。provenance 还要求 npm 能
识别到这是一个公开仓库。

`npm publish` 会依次触发 `prepublishOnly` → `npm run verify`（`check && test && sync:check`）
和 `prepack` → 生成 `runtime/`。所以干净 checkout 也能直接发布，不需要先手动跑 sync。

### 本地手动发布

也可以在本机直接发布：

```bash
cd plugins/deepseek-harness
npm publish
```

如果本机全局 npmrc 指向内网 Nexus，包里的 `publishConfig.registry` 会把本次发布扳回
公网 `https://registry.npmjs.org`。
## 卸载

```bash
dsh plugin remove dsh-termius-mcp
```

venv 不会被删除；要彻底清理，手动删 `<DSH_HOME>/termius-mcp/.venv`。

## 许可

MIT，见 [LICENSE](./LICENSE)。