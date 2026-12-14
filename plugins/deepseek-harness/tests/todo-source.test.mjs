/**
 * D2：DSH todo 同源（插件写文件那一半）。
 *
 * 覆盖 §3.2 的 JS/Python tag 一致性表、§3.4 的四种写入条件、原子写与写失败
 * 静默降级，以及 apply 对 tools/result 的接线和 spawn 时的 TERMIUS_TODO_DIR。
 */

import assert from 'node:assert/strict'
import { mkdtempSync, readFileSync, readdirSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { test } from 'node:test'
import {
  apply,
  bootstrapMcpServer,
  handleTodoToolResult,
  sanitizeSessionTag,
  writeTodoState,
} from '../lib/index.js'

const noop = () => {}

function tempDir() {
  return mkdtempSync(join(tmpdir(), 'dsh-todo-'))
}

function session(cwd = '/git/termius-mcp', id = 'session-test') {
  return { id, cwd }
}

function sessionsFor(s) {
  return { get(id) { return id === s.id ? s : undefined } }
}

function workDirService(resolve) {
  return { get: resolve }
}

function execFor(s, name = 'todo_write') {
  return { name, agent: { session: s }, callId: 'call-1' }
}

function resultFor(todos, isError = false) {
  return { isError, value: { todos } }
}

const TODOS = [
  { content: '已完成甲', status: 'completed' },
  { content: '进行中乙', status: 'in_progress' },
  { content: '待办丙', status: 'pending' },
]

// ---- §3.2 tag 归一化：期望值取自 Python _sanitize_session_tag 的实际输出 ----

const TAG_CASES = [
  ['default-workspace', 'default-workspace'],
  ['termius-mcp', 'termius-mcp'],
  ['a b', 'a-b'],
  ['../../etc', 'etc'],
  ['视觉需求', null],
  ['a'.repeat(100), 'a'.repeat(32)],
  ['---...', null],
  ['..', null],
  ['.hidden', 'hidden'],
  ['a/b\\c', 'a-b-c'],
]

test('tag 归一化与 server.py 逐字一致', () => {
  for (const [raw, expected] of TAG_CASES) {
    assert.equal(sanitizeSessionTag(raw), expected, raw)
  }
})

// ---- §3.4 四种写入条件 ------------------------------------------------------

test('todo_write 成功且 session 活跃时写入完整清单', () => {
  const dir = tempDir()
  try {
    const s = session()
    const out = handleTodoToolResult(execFor(s), resultFor(TODOS), {
      sessions: sessionsFor(s), todoDir: dir, now: 1_800_000_000_000,
    })

    assert.equal(out.written, true)
    assert.equal(out.tag, 'termius-mcp')
    const saved = JSON.parse(readFileSync(out.path, 'utf8'))
    assert.deepEqual(saved, {
      version: 1,
      tag: 'termius-mcp',
      cwd: '/git/termius-mcp',
      sessionId: 'session-test',
      updatedAt: 1_800_000_000_000,
      todos: TODOS,
    })
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})

test('isError=true 不写文件', () => {
  const dir = tempDir()
  try {
    const s = session()
    const out = handleTodoToolResult(execFor(s), resultFor(TODOS, true), {
      sessions: sessionsFor(s), todoDir: dir,
    })
    assert.equal(out.written, false)
    assert.deepEqual(readdirSync(dir), [])
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})

test('非 todo_write 不写文件', () => {
  const dir = tempDir()
  try {
    const s = session()
    const out = handleTodoToolResult(execFor(s, 'bash'), resultFor(TODOS), {
      sessions: sessionsFor(s), todoDir: dir,
    })
    assert.equal(out.written, false)
    assert.equal(out.reason, 'not-todo-write')
    assert.deepEqual(readdirSync(dir), [])
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})

test('算不出 tag 时不写文件', () => {
  const dir = tempDir()
  try {
    const s = session('/视觉需求')
    const out = handleTodoToolResult(execFor(s), resultFor(TODOS), {
      sessions: sessionsFor(s), todoDir: dir,
    })
    assert.equal(out.written, false)
    assert.equal(out.reason, 'tag')
    assert.deepEqual(readdirSync(dir), [])
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})

test('session 已不活跃时不写文件', () => {
  const dir = tempDir()
  try {
    const s = session()
    const other = { ...s }
    const out = handleTodoToolResult(execFor(s), resultFor(TODOS), {
      sessions: { get() { return other } }, todoDir: dir,
    })
    assert.equal(out.written, false)
    assert.equal(out.reason, 'session')
    assert.deepEqual(readdirSync(dir), [])
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})

// ---- 会话工作目录来源：真机回归（session 自身没有 cwd 字段） ----------------

test('session 没有 cwd 时由 workingDirectory.get 提供目录并写文件', () => {
  const dir = tempDir()
  try {
    // 真机上的 DSH session 只有 log / header / derived 等字段，没有 cwd
    const s = { id: 'session-test' }
    const out = handleTodoToolResult(execFor(s), resultFor(TODOS), {
      sessions: sessionsFor(s),
      workingDirectory: workDirService(() => '/git/termius-mcp'),
      todoDir: dir,
      now: 1_800_000_000_000,
    })

    assert.equal(out.written, true)
    assert.equal(out.tag, 'termius-mcp')
    assert.equal(out.path, join(dir, 'dsh-todo-termius-mcp.json'))
    const saved = JSON.parse(readFileSync(out.path, 'utf8'))
    assert.equal(saved.tag, 'termius-mcp')
    assert.equal(saved.cwd, '/git/termius-mcp')
    assert.deepEqual(saved.todos, TODOS)
    assert.deepEqual(readdirSync(dir), ['dsh-todo-termius-mcp.json'])
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})

test('workingDirectory.get 抛错时退回 session.cwd', () => {
  const dir = tempDir()
  try {
    const s = { id: 'session-test', cwd: '/git/fallback-workspace' }
    const out = handleTodoToolResult(execFor(s), resultFor(TODOS), {
      sessions: sessionsFor(s),
      workingDirectory: workDirService(() => {
        throw new Error('session 未登记到工作目录服务')
      }),
      todoDir: dir,
    })

    assert.equal(out.written, true)
    assert.equal(out.tag, 'fallback-workspace')
    assert.equal(out.path, join(dir, 'dsh-todo-fallback-workspace.json'))
    const saved = JSON.parse(readFileSync(out.path, 'utf8'))
    assert.equal(saved.cwd, '/git/fallback-workspace')
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})

test('workingDirectory 与 session 都取不到目录时按无 tag 降级', () => {
  const dir = tempDir()
  try {
    for (const workingDirectory of [
      workDirService(() => { throw new Error('session 未登记') }),
      workDirService(() => undefined),
      undefined,
    ]) {
      const s = { id: 'session-test' }
      const out = handleTodoToolResult(execFor(s), resultFor(TODOS), {
        sessions: sessionsFor(s), workingDirectory, todoDir: dir,
      })
      assert.deepEqual(out, { written: false, reason: 'tag' })
    }
    assert.deepEqual(readdirSync(dir), [])
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})

test('workingDirectory.get 返回空串时退回 session.cwd', () => {
  const dir = tempDir()
  try {
    const s = { id: 'session-test', cwd: '/git/empty-fallback' }
    const out = handleTodoToolResult(execFor(s), resultFor(TODOS), {
      sessions: sessionsFor(s),
      workingDirectory: workDirService(() => ''),
      todoDir: dir,
    })

    assert.equal(out.written, true)
    assert.equal(out.tag, 'empty-fallback')
    assert.equal(out.path, join(dir, 'dsh-todo-empty-fallback.json'))
    const saved = JSON.parse(readFileSync(out.path, 'utf8'))
    assert.equal(saved.cwd, '/git/empty-fallback')
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})

// ---- 原子写与写失败静默 -----------------------------------------------------

test('原子写覆盖已存在的目标且不留下临时文件', () => {
  const dir = tempDir()
  try {
    const target = join(dir, 'dsh-todo-termius-mcp.json')
    writeFileSync(target, 'old', 'utf8')
    writeTodoState({
      tag: 'termius-mcp', cwd: '/git/termius-mcp', sessionId: 's',
      todos: TODOS, todoDir: dir, now: 123,
    })
    const saved = JSON.parse(readFileSync(target, 'utf8'))
    assert.deepEqual(saved.todos, TODOS)
    assert.deepEqual(readdirSync(dir), ['dsh-todo-termius-mcp.json'])
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})

test('写失败只留 debug 日志，不抛错', () => {
  const dir = tempDir()
  try {
    const blocked = join(dir, 'not-a-directory')
    writeFileSync(blocked, 'x', 'utf8')
    const messages = []
    const s = session()
    const out = handleTodoToolResult(execFor(s), resultFor(TODOS), {
      sessions: sessionsFor(s), todoDir: blocked,
      trace: (message) => messages.push(message),
    })
    assert.equal(out.written, false)
    assert.equal(out.reason, 'write-failed')
    assert.equal(messages.length, 1)
    assert.match(messages[0], /todo 文件写入失败/)
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})

// ---- apply 接线与 spawn env -------------------------------------------------

test('apply 通过 ctx.get 取服务注册 tools/result 监听，卸载时移除', () => {
  const dir = tempDir()
  const listeners = new Map()
  const disposers = []
  // 真机 session 没有 cwd 字段，目录只能由 workingDirectory 服务提供
  const s = { id: 'session-test' }
  const requested = []
  const services = new Map([
    ['sessions', sessionsFor(s)],
    ['workingDirectory', workDirService(() => '/git/service-workspace')],
  ])
  const ctx = {
    logger: { info() {}, warn() {}, error() {}, debug() {} },
    effect(factory) {
      const dispose = factory()
      if (typeof dispose === 'function') disposers.push(dispose)
      return dispose
    },
    skills: { register() { return () => {} } },
    get(service) {
      requested.push(service)
      return services.get(service)
    },
    // 回归点：cordis 的 Context 直接读属性会抛，apply 只能走 ctx.get
    get sessions() {
      throw new Error('cannot get property "sessions" without inject')
    },
    get workingDirectory() {
      throw new Error('cannot get property "workingDirectory" without inject')
    },
    on(event, handler) {
      listeners.set(event, handler)
      return () => listeners.delete(event)
    },
  }
  try {
    apply(ctx, { trace: noop, dshHome: dir,
                 bootstrap: () => new Promise(() => {}) })
    const handler = listeners.get('tools/result')
    assert.equal(typeof handler, 'function')

    handler(execFor(s), resultFor(TODOS))
    assert.ok(requested.includes('sessions'))
    assert.ok(requested.includes('workingDirectory'))
    const saved = JSON.parse(readFileSync(
      join(dir, 'termius-mcp', 'todo', 'dsh-todo-service-workspace.json'), 'utf8'))
    assert.equal(saved.cwd, '/git/service-workspace')
    assert.deepEqual(saved.todos, TODOS)

    for (const dispose of disposers.reverse()) dispose()
    assert.equal(listeners.has('tools/result'), false)
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})

test('spawn MCP server 时设置 TERMIUS_TODO_DIR', async () => {
  const dir = tempDir()
  const registered = []
  const ctx = {
    logger: { info() {}, warn() {}, error() {}, debug() {} },
    get(service) {
      if (service !== 'mcpManager') return undefined
      return {
        register(serverName, entry) {
          registered.push({ serverName, entry })
          return () => {}
        },
      }
    },
  }
  try {
    await bootstrapMcpServer({
      ctx,
      log: noop,
      signal: new AbortController().signal,
      isDisposed: () => false,
      onRegistered: noop,
      ensureRuntime: async () => ({ python: '/fake/python', venvDir: '/fake/venv',
                                    provisioned: false }),
      dshHome: dir,
      trace: noop,
    })
    assert.equal(registered.length, 1)
    assert.equal(registered[0].entry.env.TERMIUS_CLIENT, 'dsh')
    assert.equal(registered[0].entry.env.TERMIUS_TODO_DIR,
                 join(dir, 'termius-mcp', 'todo'))
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})