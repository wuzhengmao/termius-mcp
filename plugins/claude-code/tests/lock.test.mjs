/**
 * 安装锁的测试：用真实临时目录，不碰网络、不建 venv。
 */

import assert from 'node:assert/strict'
import { existsSync, mkdirSync, mkdtempSync, rmSync, utimesSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { test } from 'node:test'

import { withProvisionLock } from '../lib/lock.mjs'

/** 建一个一次性数据根目录。 */
function tempHome() {
  return mkdtempSync(join(tmpdir(), 'termius-lock-'))
}

test('锁内执行后释放，不留下锁目录', async () => {
  const home = tempHome()
  try {
    let ran = false
    const result = await withProvisionLock(home, async () => {
      ran = true
      return 42
    })
    assert.equal(result, 42)
    assert.ok(ran)
    assert.ok(!existsSync(join(home, 'termius-mcp', '.install.lock')))
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('并发调用被串行化，最多一个在锁内', async () => {
  const home = tempHome()
  try {
    let inside = 0
    let peak = 0
    const events = []
    const work = async (id) => {
      inside += 1
      peak = Math.max(peak, inside)
      events.push(`start${id}`)
      await new Promise(resolve => setTimeout(resolve, 80))
      events.push(`end${id}`)
      inside -= 1
    }
    await Promise.all([
      withProvisionLock(home, () => work(1), { pollMs: 10 }),
      withProvisionLock(home, () => work(2), { pollMs: 10 }),
    ])
    assert.equal(peak, 1)
    assert.deepEqual(events, ['start1', 'end1', 'start2', 'end2'])
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('陈旧锁会被清理而不是永远等待', async () => {
  const home = tempHome()
  try {
    const lockDir = join(home, 'termius-mcp', '.install.lock')
    mkdirSync(lockDir, { recursive: true })
    const old = new Date(Date.now() - 60_000)
    utimesSync(lockDir, old, old)

    let ran = false
    await withProvisionLock(home, async () => {
      ran = true
    }, { staleMs: 1_000, pollMs: 10 })
    assert.ok(ran)
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('持有者进程已退出时立即接管，不等 mtime 过期', async () => {
  const home = tempHome()
  try {
    const lockDir = join(home, 'termius-mcp', '.install.lock')
    mkdirSync(lockDir, { recursive: true })
    writeFileSync(
      join(lockDir, 'owner.json'),
      JSON.stringify({ pid: 424242, startedAt: new Date().toISOString() }),
      'utf8',
    )

    const startedAt = Date.now()
    const result = await withProvisionLock(home, async () => 'taken-over', {
      pollMs: 10,
      staleMs: 10 * 60_000,
      kill: () => {
        throw Object.assign(new Error('gone'), { code: 'ESRCH' })
      },
    })
    assert.equal(result, 'taken-over')
    assert.ok(Date.now() - startedAt < 1_000, '死锁应被立即接管')
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('持有者进程仍在时继续等待，不误抢', async () => {
  const home = tempHome()
  try {
    const lockDir = join(home, 'termius-mcp', '.install.lock')
    mkdirSync(lockDir, { recursive: true })
    writeFileSync(
      join(lockDir, 'owner.json'),
      JSON.stringify({ pid: 424242, startedAt: new Date().toISOString() }),
      'utf8',
    )

    await assert.rejects(
      withProvisionLock(home, async () => {}, {
        timeoutMs: 50,
        staleMs: 10 * 60_000,
        pollMs: 10,
        kill: () => true,
      }),
      /等待另一个进程准备 Python 运行时超时/,
    )
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('占用锁不放时等待超时，错误里说明怎么办', async () => {
  const home = tempHome()
  try {
    const lockDir = join(home, 'termius-mcp', '.install.lock')
    mkdirSync(lockDir, { recursive: true })
    await assert.rejects(
      withProvisionLock(home, async () => {}, { timeoutMs: 50, staleMs: 60_000, pollMs: 10 }),
      (error) => {
        assert.match(error.message, /等待另一个进程准备 Python 运行时超时/)
        assert.ok(error.message.includes(lockDir))
        return true
      },
    )
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})