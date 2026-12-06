/**
 * 打包一致性测试：包内副本必须与仓库根的同名文件逐字节一致，
 * 且 bundle 元数据完整。runtime 缺失时先自动同步，再校验一致性。
 */

import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { createHash } from 'node:crypto'
import { existsSync, readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { test } from 'node:test'
import { fileURLToPath } from 'node:url'

const PACKAGE_ROOT = join(dirname(fileURLToPath(import.meta.url)), '..')
const REPO_ROOT = join(PACKAGE_ROOT, '..', '..')

/** @param {string} path */
function sha256(path) {
  return createHash('sha256').update(readFileSync(path)).digest('hex')
}

/** @param {string} path */
function readJson(path) {
  return JSON.parse(readFileSync(path, 'utf8'))
}

test('runtime 副本与仓库根文件逐字节一致', () => {
  const files = ['server.py', 'bridge.js']
  if (files.some(file => !existsSync(join(PACKAGE_ROOT, 'runtime', file)))) {
    const result = spawnSync(
      process.execPath,
      [join(PACKAGE_ROOT, 'scripts', 'sync-runtime.mjs')],
      { stdio: 'inherit' },
    )
    assert.equal(result.status, 0, 'runtime 缺失，且自动执行 sync-runtime.mjs 失败')
  }
  for (const file of files) {
    assert.equal(
      sha256(join(PACKAGE_ROOT, 'runtime', file)),
      sha256(join(REPO_ROOT, file)),
      `runtime/${file} 与仓库根不一致，请运行 npm run sync`,
    )
  }
})

test('package.json 的文件清单覆盖全部运行所需', () => {
  const pkg = readJson(join(PACKAGE_ROOT, 'package.json'))
  assert.equal(pkg.name, 'dsh-termius-mcp')
  assert.equal(pkg.main, 'lib/index.js')
  assert.equal(pkg.type, 'module')
  for (const required of ['lib', 'runtime', 'scripts', 'SKILL.md', 'cordis.patch.yml']) {
    assert.ok(pkg.files.includes(required), `files 缺少 ${required}`)
  }
  assert.ok(pkg.files.some(entry => entry.startsWith('locale')), 'files 缺少 locale')
  assert.equal(pkg.dsh.manifestVersion, 1)
  assert.equal(pkg.dsh.bundle.patch, './cordis.patch.yml')
})

test('cordis.patch.yml 引用的名字与包名一致', () => {
  const pkg = readJson(join(PACKAGE_ROOT, 'package.json'))
  const patch = readFileSync(join(PACKAGE_ROOT, 'cordis.patch.yml'), 'utf8')
  assert.match(patch, /^-\s*insert:/m)
  assert.ok(patch.includes(`name: ${pkg.name}`), `patch 里的 name 必须是 ${pkg.name}`)
  assert.match(patch, /^\s*- id: termius-mcp$/m)
})

test('入口只有具名导出，没有 export default', () => {
  const source = readFileSync(join(PACKAGE_ROOT, 'lib', 'index.js'), 'utf8')
  assert.ok(!/^\s*export\s+default\b/m.test(source), 'export default 会让 loader 丢掉 name/inject')
  assert.match(source, /export const name/)
  assert.match(source, /export const inject/)
  assert.match(source, /export function apply/)
})

test('locale 文件齐全且能解析', () => {
  for (const locale of ['zh', 'en']) {
    const meta = readJson(join(PACKAGE_ROOT, 'locale', `${locale}.json`)).meta
    assert.ok(meta.title.length > 0)
    assert.ok(meta.description.length > 0)
  }
})