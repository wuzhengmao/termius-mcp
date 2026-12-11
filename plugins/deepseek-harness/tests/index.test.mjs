/**
 * lib/index.js 的装配契约测试。
 *
 * 全部离线：Python 引导用替身，只验证「skill 同步注册 / MCP 就绪后才注册 /
 * 卸载后不再注册 / 失败不抛」这些与宿主交互的边界。
 */

import assert from 'node:assert/strict'
import { test } from 'node:test'
import { RuntimeBootstrapError } from '../lib/provision.mjs'
import { apply, inject, name } from '../lib/index.js'

/** 测试用空诊断日志：不写真实文件。 */
const noopTrace = () => {}

/** 记录调用的假 ctx。 */
function createContext(options = {}) {
  const disposers = []
  const skills = []
  const mcp = []
  const ctx = {
    logger: { info() {}, warn() {}, error() {}, debug() {} },
    effect(factory) {
      const disposer = factory()
      if (typeof disposer === 'function') disposers.push(disposer)
      return disposer
    },
    skills: {
      register(registration) {
        skills.push(registration)
        return () => {
          const index = skills.indexOf(registration)
          if (index >= 0) skills.splice(index, 1)
        }
      },
    },
    get(service) {
      if (service === 'systemPrompt') return options.systemPrompt
      if (service !== 'mcpManager') return undefined
      if (options.noMcpManager === true) return undefined
      return {
        register(serverName, entry) {
          mcp.push({ serverName, entry })
          return () => {
            const index = mcp.findIndex(item => item.serverName === serverName)
            if (index >= 0) mcp.splice(index, 1)
          }
        },
      }
    },
  }
  return {
    ctx,
    skills,
    mcp,
    unload() {
      for (const disposer of disposers.reverse()) disposer()
      disposers.length = 0
    },
  }
}

/** 让已排队的微任务跑完。 */
function flush() {
  return new Promise(resolve => setTimeout(resolve, 0))
}

/** 手动控制 resolve 的 promise。 */
function deferred() {
  /** @type {(value: unknown) => void} */
  let resolve
  /** @type {(reason: unknown) => void} */
  let reject
  const promise = new Promise((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

const READY = { python: '/fake/python', venvDir: '/fake/venv', provisioned: false }

test('元数据：只有具名导出，名字与 inject 固定', () => {
  assert.equal(name, 'dsh-termius-mcp')
  assert.deepEqual(inject, ['skills'])
})

test('apply 同步注册 skill，且不返回任何值', () => {
  const { ctx, skills } = createContext()
  const result = apply(ctx, {
    trace: noopTrace,
    bootstrap: () => new Promise(() => {}) })
  assert.equal(result, undefined)
  assert.equal(skills.length, 1)
  assert.equal(skills[0].name, 'termius-remote-ops')
  assert.ok(skills[0].content.length > 1000)
  assert.equal(typeof skills[0].source, 'string')
})

test('systemPrompt 服务存在时注册常驻约定段，name/order/text 正确', () => {
  const sections = []
  const systemPrompt = {
    getSectionOrder(name) {
      return name === 'TOOL_BASH' ? 1000 : 0
    },
    section(section) {
      sections.push(section)
      return () => {
        const index = sections.indexOf(section)
        if (index >= 0) sections.splice(index, 1)
      }
    },
  }
  const { ctx, skills, unload } = createContext({ systemPrompt })
  apply(ctx, {
    trace: noopTrace,
    bootstrap: () => new Promise(() => {}) })

  assert.equal(sections.length, 1)
  const [section] = sections
  assert.equal(section.name, 'termius-mcp:policy')
  assert.equal(section.order, 950)
  assert.equal(section.interpolate, false)
  assert.match(section.text, /本机命令也走 Termius/)
  assert.match(section.text, /session_tag/)
  assert.match(section.text, /bash/)
  assert.equal(skills.length, 1, 'skill 注册不受 systemPrompt 影响')

  unload()
  assert.equal(sections.length, 0)
})

test('没有 systemPrompt 服务时不抛错，skill 照常注册', () => {
  const { ctx, skills } = createContext()
  assert.doesNotThrow(() => apply(ctx, {
    trace: noopTrace,
    bootstrap: () => new Promise(() => {}) }))
  assert.equal(skills.length, 1)
})

test('引导未完成时不得注册 MCP 服务器', async () => {
  const gate = deferred()
  const { ctx, mcp } = createContext()
  apply(ctx, {
    trace: noopTrace,
    bootstrap: () => gate.promise })
  await flush()
  assert.equal(mcp.length, 0)
})

test('引导完成后注册一次，参数指向包内 runtime 与 venv 解释器', async () => {
  const { ctx, mcp } = createContext()
  apply(ctx, {
    trace: noopTrace,
    bootstrap: async () => READY })
  await flush()
  assert.equal(mcp.length, 1)
  const [{ serverName, entry }] = mcp
  assert.equal(serverName, 'termius')
  assert.equal(entry.transport, 'stdio')
  assert.equal(entry.command, '/fake/python')
  assert.equal(entry.args.length, 1)
  assert.match(entry.args[0], /runtime[\\/]server\.py$/)
  assert.equal(entry.env.TERMIUS_CLIENT, 'dsh')
  assert.equal(entry.toolCallTimeoutMs, 180_000)
  assert.equal(entry.startupTimeoutMs, 120_000)
  assert.deepEqual(entry.reconnect, { initialDelayMs: 2_000, maxDelayMs: 60_000, maxAttempts: 20 })
})

test('删掉 skill 注册后不再有注册项', async () => {
  const { ctx, skills, unload } = createContext()
  apply(ctx, {
    trace: noopTrace,
    bootstrap: async () => READY })
  await flush()
  assert.equal(skills.length, 1)
  unload()
  assert.equal(skills.length, 0)
})

test('卸载后引导完成也不注册 MCP', async () => {
  const gate = deferred()
  const { ctx, mcp, unload } = createContext()
  apply(ctx, {
    trace: noopTrace,
    bootstrap: () => gate.promise })
  await flush()
  unload()
  gate.resolve(READY)
  await flush()
  assert.equal(mcp.length, 0)
})

test('Python 引导失败只降级，不抛异常', async () => {
  const { ctx, mcp, skills } = createContext()
  apply(ctx, {
    trace: noopTrace,
    bootstrap: async () => {
      throw new RuntimeBootstrapError('找不到 Python 3.11+')
    },
  })
  await flush()
  assert.equal(mcp.length, 0)
  assert.equal(skills.length, 1, 'skill 不应受 MCP 引导失败牵连')
})

test('意外异常同样不抛，skill 仍在', async () => {
  const { ctx, mcp, skills } = createContext()
  apply(ctx, {
    trace: noopTrace,
    bootstrap: async () => {
      throw new Error('boom')
    },
  })
  await flush()
  assert.equal(mcp.length, 0)
  assert.equal(skills.length, 1)
})

test('没有 mcpManager 服务时安静跳过', async () => {
  const { ctx, mcp, skills } = createContext({ noMcpManager: true })
  apply(ctx, {
    trace: noopTrace,
    bootstrap: async () => READY,
    mcpManagerWaitMs: 20,
  })
  // 等待上限 20ms + 一个 100ms 轮询间隔，确保超时路径已经走完。
  await new Promise(resolve => setTimeout(resolve, 150))
  assert.equal(mcp.length, 0)
  assert.equal(skills.length, 1, 'skill 不依赖 mcpManager')
})

test('mcpManager 晚于 apply 就绪时仍然注册（装载顺序不由本包决定）', async () => {
  const { ctx, mcp } = createContext()
  const realGet = ctx.get.bind(ctx)
  let ready = false
  ctx.get = service => (service === 'mcpManager' && !ready ? undefined : realGet(service))

  apply(ctx, {
    trace: noopTrace,
    bootstrap: async () => READY,
  })
  await flush()
  assert.equal(mcp.length, 0, '服务还没出现时不注册，也不报错')

  ready = true
  await new Promise(resolve => setTimeout(resolve, 250))
  assert.equal(mcp.length, 1, '服务就绪后自动注册，无需重启 DSH')
  assert.equal(mcp[0].serverName, 'termius')
})