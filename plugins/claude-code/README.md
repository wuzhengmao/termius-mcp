# termius-mcp · Claude Code 插件

把 [termius-mcp](https://github.com/wuzhengmao/termius-mcp) 接进 Claude Code 的**插件包**。
装一次，三样东西一起到位：

| 得到什么 | 怎么来的 |
| --- | --- |
| `termius-remote-ops` skill | 包内 `skills/termius-remote-ops/SKILL.md`，随插件自动发现 |
| 常驻 Termius 优先约定 | 包内 `POLICY.md`，SessionStart 钩子通过 `additionalContext` 注入，每轮都在；不依赖 skill 命中或 `AGENTS.md` |
| `termius` MCP 服务器（`mcp__termius__*` 工具） | `.mcp.json` 注册 stdio server；启动器首次运行时自动建 venv、装依赖 |

**不需要**手动跑 `claude mcp add`，**不需要**预建 `.venv`，**不需要**单独下载 `server.py`。
`server.py`、`bridge.js`、`SKILL.md` 与 `POLICY.md` 在打包时由 `scripts/sync-runtime.mjs` 从仓库源文件同步进包，
并与源文件逐字节一致（`npm run sync:check` 会校验）。

## 安装

### 从 GitHub marketplace（推荐）

```
/plugin marketplace add wuzhengmao/termius-mcp
/plugin install termius-mcp@termius-mcp
```

marketplace 条目指向 npm 包 `cc-termius-mcp` 的一个固定版本（版本号以 `.claude-plugin/marketplace.json` 为准），所以安装时从 npm 拉取该固定版本。
升级时先更新 marketplace，再更新插件：

```
/plugin marketplace update termius-mcp
/plugin update termius-mcp@termius-mcp
```

### 本地开发

本地加载前先生成运行时与 skill 副本（它们不入 git）：

```bash
cd plugins/claude-code
npm run sync
claude --plugin-dir D:/git/termius-mcp/plugins/claude-code
```

装完**重开会话**（或 `/reload-plugins`），`mcp__termius__*` 与 skill 才会出现在会话里。
MCP 服务器在插件加载后由 Claude Code 拉起，首次启动要准备 Python 运行时，可能需要一两分钟。

## 前置条件

1. **Termius 桌面版，且开着调试端口**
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
   参数只在**首次启动**生效：Termius 已在运行时再次带参启动只会聚焦已有窗口，必须先彻底退出。
   默认端口可在服务器侧用 `TERMIUS_CDP_PORT` 覆盖。

2. **Python 3.11+**（含 Windows 的 `py` 启动器，或 PATH 上的 `python` / `python3`）。

3. **Node.js**：`node` 必须在 PATH 上。启动器与插件 hook 都靠它执行；
   Claude Code 用 npm 安装时天然满足，原生安装（native installer）且系统没有 Node 时需要另装。

`mcp` 与 `websockets` 两个依赖会被装进 `<HOME>/.claude/termius-mcp/.venv`，首次启动需要联网。
依赖清单与最低 Python 版本**只从 `runtime/server.py` 顶部的 PEP 723 头读取**，不在 JS 侧另存一份。

## 运行时引导

```
Claude Code 加载插件
 ├─ skill          → skills/ 目录自动发现，不依赖 Python
 ├─ SessionStart   → node scripts/launch.mjs --check   （会话一开始就预热运行时并注入常驻约定）
 └─ MCP server     → node scripts/launch.mjs
     ├─ parsePep723(runtime/server.py)   → requires-python / dependencies
     ├─ 探测 venv 解释器 → 已能 import 全部依赖就跳过
     ├─ 否则找 3.11+ 解释器 → python -m venv ~/.claude/termius-mcp/.venv
     ├─ <venv>/python -m pip install <deps>
     └─ spawn <venv>/python runtime/server.py，stdio 直通给 Claude Code
```

- 探测顺序：`py -3.11` → `py -3` → `python` → `python3`，逐个校验实际版本
- 幂等：依赖已齐时只做一次 `import` 探测，不重复装
- venv 默认在 `~/.claude/termius-mcp/.venv`；设置 `TERMIUS_DATA_HOME` 可以换一个数据根目录
- SessionStart hook 与 MCP 启动器共用一把文件锁（`<HOME>/.claude/termius-mcp/.install.lock`），
  不会有两个 pip 同时写同一个 venv；MCP 启动器被启动超时杀掉时，hook 会立即接管安装
- MCP 启动器失败时往 stderr 与日志写清原因并以非 0 退出；SessionStart 的 `--check` 只预热，失败也只记日志、仍以 0 退出，不阻塞会话；skill 不受影响

## 文件结构

```
plugins/claude-code/
├── .claude-plugin/plugin.json  # 插件清单
├── .mcp.json                   # termius stdio server，指向启动器
├── skills/
│   └── termius-remote-ops/SKILL.md   # 构建产物：从仓库 skills/ 同步
├── POLICY.md                   # 构建产物：从仓库 skills/ 同步
├── hooks/hooks.json            # SessionStart：会话开始时预热运行时
├── lib/provision.mjs           # PEP 723 解析 / venv 定位 / 依赖安装（全部依赖注入，可离线测）
├── lib/lock.mjs                # 跨进程安装锁
├── scripts/launch.mjs          # 自举 + spawn server.py
├── scripts/sync-runtime.mjs
├── runtime/server.py           # 构建产物：从仓库根同步
├── runtime/bridge.js           # 构建产物：从仓库根同步
├── tests/                      # node:test，全部离线
├── LICENSE
└── README.md
```

`runtime/`、`skills/termius-remote-ops/SKILL.md` 与 `POLICY.md` 由 `scripts/sync-runtime.mjs` 从仓库源文件生成，
**不入 git**：`npm test`、`npm pack` 和 `npm publish` 前都会自动同步，所以发布出去的 tarball
始终与源文件逐字节一致。本地用 `--plugin-dir` 加载前先跑一次 `npm run sync`。

改完源文件后跑：

```bash
npm run verify        # 语法检查 + 副本一致性 + 全部单测
```

## 与手工安装的关系

如果之前按 [docs/INSTALL.zh-CN.md](../../docs/INSTALL.zh-CN.md) 手工接过：

- **删掉旧的 MCP 注册**：`claude mcp remove termius -s user`。否则同名 server 会冲突
  （`claude mcp list` 会报 `Conflicting scopes`），哪一边的工具生效取决于加载顺序。
- **删掉手工 skill**：`~/.claude/skills/termius-remote-ops/`。插件已自带同名 skill，两份共存会重复。
- `~/.claude/settings.json` 里的 `permissions.allow: ["mcp__termius__*"]` 仍然需要保留——
  插件不能替用户授予工具权限。插件提供的工具仍然以 `mcp__termius__*` 暴露，规则不用改。

## 排障

引导过程的每一步都同时写入 `<HOME>/.claude/termius-mcp/logs/launch.log`：

```
2026-12-07T03:20:11.000Z 运行时检查：python>=3.11 deps=mcp==1.27.0,websockets==17.2
2026-12-07T03:20:12.500Z 创建虚拟环境：C:\Users\<你>\.claude\termius-mcp\.venv
2026-12-07T03:20:40.100Z 运行时已安装：...\.venv\Scripts\python.exe
```

| 现象 | 原因与处理 |
| --- | --- |
| 工具列表里没有 `mcp__termius__*` | 先看上面的日志；`/mcp` 里 `termius` 应为 connected。首次安装慢导致启动超时的话，等装完后 `/mcp` 重连一次 |
| 日志里 `找不到 Python 3.11+` | 本机没有可用解释器，装一个官方 Python 3.11+ 后重试；装在非默认目录时把它加进 PATH |
| `无法连接 Termius 调试端口` | Termius 没带 `--remote-debugging-port` 启动，或没彻底退出重启 |
| `mcp-manager: server "termius" is already configured`（其他客户端） | 删掉旧的手工 `mcpServers` 条目 |
| 依赖装到一半失败 | 删掉 `~/.claude/termius-mcp/.venv` 后重开会话重试 |
| 提示 `haven't granted it yet` | 这是权限拒绝，不是连接失败；把 `mcp__termius__*` 加进 `permissions.allow` |

## 发布

插件发布到公网 npm（包名 `cc-termius-mcp`）。仓库的 `.github/workflows/publish.yml`
在推送 `v<MCP 版本>` 标签（版本取自 `server.py` 的 `__version__`）时自动发布：一次发
dsh 和 cc 两个包，各自按自己的 `package.json` 版本；单包发布用手动 `workflow_dispatch`
（`package` 选 `claude-code`）。每个发布 job 都会先跑 `npm run verify`，测试或 runtime
产物不一致时不会 publish。

1. 把 `plugins/claude-code/package.json` 的 `version` 改成新版本，并同步
   `.claude-plugin/marketplace.json` 里同一条目的 `version`（单测会校验两者一致）。
2. 发布（任选一种）：
   - **tag 自动触发**：推送 `v<MCP 版本>`（例如 `v0.5.0`），tag 必须等于
     `server.py` 的 `__version__`；两个包都按各自 `package.json` 的版本发布。
   - **手动兜底（单包发布）**：GitHub 仓库页面 → **Actions** → **Publish to npm** →
     **Run workflow**，`package` 选 `claude-code`（或 `both`），再选 dist-tag
     （`latest` / `next`）。
3. 用户端先 `/plugin marketplace update termius-mcp`，再 `/plugin update termius-mcp@termius-mcp`。

`npm publish` 会依次触发 `prepublishOnly` → `npm run verify`（`check && test && sync:check`）
和 `prepack` → 同步 `runtime/`、`SKILL.md` 与 `POLICY.md`，所以干净 checkout 也能直接发布。
workflow 用 `--provenance` 发布，依赖 `package.json` 的 `repository` 字段。

`NPM_TOKEN` 必须是 npm 的 **Automation** token，或勾选了 **Bypass 2FA** 的 Granular token；
普通 token 在账号开了 2FA 时会 403。

本地手动发布：

```bash
cd plugins/claude-code
npm publish
```

`publishConfig.registry` 会把本次发布扳回公网 `https://registry.npmjs.org/`，不受本机 npmrc 影响。

## 卸载

```
/plugin uninstall termius-mcp@termius-mcp
```

venv 不会被删除；要彻底清理，手动删 `~/.claude/termius-mcp/.venv`。

## 许可

MIT，见 [LICENSE](./LICENSE)。