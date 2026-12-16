/**
 * 打包一致性测试：包内副本必须与仓库根的同名文件逐字节一致，
 * 且 bundle 元数据完整。runtime 缺失时先自动同步，再校验一致性。
 */

import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { createHash } from 'node:crypto'
import { existsSync, mkdirSync, readFileSync, rmdirSync, rmSync, writeFileSync } from 'node:fs'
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

/**
 * 让 npm 算出真实的打包清单。--ignore-scripts 保证不跑 prepack：
 * 同步脚本若顺手清掉缓存，会把「files 没排除干净」的问题掩盖掉。
 * @returns {string[]}
 */
function packFileList() {
  const args = ['pack', '--dry-run', '--json', '--ignore-scripts']
  const npmCli = process.env.npm_execpath
  const result = npmCli
    ? spawnSync(process.execPath, [npmCli, ...args], { cwd: PACKAGE_ROOT, encoding: 'utf8' })
    : spawnSync('npm', args, {
        cwd: PACKAGE_ROOT,
        encoding: 'utf8',
        shell: process.platform === 'win32',
      })
  assert.equal(result.status, 0, `npm pack --dry-run 失败：${result.stderr}`)
  const start = result.stdout.indexOf('[')
  const end = result.stdout.lastIndexOf(']')
  assert.ok(start !== -1 && end > start, `npm pack --dry-run 没有输出 JSON：${result.stdout}`)
  return JSON.parse(result.stdout.slice(start, end + 1))[0].files.map(file => file.path)
}

/** @param {string} file */
function isPythonCache(file) {
  return /(^|\/)__pycache__(\/|$)|\.py[co]$/.test(file)
}

// npm 不读 .gitignore，本地跑过 Python 测试后 runtime/__pycache__ 里会躺着 .pyc，
// 而 files 里的 "runtime" 是整目录收录。每次测试都放探针，才能保证排除规则
// 不是碰巧在干净目录上通过。
test('npm pack 产物不含 Python 字节码缓存', () => {
  const pycache = join(PACKAGE_ROOT, 'runtime', '__pycache__')
  const probes = [
    join(pycache, 'pack-probe.cpython-314.pyc'),
    join(pycache, 'pack-probe.txt'),
    join(PACKAGE_ROOT, 'runtime', 'pack-probe.pyc'),
  ]
  mkdirSync(pycache, { recursive: true })
  for (const probe of probes) writeFileSync(probe, 'probe')
  try {
    const files = packFileList()
    const leaked = files.filter(isPythonCache)
    assert.deepEqual(leaked, [], `npm pack 会把 Python 缓存打进产物：\n${leaked.join('\n')}`)
    assert.ok(files.includes('runtime/server.py'), '打包清单里没有 runtime/server.py，pack 可能没跑起来')
  } finally {
    for (const probe of probes) rmSync(probe, { force: true })
    try {
      rmdirSync(pycache)
    } catch {
      // 目录里还有真的 .pyc，留给下一次 Python 运行复用
    }
  }
})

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

test('limits.json 是包根源文件、与仓库根一致，并随 npm 包分发', () => {
  const target = join(PACKAGE_ROOT, 'limits.json')
  assert.ok(existsSync(target), '包根 limits.json 缺失；它必须进版本库并由 sync-runtime 同步')
  assert.equal(
    sha256(target),
    sha256(join(REPO_ROOT, 'limits.json')),
    'limits.json 与仓库根不一致，请运行 npm run sync',
  )
  assert.ok(packFileList().includes('limits.json'), 'npm 包必须包含 limits.json')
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