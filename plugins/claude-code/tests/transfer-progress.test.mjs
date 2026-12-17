/**
 * bridge.js 的上传进度计数：pipeLocalToSftp 只在本地读流上累计字节，transferStat
 * 是纯变量读取，不向 SFTP 发请求。计数按传输键隔离，同一 tab 上的并发上传不串台；
 * 不传键时沿用 tab id（旧行为）。
 */

import assert from 'node:assert/strict'
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { tmpdir } from 'node:os'
import { dirname, join } from 'node:path'
import { test } from 'node:test'
import { fileURLToPath } from 'node:url'
import vm from 'node:vm'

const PACKAGE_ROOT = join(dirname(fileURLToPath(import.meta.url)), '..')
const BRIDGE = join(PACKAGE_ROOT, 'runtime', 'bridge.js')
const nodeRequire = createRequire(import.meta.url)

/**
 * 载入 bridge.js 的 IIFE。探针钩子只在测试里插入：脚本本身只安装 window.__kc，
 * 内部的 pipeLocalToSftp/xferStats/xferSlot 在闭包里，测试需要借这个钩子拿到它们。
 * @returns {Record<string, any>}
 */
function loadBridge() {
  const source = readFileSync(BRIDGE, 'utf8')
  const probe = '  window.__probe = { pipeLocalToSftp, xferStats, xferSlot };\n'
    + '  window.__kc = {'
  const patched = source.replace('  window.__kc = {', probe)
  assert.notEqual(patched, source, 'bridge.js 里找不到 window.__kc 的定义')
  const window = {}
  const context = vm.createContext({ window, require: nodeRequire, setTimeout, clearTimeout })
  vm.runInContext(patched, context)
  return window
}

/** 真 fs 写流：计数不能影响写入内容。 */
function fileConn() {
  return {
    createWriteStream: (path, opts) => nodeRequire('node:fs').createWriteStream(path, opts),
  }
}

test('pipeLocalToSftp 累计已写字节，且写入的字节一个不少', async () => {
  const window = loadBridge()
  const { pipeLocalToSftp } = window.__probe
  const dir = mkdtempSync(join(tmpdir(), 'bridge-xfer-'))
  try {
    const local = join(dir, 'local.bin')
    const remote = join(dir, 'remote.bin')
    const payload = Buffer.alloc(256 * 1024, 7)
    writeFileSync(local, payload)
    const stats = { bytes: 0, done: false, error: null }
    await pipeLocalToSftp(fileConn(), local, remote, null, stats)
    assert.equal(stats.bytes, payload.length, '计数必须等于实际读出的字节数')
    assert.equal(stats.done, true)
    assert.deepEqual(readFileSync(remote), payload, '计数不能影响写入内容')
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})

test('transferStat 是纯变量读取：未知 tab 返回 null，已登记则返回计数', () => {
  const window = loadBridge()
  assert.equal(window.__kc.transferStat('missing-tab'), null)
  window.__probe.xferStats.set('tab-1', { bytes: 1234, done: false, error: null, at: Date.now() })
  const stat = window.__kc.transferStat('tab-1')
  assert.equal(stat.bytes, 1234)
  assert.equal(stat.done, false)
})

test('xferSlot：给了传输键用键，没给沿用 tab id', () => {
  const window = loadBridge()
  const slot = window.__probe.xferSlot
  assert.equal(slot('tab-1', 'job-a'), 'job-a')
  assert.equal(slot('tab-1', null), 'tab-1')
  assert.equal(slot('tab-1', undefined), 'tab-1')
})

test('同一 tab 上两笔交错上传各读各的计数，不串台', async () => {
  const window = loadBridge()
  const { pipeLocalToSftp, xferStats, xferSlot } = window.__probe
  const dir = mkdtempSync(join(tmpdir(), 'bridge-xfer-'))
  try {
    const sizes = [200 * 1024, 400 * 1024]
    const stats = sizes.map(() => ({ bytes: 0, done: false, error: null, at: Date.now() }))
    xferStats.set(xferSlot('tab-1', 'job-a'), stats[0])
    xferStats.set(xferSlot('tab-1', 'job-b'), stats[1])
    const files = sizes.map((n, i) => {
      const local = join(dir, `local-${i}.bin`)
      writeFileSync(local, Buffer.alloc(n, i + 1))
      return local
    })
    const conn = fileConn()
    await Promise.all([
      pipeLocalToSftp(conn, files[0], join(dir, 'out-0.bin'), null, stats[0]),
      pipeLocalToSftp(conn, files[1], join(dir, 'out-1.bin'), null, stats[1]),
    ])
    const a = window.__kc.transferStat('tab-1', 'job-a')
    const b = window.__kc.transferStat('tab-1', 'job-b')
    assert.equal(a.bytes, sizes[0], 'job-a 只能读到自己那笔的字节数')
    assert.equal(b.bytes, sizes[1], 'job-b 只能读到自己那笔的字节数')
    assert.equal(window.__kc.transferStat('tab-1'), null,
      '有键控条目时 tab 槽不存在，不能把别人的计数当成自己的')
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})

test('不传键时沿用 tab id，旧调用方行为不变', async () => {
  const window = loadBridge()
  const { pipeLocalToSftp, xferStats } = window.__probe
  const dir = mkdtempSync(join(tmpdir(), 'bridge-xfer-'))
  try {
    const local = join(dir, 'local.bin')
    const payload = Buffer.alloc(64 * 1024, 3)
    writeFileSync(local, payload)
    const stats = { bytes: 0, done: false, error: null, at: Date.now() }
    xferStats.set('tab-2', stats)          // 旧 sftpPut 的写法：键就是 tab id
    await pipeLocalToSftp(fileConn(), local, join(dir, 'out.bin'), null, stats)
    assert.equal(window.__kc.transferStat('tab-2').bytes, payload.length)
    assert.equal(window.__kc.transferStat('tab-2', null).bytes, payload.length)
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})