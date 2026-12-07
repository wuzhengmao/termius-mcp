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
 *   node scripts/launch.mjs --check   # 预热运行时并输出 SessionStart 附加上下文
 *
 * @module termius-mcp-plugin/launch
 */

import { spawn } from 'node:child_process'
import { appendFileSync, mkdirSync, readFileSync, realpathSync } from 'node:fs'
import { homedir } from 'node:os'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

import { withProvisionLock } from '../lib/lock.mjs'
import { RuntimeBootstrapError, ensureRuntime, parsePep723 } from '../lib/provision.mjs'

const PACKAGE_ROOT = join(dirname(fileURLToPath(import.meta.url)), '..')
const SERVER_PY = join(PACKAGE_ROOT, 'runtime', 'server.py')
const POLICY_MD = join(PACKAGE_ROOT, 'POLICY.md')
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
 * SessionStart 钩子的附加上下文。
 *
 * 只在 `--check` 分支调用：正常启动时 stdout 是 server.py 的 JSON-RPC 通道，
 * 这里绝不能写入任何字节。失败只记 stderr，不改变退出码，也不阻塞会话启动。
 *
 * @param {(message: string) => void} log
 * @returns {void}
 */
function emitSessionContext(log, write = (text) => process.stdout.write(text)) {
  let text
  try {
    text = readFileSync(POLICY_MD, 'utf8')
  } catch (error) {
    log(`读取常驻约定失败，跳过注入：${error instanceof Error ? error.message : String(error)}`)
    return
  }
  if (text.trim() === '') {
    log('常驻约定为空，跳过注入')
    return
  }

  try {
    const payload = JSON.stringify({
      hookSpecificOutput: {
        hookEventName: 'SessionStart',
        additionalContext: text,
      },
    })
    write(`${payload}\n`)
    log(`已注入 SessionStart additionalContext chars=${text.length}`)
  } catch (error) {
    log(`输出常驻约定失败，跳过注入：${error instanceof Error ? error.message : String(error)}`)
  }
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

/**
 * 执行一次启动流程。
 *
 * `--check` 分支先输出约定、再预热运行时：约定与 Python 无关，预热失败只记日志
 * 并返回 0，绝不能连带吞掉 stdout 里的那段 JSON，也不能让 SessionStart 钩子报错。
 * 正常启动分支不写 stdout；那里的运行时失败才返回 1。
 *
 * 测试通过注入 prepare / start / writeStdout 覆盖失败路径；生产环境全部用默认实现。
 *
 * @param {object} [options]
 * @param {boolean} [options.checkOnly]
 * @param {(message: string) => void} [options.log]
 * @param {(log: (message: string) => void) => Promise<string>} [options.prepare]
 * @param {(log: (message: string) => void, write: (text: string) => void) => void} [options.emitContext]
 * @param {(python: string, log: (message: string) => void) => void} [options.start]
 * @param {(text: string) => void} [options.writeStdout]
 * @returns {Promise<number>} 退出码
 */
export async function runLaunch(options = {}) {
  const {
    checkOnly = CHECK_ONLY,
    log = createLogger(resolveDataHome()),
    prepare = prepareRuntime,
    emitContext = emitSessionContext,
    start = startServer,
    writeStdout = (text) => process.stdout.write(text),
  } = options

  const logFailure = (error) => {
    if (error instanceof RuntimeBootstrapError) {
      log(`Termius MCP 未能启动：${error.message}`)
    } else {
      log(`Termius MCP 启动失败：${error instanceof Error ? error.stack ?? error.message : String(error)}`)
    }
  }

  if (checkOnly) {
    // 只写一次：先注入约定，再预热。--check 是 SessionStart 钩子，失败只记日志，
    // 退出码恒为 0；否则宿主可能把已经写出的约定当成错误输出丢弃或弹窗。
    emitContext(log, writeStdout)
    try {
      await prepare(log)
    } catch (error) {
      logFailure(error)
    }
    return 0
  }

  try {
    const python = await prepare(log)
    start(python, log)
    return 0
  } catch (error) {
    logFailure(error)
    return 1
  }
}

async function main() {
  const exitCode = await runLaunch()
  if (exitCode !== 0) process.exitCode = exitCode
}

/**
 * 只有作为脚本直接运行时才执行 main；测试 import 本模块时不能触发真实启动。
 * 用 realpath 比较，避免 Windows 盘符大小写或软链接造成误判。
 *
 * @returns {boolean}
 */
function isMainModule() {
  if (process.argv[1] === undefined) return false
  try {
    return realpathSync(process.argv[1]) === realpathSync(fileURLToPath(import.meta.url))
  } catch {
    return false
  }
}

if (isMainModule()) await main()