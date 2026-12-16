#!/usr/bin/env node
/**
 * 把仓库根的运行时文件与技能说明同步进本插件。
 *
 * 为什么要有副本：Claude Code 插件从 marketplace 安装时只会拿到插件目录本身，
 * `../../server.py` 在安装后并不存在；SKILL.md 也必须随插件分发。
 * 副本是必须的，本脚本保证副本与源文件不分叉。
 *
 *   node scripts/sync-runtime.mjs            # 覆盖写入 runtime/ 与 skills/
 *   node scripts/sync-runtime.mjs --check    # 只校验，不一致时非 0 退出（CI 用）
 *
 * @module termius-mcp-plugin/scripts/sync-runtime
 */

import { copyFileSync, existsSync, mkdirSync, readFileSync } from 'node:fs'
import { createHash } from 'node:crypto'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

/** 需要与源文件逐字节一致的映射：仓库相对路径 → 插件内相对路径。 */
const FILES = [
  { source: 'server.py', target: 'runtime/server.py' },
  { source: 'bridge.js', target: 'runtime/bridge.js' },
  { source: 'limits.json', target: 'limits.json' },
  { source: 'skills/termius-remote-ops/SKILL.md', target: 'skills/termius-remote-ops/SKILL.md' },
  { source: 'skills/termius-remote-ops/POLICY.md', target: 'POLICY.md' },
]

const PACKAGE_ROOT = join(dirname(fileURLToPath(import.meta.url)), '..')
const REPO_ROOT = join(PACKAGE_ROOT, '..', '..')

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

for (const { source: sourceFile, target: targetFile } of FILES) {
  const source = join(REPO_ROOT, sourceFile)
  const target = join(PACKAGE_ROOT, targetFile)

  if (!existsSync(source)) {
    console.error(`✗ 源文件不存在：${source}`)
    failed = true
    continue
  }

  if (checkOnly) {
    if (!existsSync(target)) {
      console.error(`✗ ${targetFile} 缺失；运行 node scripts/sync-runtime.mjs 生成`)
      failed = true
      continue
    }
    const sourceHash = sha256(source)
    const targetHash = sha256(target)
    if (sourceHash !== targetHash) {
      console.error(`✗ ${targetFile} 与源文件 ${sourceFile} 不一致`)
      console.error(`    ${sourceHash}  ${source}`)
      console.error(`    ${targetHash}  ${target}`)
      failed = true
      continue
    }
    console.log(`✓ ${targetFile} ${sourceHash}`)
    continue
  }

  mkdirSync(dirname(target), { recursive: true })
  copyFileSync(source, target)
  console.log(`✓ 已同步 ${targetFile} ${sha256(target)}`)
}

if (failed) process.exitCode = 1