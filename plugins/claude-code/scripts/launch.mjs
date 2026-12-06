#!/usr/bin/env node
/**
 * Claude Code 插件的 MCP 启动器。
 *
 * Claude Code 拉起本进程后，本进程负责：
 *   1. 从 runtime/server.py 的 PEP 723 头读出依赖；
 *   2. 确保 `<dataHome>/termius-mcp/.venv` 存在且依赖齐全（首次会联网安装）；
 *   3. 把 stdio 原样交给 server.py。
 *
 * 之所以不让 .mcp.json 直接指向 python：插件无法要求用户预先建 venv，
 * 而 Claude Code 的 MCP 配置只能给一条命令，所以自举只能放在这条命令里。
 *
 * 诊断日志同时写 stderr 与 `<dataHome>/termius-mcp/logs/launch.log`：
 * GUI / 非交互会话里 stderr 不一定看得到，排障时直接看文件。
 *
 *   node scripts/launch.mjs           # 正常启动 MCP server
 *   node scripts/launch.mjs --check   # 只准备运行时，供 SessionStart hook 预热
 *
 * @module termius-mcp-plugin/launch
 */

import { spawn } from 'node:child_process'
import { appendFileSync, mkdirSync, readFileSync } from 'node:fs'
import { homedir } from 'node:os'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

import { withProvisionLock } from '../lib/lock.mjs'
import { RuntimeBootstrapError, ensureRuntime, parsePep723 } from '../lib/provision.mjs'

const PACKAGE_ROOT = join(dirname(fileURLToPath(import.meta.url)), '..')
const SERVER_PY = join(PACKAGE_ROOT, 'runtime', 'server.py')
const CHECK_ONLY = process.argv.includes('--check')

/**
 * 数据根目录：默认 `~/.claude`，可用 TERMIUS_DATA_HOME 覆盖（测试/离线环境用）。
 *
 * @returns {string}
 */
function resolveDataHome() {
  const configured = process.env.TERMIUS_DATA_HOME
  if (typeof configured === 'string' && configured.trim() !== '') return configured.trim()
  return join(homedir(), '.claude')
}

/**
 * 建一个同时写 stderr 与日志文件的记录函数。
 *
 * @param {string} dataHome
 * @returns {(message: string) => void}
 */
function createLogger(dataHome) {
  const logFile = join(dataHome, 'termius-mcp', 'logs', 'launch.log')
  let fileReady = true
  try {
    mkdirSync(dirname(logFile), { recursive: true })
  } catch {
    fileReady = false
  }
  return (message) => {
    const line = `${new Date().toISOString()} ${message}`
    process.stderr.write(`[termius-mcp] ${message}\n`)
    if (!fileReady) return
    try {
      appendFileSync(logFile, `${line}\n`, 'utf8')
    } catch {
      fileReady = false
    }
  }
}

/**
 * 准备运行时并返回 venv 解释器路径。
 *
 * @param {(message: string) => void} log
 * @returns {Promise<string>}
 */
async function prepareRuntime(log) {
  const dataHome = resolveDataHome()
  const header = readFileSync(SERVER_PY, 'utf8').slice(0, 8_000)
  const { minMajor, minMinor, dependencies } = parsePep723(header)
  log(`运行时检查：python>=${minMajor}.${minMinor} deps=${dependencies.join(',')}`)

  return withProvisionLock(dataHome, async () => {
    const { python, provisioned } = await ensureRuntime({
      dataHome,
      dependencies,
      minMajor,
      minMinor,
      log,
    })
    log(provisioned ? `运行时已安装：${python}` : `运行时已就绪：${python}`)
    return python
  }, { log })
}

/**
 * 启动 MCP server，stdio 直通。
 *
 * @param {string} python
 * @param {(message: string) => void} log
 * @returns {void}
 */
function startServer(python, log) {
  const child = spawn(python, [SERVER_PY], {
    stdio: 'inherit',
    windowsHide: true,
    cwd: PACKAGE_ROOT,
    env: {
      ...process.env,
      // Claude Code 自带 CLAUDECODE，server.py 也能自己推导成 cc；显式设置是为了
      // 防止宿主清理环境变量后 tab 前缀退化成 agent-。
      TERMIUS_CLIENT: process.env.TERMIUS_CLIENT || 'cc',
    },
  })

  child.on('error', (error) => {
    log(`启动 server.py 失败：${error.message}`)
    process.exitCode = 1
  })
  child.on('exit', (code, signal) => {
    process.exitCode = code ?? (signal === null ? 1 : 0)
  })

  for (const signal of ['SIGINT', 'SIGTERM']) {
    process.on(signal, () => {
      try {
        child.kill(signal)
      } catch {
        // 子进程已退出
      }
    })
  }
}

async function main() {
  const log = createLogger(resolveDataHome())
  try {
    const python = await prepareRuntime(log)
    if (CHECK_ONLY) return
    startServer(python, log)
  } catch (error) {
    if (error instanceof RuntimeBootstrapError) {
      log(`Termius MCP 未能启动：${error.message}`)
    } else {
      log(`Termius MCP 启动失败：${error instanceof Error ? error.stack ?? error.message : String(error)}`)
    }
    process.exitCode = 1
  }
}

await main()