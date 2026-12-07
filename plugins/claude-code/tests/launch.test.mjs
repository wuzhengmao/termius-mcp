/**
 * launch.mjs 的 SessionStart 分支测试。
 *
 * 关键契约：约定注入与 Python 运行时准备解耦；--check 无论预热成功还是失败，
 * stdout 都恰好一行合法 JSON 且退出码为 0；正常启动分支 stdout 保持为空，
 * 运行时失败才返回 1。
 */

import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { test } from 'node:test'
import { fileURLToPath } from 'node:url'
import { RuntimeBootstrapError } from '../lib/provision.mjs'
import { runLaunch } from '../scripts/launch.mjs'

const PACKAGE_ROOT = join(dirname(fileURLToPath(import.meta.url)), '..')
const POLICY = readFileSync(join(PACKAGE_ROOT, 'POLICY.md'), 'utf8')

/** 收集 stdout 写入，便于断言「恰好一次」。 */
function captureStdout() {
  const writes = []
  return { writes, write: text => writes.push(text) }
}

// --check 是 SessionStart 钩子：宿主可能把非 0 退出当成错误并丢掉 stdout。
// 所以预热失败也只记日志、返回 0；错误通过 stderr 与 launch.log 暴露。
test('--check 在运行时准备失败时仍恰好注入一次约定，并以 0 退出', async () => {
  const { writes, write } = captureStdout()
  const logs = []
  const exitCode = await runLaunch({
    checkOnly: true,
    log: message => logs.push(message),
    writeStdout: write,
    prepare: async () => {
      throw new RuntimeBootstrapError('离线，装不上依赖')
    },
  })

  assert.equal(writes.length, 1, 'stdout 只能写一次')
  const payload = JSON.parse(writes[0])
  assert.equal(payload.hookSpecificOutput.hookEventName, 'SessionStart')
  assert.equal(payload.hookSpecificOutput.additionalContext, POLICY)
  assert.equal(writes[0].trim().split('\n').length, 1, 'stdout 必须恰好一行')
  assert.equal(exitCode, 0)
  assert.ok(logs.some(line => line.includes('Termius MCP 未能启动')))
})

test('--check 在运行时准备成功时恰好注入一次约定，并以 0 退出', async () => {
  const { writes, write } = captureStdout()
  let prepared = 0
  const exitCode = await runLaunch({
    checkOnly: true,
    log: () => {},
    writeStdout: write,
    prepare: async () => {
      prepared += 1
      return '/fake/python'
    },
  })

  assert.equal(prepared, 1, '预热仍然执行')
  assert.equal(writes.length, 1, 'stdout 只能写一次')
  const payload = JSON.parse(writes[0])
  assert.equal(payload.hookSpecificOutput.additionalContext, POLICY)
  assert.equal(exitCode, 0)
})

test('正常启动分支不写 stdout，且保持 prepare -> start 的顺序', async () => {
  const { writes, write } = captureStdout()
  const events = []
  const exitCode = await runLaunch({
    checkOnly: false,
    log: () => {},
    writeStdout: write,
    prepare: async () => {
      events.push('prepare')
      return '/fake/python'
    },
    start: python => {
      events.push(`start:${python}`)
    },
  })

  assert.deepEqual(events, ['prepare', 'start:/fake/python'])
  assert.equal(writes.length, 0, '正常启动分支 stdout 必须为空')
  assert.equal(exitCode, 0)
})

test('正常启动分支在运行时准备失败时返回 1（MCP 确实起不来）', async () => {
  const { writes, write } = captureStdout()
  const logs = []
  const exitCode = await runLaunch({
    checkOnly: false,
    log: message => logs.push(message),
    writeStdout: write,
    prepare: async () => {
      throw new RuntimeBootstrapError('离线，装不上依赖')
    },
  })

  assert.equal(exitCode, 1)
  assert.equal(writes.length, 0, '正常启动分支 stdout 必须为空')
  assert.ok(logs.some(line => line.includes('Termius MCP 未能启动')))
})