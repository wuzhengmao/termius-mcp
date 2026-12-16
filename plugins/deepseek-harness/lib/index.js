/**
 * dsh-termius-mcp · Host 半端入口（ESM）。
 *
 * 装好本包即自动获得三样东西，用户不需要配路径、不需要手动建 Python 环境：
 *   1. `termius-remote-ops` skill —— `ctx.skills.register()`，在 apply 里**同步**完成；
 *   2. 常驻的 Termius 优先约定 —— 注册为系统提示段，每轮都在；宿主没有
 *      `systemPrompt` 服务时只记 warn 并跳过，不影响其它功能；
 *   3. `termius` MCP 服务器 —— 先把 Python 运行时准备好（探测解释器 → 建 venv →
 *      装依赖），就绪后 `ctx.mcpManager.register()` 交给 DSH 托管。
 *
 * 导出形态：**只有具名导出** `{ name, inject, apply }`。
 *   ⚠ 绝不能加 `export default`：DSH loader 会把 ESM 默认导出当成插件本体，
 *   于是 name/inject 等元数据全部丢失。
 *   `apply` 的返回值会被 cordis 当作 effect 解释，只允许 undefined / 清理函数 /
 *   thenable / Iterator，返回普通对象会抛 `TypeError("Invalid effect")`，所以这里
 *   **不返回任何东西**，清理逻辑一律通过 `ctx.effect` 登记。
 *
 * 失败策略：Python 引导失败属于「MCP 暂时用不了」，不是「DSH 装坏了」，
 * 因此只写日志并把原因说清楚，**绝不从 apply 抛出**——否则插件行会变成 failed，
 * 连带 skill 一起失效。
 *
 * @module dsh-termius-mcp
 */

import { appendFileSync, mkdirSync, readFileSync, renameSync, unlinkSync, writeFileSync } from 'node:fs'
import { randomUUID } from 'node:crypto'
import { homedir } from 'node:os'
import { basename, dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { RuntimeBootstrapError, ensureRuntime, parsePep723 } from './provision.mjs'
import { parseSkillMarkdown } from './skill.mjs'
import { loadLimits, validateLimits } from './limits.mjs'

/** 宿主侧插件名（Loader 诊断用）。 */
export const name = 'dsh-termius-mcp'

/**
 * 硬依赖只有 skills：skill 注册是本包的主功能之一，skills 服务必须就绪。
 * mcpManager 走运行时 `ctx.get('mcpManager')` 探测——它由别的插件装载，可能晚于
 * 本包就绪，所以引导结束后轮询等待，但不必为它阻塞插件装载。
 */
export const inject = ['skills']

/** MCP 服务器在 DSH 里的名字（工具前缀 `mcp__termius__*`）。 */
const MCP_SERVER_NAME = 'termius'

/** 常驻系统提示段的名字：带命名空间，避免与其它插件冲突。 */
const POLICY_SECTION_NAME = 'termius-mcp:policy'

/**
 * 超时预算只认 limits.json 这一份：Python 侧用同一个文件决定工具调用最多在前台
 * 阻塞多久。包根副本由 sync-runtime.mjs 同步；某一路径缺失时继续试下一个。
 */
const RUNTIME_LIMITS = validateLimits(loadLimits())

/** 工具调用超时：MCP 客户端层给整次调用的硬上限。 */
const TOOL_CALL_TIMEOUT_MS = RUNTIME_LIMITS.mcpToolCallTimeoutMs

/** 首次启动要等 pip 装依赖，给足启动预算。 */
const STARTUP_TIMEOUT_MS = 120_000

/**
 * 等 `mcpManager` 就绪的上限。
 *
 * `mcpManager` 由另一个插件（`@deepseek-ai/dsh-mcp-manager`）提供，DSH 的装载顺序
 * 不由本包决定：Python 引导通常较慢，但 `apply` 阶段就可能先于 `mcpManager` 就绪，
 * 取一次就判定「没有」会漏注册。因此这里轮询等待，超时才放弃。
 */
const MCP_MANAGER_WAIT_TIMEOUT_MS = 30_000

/** `mcpManager` 的轮询间隔。 */
const MCP_MANAGER_POLL_INTERVAL_MS = 100

const PACKAGE_ROOT = join(dirname(fileURLToPath(import.meta.url)), '..')
const SERVER_PY = join(PACKAGE_ROOT, 'runtime', 'server.py')
const SKILL_MD = join(PACKAGE_ROOT, 'SKILL.md')
const POLICY_MD = join(PACKAGE_ROOT, 'POLICY.md')

/**
 * server.py 的 SESSION_TAG_MAX 与非法字符集；文件名必须与 Python 侧逐字一致，
 * 否则 dsh-todo-<tag>.json 会对不上，功能静默失效。
 */
const SESSION_TAG_MAX = 32
const SESSION_TAG_BAD = /[^A-Za-z0-9._-]/g

/**
 * 插件装配。
 *
 * @param {import('@deepseek-ai/cordis').Context} ctx 宿主上下文
 * @param {{ bootstrap?: typeof ensureRuntime, mcpManagerWaitMs?: number }} [config] patch 层配置；生产环境为空
 * @returns {undefined} cordis 插件契约：不得返回普通对象
 */
export function apply(ctx, config) {
  /**
   * 宿主 logger 可能因平台差异缺方法，任何情况下都不让日志本身炸掉主流程。
   *
   * @param {'info' | 'warn' | 'error'} level
   * @param {string} message
   * @param {unknown} [detail]
   */
  const log = (level, message, detail) => {
    try {
      const sink = ctx.logger?.[level] ?? ctx.logger?.info
      if (typeof sink !== 'function') return
      if (detail === undefined) sink.call(ctx.logger, `[termius-mcp] ${message}`)
      else sink.call(ctx.logger, `[termius-mcp] ${message}`, detail)
    } catch {
      // 日志通道异常不影响装配
    }
  }

  const configuredDshHome = typeof config?.dshHome === 'string' && config.dshHome !== '' ? config.dshHome : undefined
  const resolvedDshHome = configuredDshHome ?? resolveDshHome()
  const trace = pickTrace(config) ?? createTracer(resolvedDshHome)

  let disposed = false
  let mcpDispose = null
  const lifetime = new AbortController()

  // 撤除顺序：先标记已卸载（异步引导据此放弃注册），再中止子进程，最后撤 MCP。
  ctx.effect(() => () => {
    disposed = true
    lifetime.abort()
    const dispose = mcpDispose
    mcpDispose = null
    if (typeof dispose === 'function') {
      try {
        dispose()
      } catch (error) {
        log('warn', '撤除 MCP 服务器注册时出错', error)
      }
    }
  })

  // ── 1. skill：同步注册，不依赖 Python ──────────────────────────────────────
  ctx.effect(() => {
    const skill = parseSkillMarkdown(readFileSync(SKILL_MD, 'utf8'))
    const dispose = ctx.skills.register({
      name: skill.name,
      description: skill.description,
      content: skill.content,
      // DSH 的 skill 定义要求 source 是字符串：register() 只给 invocation / provider
      // 补默认值，source 没有默认，缺了它注册能过、catalog 也列得出来，但真正
      // `skill` 加载时会抛 `loaded skill "<name>" source must be a string`。
      source: 'bundled',
    })
    log('info', `已注册 skill：${skill.name}`)
    return () => {
      if (typeof dispose === 'function') dispose()
    }
  })

  // ── 2. 常驻约定：注册为系统提示段，不依赖 skill 是否被命中 ──────────────────
  ctx.effect(() => {
    const prompt = ctx.get('systemPrompt')
    if (prompt === undefined || prompt === null) {
      log('warn', '没有找到 systemPrompt 服务，Termius 常驻约定未注册')
      trace('缺少 systemPrompt，常驻约定未注册')
      return () => {}
    }

    try {
      const text = readFileSync(POLICY_MD, 'utf8')
      if (text.trim() === '') {
        log('warn', `Termius 常驻约定为空，跳过：${POLICY_MD}`)
        return () => {}
      }
      const order = resolvePolicyOrder(prompt)
      const dispose = prompt.section({
        name: POLICY_SECTION_NAME,
        order,
        interpolate: false,
        text,
      })
      log('info', `已注册系统提示段 name=${POLICY_SECTION_NAME} order=${order}`)
      trace(`已注册系统提示段 name=${POLICY_SECTION_NAME} order=${order}`)
      return () => {
        if (typeof dispose === 'function') dispose()
      }
    } catch (error) {
      log('warn', '注册 Termius 常驻约定失败', error)
      return () => {}
    }
  })

  // ── 3. DSH todo 同源：监听 todo_write，旁路写 dsh-todo-<tag>.json ─────────
  //    只写文件，绝不碰工具执行与返回值；任何失败只留一条 debug 日志。
  ctx.effect(() => {
    if (typeof ctx.on !== 'function') return () => {}
    const off = ctx.on('tools/result', (exec, result) => {
      handleTodoToolResult(exec, result, {
        sessions: typeof ctx.get === 'function' ? ctx.get('sessions') : undefined,
        workingDirectory: typeof ctx.get === 'function' ? ctx.get('workingDirectory') : undefined,
        todoDir: join(resolvedDshHome, 'termius-mcp', 'todo'),
        trace,
      })
    })
    return () => {
      if (typeof off === 'function') off()
    }
  })

  // ── 4. MCP 服务器：后台引导，就绪后注册 ────────────────────────────────────
  void bootstrapMcpServer({
    ctx,
    log,
    signal: lifetime.signal,
    isDisposed: () => disposed,
    onRegistered: (dispose) => {
      mcpDispose = dispose
    },
    ensureRuntime: pickBootstrap(config),
    mcpManagerWaitMs: pickManagerWaitMs(config),
    dshHome: resolvedDshHome,
    trace,
  })
}

/**
 * server.py `_sanitize_session_tag` 的逐字等价实现。
 *
 * 非法字符逐个换成 '-'，去掉首尾 '-' / '.'，截到 32 个字符后再去一次首尾；
 * 结果为空时返回 null（纯中文、纯分隔符都算算不出 tag）。JS 与 Python 的输出
 * 必须逐字一致，否则 dsh-todo-<tag>.json 的文件名对不上。
 *
 * @param {unknown} value 会话 cwd 的 basename 或调用方传入的 tag
 * @returns {string | null}
 */
export function sanitizeSessionTag(value) {
  if (value === null || value === undefined) return null
  const cleaned = String(value)
    .replace(SESSION_TAG_BAD, '-')
    .replace(/^[-.]+|[-.]+$/g, '')
    .slice(0, SESSION_TAG_MAX)
    .replace(/^[-.]+|[-.]+$/g, '')
  return cleaned === '' ? null : cleaned
}

/**
 * todo_write 的整表输出 → 文件里的 {content,status} 数组。
 *
 * 不做状态白名单：状态映射由 server.py 负责，写方只如实落盘；缺字段时保留空串，
 * server 会按「无法解析」保守处理，绝不让面板显示半截清单。
 *
 * @param {unknown} value result.value.todos
 * @returns {{content: string, status: string}[]}
 */
function normalizeTodoItems(value) {
  if (!Array.isArray(value)) return []
  return value.map(item => ({
    content: typeof item?.content === 'string' ? item.content : String(item?.content ?? ''),
    status: typeof item?.status === 'string' ? item.status : String(item?.status ?? ''),
  }))
}

/**
 * 原子写一份 todo 状态：同目录临时文件 → rename 覆盖目标。
 *
 * 目标已存在时也不会出现半个文件；失败时删掉临时文件并把异常抛给调用方，
 * 由 handleTodoToolResult 统一静默降级。
 *
 * @param {object} options
 * @param {string} options.tag 已归一化的 session tag
 * @param {string} options.cwd 会话 cwd
 * @param {string} options.sessionId 会话 id
 * @param {{content: string, status: string}[]} options.todos 完整清单
 * @param {string} options.todoDir 目标目录
 * @param {number} [options.now] 毫秒 epoch，测试可注入
 * @returns {string} 目标文件路径
 */
export function writeTodoState({ tag, cwd, sessionId, todos, todoDir, now = Date.now() }) {
  mkdirSync(todoDir, { recursive: true })
  const target = join(todoDir, `dsh-todo-${tag}.json`)
  const payload = {
    version: 1,
    tag,
    cwd: String(cwd ?? ''),
    sessionId: String(sessionId ?? ''),
    updatedAt: now,
    todos: Array.isArray(todos) ? todos : [],
  }
  const temp = join(todoDir, `.dsh-todo-${tag}.${process.pid}.${randomUUID()}.tmp`)
  try {
    writeFileSync(temp, JSON.stringify(payload), 'utf8')
    renameSync(temp, target)
  } catch (error) {
    try {
      unlinkSync(temp)
    } catch {
      // 临时文件可能根本没建出来
    }
    throw error
  }
  return target
}

/**
 * tools/result 的旁路处理：只有 todo_write 成功、agent 有活跃 session、且
 * basename(cwd) 能算出 tag 时才写文件。任何异常都只写一条 debug 日志，
 * 绝不抛回 DSH、绝不写 stdout。
 *
 * @param {any} exec 工具执行上下文（name / agent / callId / signal）
 * @param {any} result 工具结果（isError / value）
 * @param {object} [options]
 * @param {{get: (id: string) => unknown}} [options.sessions] DSH 会话服务
 * @param {{get: (session: unknown) => string}} [options.workingDirectory] 会话工作目录服务
 * @param {string} [options.todoDir] 目标目录
 * @param {number} [options.now] 毫秒 epoch，测试可注入
 * @param {(message: string) => void} [options.trace] debug 级诊断日志
 * @returns {{written: boolean, reason?: string, path?: string, tag?: string}}
 */
export function handleTodoToolResult(exec, result, options = {}) {
  const { sessions, workingDirectory, todoDir, now = Date.now(), trace } = options
  try {
    if (!exec || exec.name !== 'todo_write') {
      return { written: false, reason: 'not-todo-write' }
    }
    if (!result || result.isError) {
      return { written: false, reason: 'error' }
    }
    const session = exec.agent?.session
    if (!session) {
      return { written: false, reason: 'session' }
    }
    // 会话登记表由别的插件提供，可能尚未装载；能取到才做一致性校验，
    // 取不到就信任事件自带的 agent.session（同步派发，晚到风险可忽略）。
    if (sessions && typeof sessions.get === 'function'
        && sessions.get(session.id) !== session) {
      return { written: false, reason: 'session' }
    }
    const cwd = resolveSessionCwd(session, workingDirectory)
    const tag = sanitizeSessionTag(basename(String(cwd ?? '')))
    if (!tag) {
      return { written: false, reason: 'tag' }
    }
    const todos = normalizeTodoItems(result.value?.todos)
    const path = writeTodoState({
      tag,
      cwd,
      sessionId: session.id,
      todos,
      todoDir,
      now,
    })
    return { written: true, path, tag }
  } catch (error) {
    try {
      trace?.(`todo 文件写入失败（已静默降级）：${error instanceof Error ? error.message : String(error)}`)
    } catch {
      // 日志失败也不能影响工具执行
    }
    return { written: false, reason: 'write-failed' }
  }
}

/**
 * 取会话的工作目录。`workingDirectory.get(session)` 是 DSH 的权威来源；
 * session 对象本身不保证带 cwd 字段，取不到时返回空串（上层按「无 tag」降级）。
 *
 * @param {{cwd?: unknown, id?: unknown}} session DSH 会话对象
 * @param {{get: (session: unknown) => string}} [workingDirectory] 工作目录服务
 * @returns {string|undefined}
 */
function resolveSessionCwd(session, workingDirectory) {
  if (workingDirectory && typeof workingDirectory.get === 'function') {
    try {
      const resolved = workingDirectory.get(session)
      if (typeof resolved === 'string' && resolved !== '') return resolved
    } catch {
      // 会话未登记到工作目录服务时 get 会抛，退回到 session 自身字段
    }
  }
  const own = session?.cwd
  return typeof own === 'string' && own !== '' ? own : undefined
}

/**
 * 等 `mcpManager` 的上限：只有测试通过 config 注入一个小值，生产环境恒为默认值。
 *
 * @param {{ mcpManagerWaitMs?: unknown }} [config]
 * @returns {number}
 */
function pickManagerWaitMs(config) {
  const candidate = config?.mcpManagerWaitMs
  if (typeof candidate === 'number' && Number.isFinite(candidate) && candidate >= 0) return candidate
  return MCP_MANAGER_WAIT_TIMEOUT_MS
}

/**
 * 常驻约定的位置：放在 `FILE_REFERENCE`（900）之后、第一个工具说明
 * `TOOL_BASH`（1000）之前；用 getSectionOrder 取锚点，避免硬编码随 DSH 版本漂移。
 *
 * @param {{ getSectionOrder?: (name: string) => number }} prompt
 * @returns {number}
 */
function resolvePolicyOrder(prompt) {
  try {
    const toolBash = typeof prompt.getSectionOrder === 'function'
      ? prompt.getSectionOrder('TOOL_BASH')
      : undefined
    if (Number.isFinite(toolBash)) return toolBash - 50
  } catch {
    // 宿主没有该锚点时退回固定值
  }
  return 950
}

/**
 * 引导实现的取值：只在测试里通过 config 注入替身，生产环境恒为真实实现。
 *
 * @param {{ bootstrap?: unknown }} [config]
 * @returns {typeof ensureRuntime}
 */
function pickBootstrap(config) {
  const candidate = config?.bootstrap
  return typeof candidate === 'function' ? candidate : ensureRuntime
}

/**
 * 诊断日志的取值：同样只用于测试注入，生产环境写到 `<dshHome>/logs/termius-mcp.log`。
 *
 * @param {{ trace?: unknown }} [config]
 * @returns {((message: string) => void) | undefined}
 */
function pickTrace(config) {
  const candidate = config?.trace
  return typeof candidate === 'function' ? candidate : undefined
}

/**
 * 准备 Python 运行时并注册 MCP 服务器。
 *
 * `ensureRuntime` 以参数形式注入（默认用真实实现），单元测试可以完全离线地
 * 验证「就绪前不注册、就绪后只注册一次」这条契约。
 *
 * @param {object} options
 * @param {import('@deepseek-ai/cordis').Context} options.ctx
 * @param {(level: 'info' | 'warn' | 'error', message: string, detail?: unknown) => void} options.log
 * @param {AbortSignal} options.signal
 * @param {() => boolean} options.isDisposed
 * @param {(dispose: () => void) => void} options.onRegistered
 * @param {typeof ensureRuntime} [options.ensureRuntime] 引导实现，测试可替换
 * @param {number} [options.mcpManagerWaitMs] 等 mcpManager 的上限，默认 30 秒
 * @returns {Promise<void>}
 */
export async function bootstrapMcpServer(options) {
  const {
    ctx,
    log,
    signal,
    isDisposed,
    onRegistered,
    ensureRuntime: bootstrap = ensureRuntime,
    mcpManagerWaitMs = MCP_MANAGER_WAIT_TIMEOUT_MS,
    dshHome = resolveDshHome(),
    trace: injectedTrace,
  } = options

  const trace = typeof injectedTrace === 'function' ? injectedTrace : createTracer(dshHome)
  trace(`bootstrap 开始 pid=${process.pid} dshHome=${dshHome} dshHomeEnv=${String(process.env.DSH_HOME)}`)

  try {
    const { minMajor, minMinor, dependencies } = parsePep723(readFileSync(SERVER_PY, 'utf8').slice(0, 8_000))
    trace(`PEP 723：python>=${minMajor}.${minMinor} deps=${dependencies.join(',')}`)

    const { python, provisioned } = await bootstrap({
      dshHome,
      dependencies,
      minMajor,
      minMinor,
      signal,
      log: (message) => {
        log('info', message)
        trace(`provision: ${message}`)
      },
    })
    trace(`运行时就绪 provisioned=${String(provisioned)} python=${python}`)
    if (signal.aborted || isDisposed()) {
      trace('引导期间插件已卸载，放弃注册')
      return
    }
    log('info', provisioned ? 'Python 运行时已就绪' : 'Python 运行时已存在，跳过安装')

    const manager = await waitForMcpManager(ctx, { signal, isDisposed, trace, timeoutMs: mcpManagerWaitMs })
    trace(`ctx.get('mcpManager') → ${describeValue(manager)}`)
    if (manager === undefined || manager === null) {
      log('warn', '没有找到 mcpManager 服务，Termius MCP 服务器未注册')
      trace('缺少 mcpManager，未注册')
      return
    }

    if (signal.aborted || isDisposed()) return

    const dispose = manager.register(MCP_SERVER_NAME, {
      transport: 'stdio',
      command: python,
      args: [SERVER_PY],
      env: {
        TERMIUS_CLIENT: 'dsh',
        TERMIUS_TODO_DIR: join(dshHome, 'termius-mcp', 'todo'),
      },
      cwd: PACKAGE_ROOT,
      toolCallTimeoutMs: TOOL_CALL_TIMEOUT_MS,
      startupTimeoutMs: STARTUP_TIMEOUT_MS,
      reconnect: { initialDelayMs: 2_000, maxDelayMs: 60_000, maxAttempts: 20 },
    })
    trace('mcpManager.register() 已返回 disposer')

    if (signal.aborted || isDisposed()) {
      // 引导期间插件已被卸载：立刻撤回，别留下孤儿注册。
      try {
        dispose()
      } catch {
        // 已被管理器回收
      }
      return
    }

    onRegistered(dispose)
    log('info', `已注册 MCP 服务器：${MCP_SERVER_NAME}`)
    trace('已注册 MCP 服务器')
  } catch (error) {
    trace(`失败：${error instanceof Error ? error.stack ?? error.message : String(error)}`)
    if (signal.aborted || isDisposed()) return
    if (error instanceof RuntimeBootstrapError) {
      log('warn', `Termius MCP 未能启动：${error.message}`)
      return
    }
    log('warn', 'Termius MCP 启动过程出现意外错误', error)
  }
}

/**
 * 等 `mcpManager` 服务出现，最多等 `MCP_MANAGER_WAIT_TIMEOUT_MS`。
 *
 * 服务由别的插件提供，装载顺序不由本包决定，所以不能取一次就判定「没有」：
 * 轮询等待，超时才返回 undefined。插件卸载（signal 中止 / isDisposed）时立刻返回。
 *
 * @param {{ get: (name: string) => unknown }} ctx 宿主上下文
 * @param {object} options
 * @param {AbortSignal} options.signal 插件生命周期信号
 * @param {() => boolean} options.isDisposed 插件是否已卸载
 * @param {number} [options.timeoutMs] 等待上限，默认 MCP_MANAGER_WAIT_TIMEOUT_MS
 * @param {(message: string) => void} [options.trace] 诊断日志
 * @returns {Promise<unknown>} 就绪的 mcpManager；超时则为 undefined
 */
export async function waitForMcpManager(ctx, options) {
  const { signal, isDisposed, trace, timeoutMs = MCP_MANAGER_WAIT_TIMEOUT_MS } = options
  const deadline = Date.now() + Math.max(0, timeoutMs)
  let attempt = 0

  while (!signal.aborted && !isDisposed()) {
    const manager = ctx.get('mcpManager')
    if (manager !== undefined && manager !== null) {
      if (attempt > 0) trace?.(`mcpManager 在等待 ${attempt} 次后出现`)
      return manager
    }
    if (Date.now() >= deadline) break
    attempt += 1
    await sleep(MCP_MANAGER_POLL_INTERVAL_MS)
  }

  return undefined
}

/**
 * 轮询间隔的等待；定时器 unref()，别把进程吊着不退出。
 *
 * @param {number} ms 毫秒
 * @returns {Promise<void>}
 */
function sleep(ms) {
  return new Promise((resolve) => {
    const timer = setTimeout(resolve, ms)
    // Node 端 setTimeout 的 unref 是可选能力（浏览器/某些宿主没有）。
    if (typeof timer === 'object' && timer !== null && typeof timer.unref === 'function') timer.unref()
  })
}

/**
 * 一行文本形式的取值描述，用于诊断日志。
 *
 * @param {unknown} value
 * @returns {string}
 */
function describeValue(value) {
  if (value === undefined) return 'undefined'
  if (value === null) return 'null'
  const constructor = /** @type {{ constructor?: { name?: string } }} */ (value).constructor
  const typeName = typeof value === 'object' && constructor?.name !== undefined ? constructor.name : typeof value
  const hasRegister = typeof (/** @type {{ register?: unknown }} */ (value).register) === 'function'
  return `${typeName} register=${String(hasRegister)}`
}

/**
 * 建一个往 `<dshHome>/logs/termius-mcp.log` 追加一行的诊断函数。
 *
 * 宿主的 logger 在部分环境里不可见（GUI 启动时没有终端），用户也拿不到
 * `[termius-mcp]` 这类控制台输出，所以关键步骤同时写一份文件，排障时可直接查看。
 * 任何写盘失败都静默忽略——诊断绝不能反过来把主流程弄挂。
 *
 * @param {string} dshHome
 * @returns {(message: string) => void}
 */
function createTracer(dshHome) {
  const logFile = join(dshHome, 'logs', 'termius-mcp.log')
  try {
    mkdirSync(dirname(logFile), { recursive: true })
  } catch {
    return () => {}
  }
  return (message) => {
    try {
      appendFileSync(logFile, `${new Date().toISOString()} ${message}\n`, 'utf8')
    } catch {
      // 诊断写不进去不影响引导
    }
  }
}

/**
 * DSH 数据根目录：优先 `DSH_HOME`，否则 `~/.dsh`。
 *
 * @returns {string}
 */
function resolveDshHome() {
  const configured = process.env.DSH_HOME
  if (typeof configured === 'string' && configured.trim() !== '') return configured.trim()
  return join(homedir(), '.dsh')
}