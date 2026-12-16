/**
 * 打包一致性测试：插件清单、MCP 配置、副本与仓库根源文件必须一致。
 * runtime / skills 副本缺失时先自动同步，再校验一致性。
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

test('runtime/server.py 含作业转交与超时预算逻辑', () => {
  const source = readFileSync(join(PACKAGE_ROOT, 'runtime', 'server.py'), 'utf8')
  assert.match(source, /async def job_output\(/)
  assert.match(source, /def _dispatch_job\(/)
  assert.match(source, /def _read_limits\(/)
})

test('skill 副本与仓库 skills/ 源文件逐字节一致', () => {
  const target = join(PACKAGE_ROOT, 'skills', 'termius-remote-ops', 'SKILL.md')
  const source = join(REPO_ROOT, 'skills', 'termius-remote-ops', 'SKILL.md')
  if (!existsSync(target)) {
    const result = spawnSync(
      process.execPath,
      [join(PACKAGE_ROOT, 'scripts', 'sync-runtime.mjs')],
      { stdio: 'inherit' },
    )
    assert.equal(result.status, 0, 'skill 副本缺失，且自动执行 sync-runtime.mjs 失败')
  }
  assert.equal(sha256(target), sha256(source), 'skills/termius-remote-ops/SKILL.md 与源文件不一致')
})

test('policy 副本与仓库 skills/ 源文件逐字节一致', () => {
  const target = join(PACKAGE_ROOT, 'POLICY.md')
  const source = join(REPO_ROOT, 'skills', 'termius-remote-ops', 'POLICY.md')
  if (!existsSync(target)) {
    const result = spawnSync(
      process.execPath,
      [join(PACKAGE_ROOT, 'scripts', 'sync-runtime.mjs')],
      { stdio: 'inherit' },
    )
    assert.equal(result.status, 0, 'policy 副本缺失，且自动执行 sync-runtime.mjs 失败')
  }
  assert.equal(sha256(target), sha256(source), 'POLICY.md 与源文件不一致')
})

test('plugin.json 声明与目录结构一致', () => {
  const manifest = readJson(join(PACKAGE_ROOT, '.claude-plugin', 'plugin.json'))
  assert.equal(manifest.name, 'termius-mcp')
  assert.match(manifest.version, /^\d+\.\d+\.\d+$/)
  assert.ok(manifest.description.length > 0)
  assert.ok(manifest.license, '目录校验要求 LICENSE 文件或 license 字段')
  assert.ok(manifest.skills.includes('./'), 'skills 需要包含 ./ 才会扫描 skills/ 目录')
})

// Claude Code 判定插件版本时只看 .claude-plugin/plugin.json 的 version，
// 不看 marketplace.json 也不看 package.json。这份清单与 package.json 一旦漂移，
// 每次更新都会因为「清单说还是旧版本」而被静默丢弃，用户端始终停在老代码上。
test('插件清单版本与 package.json 同步（Claude Code 按此判定是否需要更新）', () => {
  const pkg = readJson(join(PACKAGE_ROOT, 'package.json'))
  const manifest = readJson(join(PACKAGE_ROOT, '.claude-plugin', 'plugin.json'))
  assert.equal(
    manifest.version,
    pkg.version,
    'plugin.json 的 version 必须等于 package.json 的 version，否则 Claude Code 会把新包当成旧版本丢弃',
  )
})

test('.mcp.json 指向插件内的启动器，且不硬编码绝对路径', () => {
  const config = readJson(join(PACKAGE_ROOT, '.mcp.json'))
  const server = config.mcpServers.termius
  assert.equal(server.type, 'stdio')
  assert.equal(server.command, 'node')
  assert.deepEqual(server.args, ['${CLAUDE_PLUGIN_ROOT}/scripts/launch.mjs'])
  assert.equal(server.env.PYTHONUNBUFFERED, '1')
  assert.ok(!JSON.stringify(server).includes('D:\\'), 'MCP 配置不能写死本机路径')
})

test('启动器引用的 runtime/server.py 存在且 PE P723 头可解析', () => {
  const serverPy = join(PACKAGE_ROOT, 'runtime', 'server.py')
  assert.ok(existsSync(serverPy), 'runtime/server.py 缺失，请运行 npm run sync')
  const header = readFileSync(serverPy, 'utf8').slice(0, 8_000)
  assert.match(header, /requires-python\s*=\s*">=3\.11"/)
  assert.match(header, /dependencies\s*=\s*\[/)
})

test('package.json 是可通过 npm 发布的插件包', () => {
  const pkg = readJson(join(PACKAGE_ROOT, 'package.json'))
  assert.equal(pkg.name, 'cc-termius-mcp')
  assert.match(pkg.version, /^\d+\.\d+\.\d+$/)
  assert.equal(pkg.private, undefined, 'private 会阻止 npm publish')
  for (const required of ['.claude-plugin', '.mcp.json', 'hooks', 'skills', 'lib', 'scripts', 'runtime']) {
    assert.ok(pkg.files.includes(required), `files 缺少 ${required}`)
  }
  assert.equal(pkg.repository.directory, 'plugins/claude-code')
  assert.equal(pkg.publishConfig.registry, 'https://registry.npmjs.org/')
})

test('marketplace 从 npm 安装，包名与版本和 package.json 一致', () => {
  const pkg = readJson(join(PACKAGE_ROOT, 'package.json'))
  const marketplace = readJson(join(REPO_ROOT, '.claude-plugin', 'marketplace.json'))
  const entry = marketplace.plugins.find(plugin => plugin.name === 'termius-mcp')
  assert.ok(entry, 'marketplace 里没有 termius-mcp 条目')
  assert.deepEqual(entry.source, {
    source: 'npm',
    package: pkg.name,
    version: pkg.version,
  })
  assert.equal(entry.version, pkg.version, 'marketplace 版本必须与 package.json 同步')
})

test('README 与 LICENSE 存在（插件目录校验要求）', () => {
  assert.ok(existsSync(join(PACKAGE_ROOT, 'README.md')), '缺少 README.md')
  assert.ok(existsSync(join(PACKAGE_ROOT, 'LICENSE')), '缺少 LICENSE')
})