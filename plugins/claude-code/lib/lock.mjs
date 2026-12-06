/**
 * 跨进程安装锁。
 *
 * 两个地方会同时想准备运行时：
 *   - SessionStart hook（`launch.mjs --check`）
 *   - Claude Code 拉起的 MCP 启动器（`launch.mjs`）
 *
 * pip 并发写同一个 venv 会互相破坏，所以用 `mkdir` 的原子性做互斥。
 *
 * 锁主可能被 MCP 启动超时杀掉（见 README「运行时引导」），因此锁目录里记
 * `owner.json`；等待者发现持有者进程已不存在时立即清理接手，而不是干等
 * mtime 过期。`staleMs` 只作为兜底（owner 信息缺失、pid 被复用等）。
 *
 * @module termius-mcp-plugin/lock
 */

import { mkdirSync, readFileSync, rmSync, statSync, writeFileSync } from 'node:fs'
import { dirname, join } from 'node:path'

import { RuntimeBootstrapError } from './provision.mjs'

/** @param {number} ms */
const sleep = (ms) => new Promise(resolve => setTimeout(resolve, ms))

/**
 * 进程是否还活着：signal 0 只做存在性探测。
 *
 * @param {number} pid
 * @param {(pid: number, signal: number) => boolean} kill
 * @returns {boolean}
 */
function processAlive(pid, kill) {
  if (!Number.isInteger(pid) || pid <= 0) return false
  try {
    kill(pid, 0)
    return true
  } catch (error) {
    // Windows 上探测某些系统进程会得到 EPERM：进程存在，只是无权操作。
    return error?.code === 'EPERM'
  }
}

/**
 * 读锁主信息；文件缺失或损坏时返回 null。
 *
 * @param {string} lockDir
 * @param {(path: string, encoding: 'utf8') => string} readFile
 * @returns {{ pid?: number } | null}
 */
function readOwner(lockDir, readFile) {
  try {
    const parsed = JSON.parse(readFile(join(lockDir, 'owner.json'), 'utf8'))
    return typeof parsed === 'object' && parsed !== null ? parsed : null
  } catch {
    return null
  }
}

/**
 * 在锁内执行 `fn`；锁被占用时轮询等待，直到对方完成或超时。
 *
 * @template T
 * @param {string} dataHome 客户端数据根目录
 * @param {() => Promise<T>} fn 需要独占执行的工作
 * @param {object} [options]
 * @param {number} [options.timeoutMs] 最长等待时间
 * @param {number} [options.staleMs] 无 owner 信息时，超过多久的锁视为陈旧
 * @param {number} [options.pollMs] 轮询间隔
 * @param {(message: string) => void} [options.log] 进度回调
 * @param {typeof statSync} [options.stat] 测试注入
 * @param {typeof mkdirSync} [options.mkdir] 测试注入
 * @param {typeof rmSync} [options.rm] 测试注入
 * @param {typeof readFileSync} [options.readFile] 测试注入
 * @param {typeof writeFileSync} [options.writeFile] 测试注入
 * @param {(pid: number, signal: number) => boolean} [options.kill] 测试注入
 * @param {() => number} [options.now] 测试注入
 * @returns {Promise<T>}
 */
export async function withProvisionLock(dataHome, fn, options = {}) {
  const {
    timeoutMs = 15 * 60_000,
    staleMs = 10 * 60_000,
    pollMs = 500,
    log = () => {},
    stat = statSync,
    mkdir = mkdirSync,
    rm = rmSync,
    readFile = readFileSync,
    writeFile = writeFileSync,
    kill = process.kill,
    now = Date.now,
  } = options

  const lockDir = join(dataHome, 'termius-mcp', '.install.lock')
  mkdir(dirname(lockDir), { recursive: true })

  const startedAt = now()
  let announced = false

  for (;;) {
    try {
      mkdir(lockDir)
    } catch (error) {
      if (error.code !== 'EEXIST') throw error

      const owner = readOwner(lockDir, readFile)
      if (owner !== null && owner.pid !== undefined && !processAlive(owner.pid, kill)) {
        log(`上一位安装者（pid ${owner.pid}）已退出，接管安装锁`)
        try {
          rm(lockDir, { recursive: true, force: true })
        } catch {
          // 另一个等待者抢先清理了
        }
        continue
      }

      let age = 0
      try {
        age = now() - stat(lockDir).mtimeMs
      } catch {
        continue // 锁刚好被释放
      }
      if (age > staleMs) {
        log(`清理陈旧的安装锁（已存在 ${Math.round(age / 1000)} 秒）`)
        try {
          rm(lockDir, { recursive: true, force: true })
        } catch {
          // 另一个等待者抢先清理了
        }
        continue
      }
      if (now() - startedAt > timeoutMs) {
        throw new RuntimeBootstrapError(
          `等待另一个进程准备 Python 运行时超时（${Math.round(timeoutMs / 1000)} 秒）；`
          + `若确认没有安装在进行，删除 ${lockDir} 后重试`,
        )
      }
      if (!announced) {
        log('另一个进程正在准备运行时，等待它完成…')
        announced = true
      }
      await sleep(pollMs)
      continue
    }

    try {
      writeFile(join(lockDir, 'owner.json'), JSON.stringify({ pid: process.pid, startedAt: new Date().toISOString() }), 'utf8')
      return await fn()
    } finally {
      try {
        rm(lockDir, { recursive: true, force: true })
      } catch {
        // 清理失败只会让下一次等待按陈旧锁处理
      }
    }
  }
}