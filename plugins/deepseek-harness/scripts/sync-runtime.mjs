#!/usr/bin/env node
/**
 * 把仓库根的两个运行时文件同步进本包的 runtime/ 目录。
 *
 * 为什么要有副本：pnpm 从 Git 仓库安装子目录时只会打包子目录里的文件，
 * `../../server.py` 在安装后并不存在。副本是必须的，本脚本保证两者不分叉。
 *
 *   node scripts/sync-runtime.mjs            # 覆盖写入 runtime/
 *   node scripts/sync-runtime.mjs --check    # 只校验，不一致时非 0 退出（CI 用）
 *
 * @module dsh-termius-mcp/scripts/sync-runtime
 */

import { copyFileSync, existsSync, readFileSync } from 'node:fs'
import { createHash } from 'node:crypto'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

/** 需要与仓库根保持逐字节一致的文件。 */
const FILES = ['server.py', 'bridge.js']

const PACKAGE_ROOT = join(dirname(fileURLToPath(import.meta.url)), '..')
const REPO_ROOT = join(PACKAGE_ROOT, '..', '..')
const RUNTIME_DIR = join(PACKAGE_ROOT, 'runtime')

const checkOnly = process.argv.includes('--check')

/**
 * 文件的 sha256。
 * @param {string} path
 * @returns {string}
 */
function sha256(path) {
  return createHash('sha256').update(readFileSync(path)).digest('hex')
}

let failed = false

for (const file of FILES) {
  const source = join(REPO_ROOT, file)
  const target = join(RUNTIME_DIR, file)

  if (!existsSync(source)) {
    console.error(`✗ 源文件不存在：${source}`)
    failed = true
    continue
  }

  if (checkOnly) {
    if (!existsSync(target)) {
      console.error(`✗ runtime/${file} 缺失；运行 node scripts/sync-runtime.mjs 生成`)
      failed = true
      continue
    }
    const sourceHash = sha256(source)
    const targetHash = sha256(target)
    if (sourceHash !== targetHash) {
      console.error(`✗ runtime/${file} 与仓库根 ${file} 不一致`)
      console.error(`    ${sourceHash}  ${source}`)
      console.error(`    ${targetHash}  ${target}`)
      failed = true
      continue
    }
    console.log(`✓ runtime/${file} ${sourceHash}`)
    continue
  }

  copyFileSync(source, target)
  console.log(`✓ 已同步 runtime/${file} ${sha256(target)}`)
}

if (failed) process.exitCode = 1