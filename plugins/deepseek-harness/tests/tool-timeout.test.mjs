/**
 * 超时预算契约：MCP 客户端时限、插件侧前台等待上限和余量只能来自
 * limits.json，并且三者的关系必须被代码固定住。
 *
 * limits.json 是版本库里的源文件：仓库根一份，包根一份同步副本；加载器按候选
 * 路径依次查找，某一路径缺失时继续试下一个。
 */

import assert from 'node:assert/strict'
import { existsSync, readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { test } from 'node:test'
import { fileURLToPath } from 'node:url'
import { apply } from '../lib/index.js'
import { LIMIT_CANDIDATES, loadLimits, validateLimits } from '../lib/limits.mjs'

const PACKAGE_ROOT = join(dirname(fileURLToPath(import.meta.url)), '..')
const REPO_ROOT = join(PACKAGE_ROOT, '..', '..')
const LIMITS = JSON.parse(readFileSync(join(PACKAGE_ROOT, 'limits.json'), 'utf8'))
const READY = { python: '/fake/python', venvDir: '/fake/venv', provisioned: false }

/** 记录 register 调用的最小 ctx。 */
function createContext() {
  const mcp = []
  const ctx = {
    logger: { info() {}, warn() {}, error() {}, debug() {} },
    effect(factory) {
      return factory()
    },
    skills: { register() { return () => {} } },
    get(service) {
      if (service !== 'mcpManager') return undefined
      return {
        register(serverName, entry) {
          mcp.push({ serverName, entry })
          return () => {}
        },
      }
    },
  }
  return { ctx, mcp }
}

function flush() {
  return new Promise(resolve => setTimeout(resolve, 0))
}

test('MCP 时限严格大于插件侧最大等待加余量', () => {
  assert.ok(
    LIMITS.mcpToolCallTimeoutMs
      > LIMITS.maxWaitSeconds * 1000 + LIMITS.minTimeoutMarginMs,
    'limits.json 自相矛盾',
  )
  assert.ok(LIMITS.defaultWaitSeconds < LIMITS.maxWaitSeconds, '默认阈值必须小于上限')
  assert.ok(LIMITS.defaultWaitSeconds * 1000 < LIMITS.mcpToolCallTimeoutMs)
})

test('validateLimits 拒绝自相矛盾的配置', () => {
  assert.throws(
    () => validateLimits({
      mcpToolCallTimeoutMs: 160_000,
      maxWaitSeconds: 100,
      minTimeoutMarginMs: 60_000,
    }),
    /自相矛盾/,
  )
  assert.deepEqual(validateLimits(LIMITS), LIMITS)
})

test('包根 limits.json 存在且可解析，并与仓库根源文件一致', () => {
  const packageLimits = join(PACKAGE_ROOT, 'limits.json')
  const repoLimits = join(REPO_ROOT, 'limits.json')
  assert.ok(existsSync(packageLimits), '包根 limits.json 必须随版本库分发')
  assert.ok(existsSync(repoLimits), '仓库根 limits.json 必须进版本库')
  assert.deepEqual(
    JSON.parse(readFileSync(packageLimits, 'utf8')),
    JSON.parse(readFileSync(repoLimits, 'utf8')),
  )
})

test('某一路径缺失时继续试下一个候选', () => {
  const missing = join(PACKAGE_ROOT, 'definitely-no-limits.json')
  const loaded = loadLimits([missing, join(PACKAGE_ROOT, 'limits.json')])
  assert.deepEqual(loaded, LIMITS)
})

test('所有候选都缺失时报出尝试过的每一条路径', () => {
  const first = join(PACKAGE_ROOT, 'missing-a.json')
  const second = join(PACKAGE_ROOT, 'missing-b.json')
  assert.throws(
    () => loadLimits([first, second]),
    error => error.message.includes(first) && error.message.includes(second),
  )
})

test('默认候选顺序覆盖包根、旧 runtime 与开发期仓库根', () => {
  assert.equal(LIMIT_CANDIDATES[0], join(PACKAGE_ROOT, 'limits.json'))
  assert.equal(LIMIT_CANDIDATES[1], join(PACKAGE_ROOT, 'runtime', 'limits.json'))
  assert.equal(LIMIT_CANDIDATES[2], join(REPO_ROOT, 'limits.json'))
})

test('关系在加载时被校验，而不是只写在测试里', () => {
  const indexSource = readFileSync(join(PACKAGE_ROOT, 'lib', 'index.js'), 'utf8')
  const limitsSource = readFileSync(join(PACKAGE_ROOT, 'lib', 'limits.mjs'), 'utf8')
  assert.match(indexSource, /validateLimits\(loadLimits\(\)\)/)
  assert.match(limitsSource, /timeout > waitMs \+ margin/)
  assert.match(limitsSource, /throw new Error\(/)
})

test('注册 MCP 服务器时使用的就是 limits.json 里的时限', async () => {
  const { ctx, mcp } = createContext()
  apply(ctx, { trace: () => {}, bootstrap: async () => READY })
  await flush()
  assert.equal(mcp.length, 1)
  assert.equal(mcp[0].entry.toolCallTimeoutMs, LIMITS.mcpToolCallTimeoutMs)
})