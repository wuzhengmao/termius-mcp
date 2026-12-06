/**
 * provision.mjs 的单元测试：全部离线，不创建 venv、不访问网络。
 */

import assert from 'node:assert/strict'
import { join } from 'node:path'
import { test } from 'node:test'
import {
  RuntimeBootstrapError,
  ensureRuntime,
  findBasePython,
  moduleNameOf,
  parsePep723,
  pythonCandidates,
  venvPaths,
} from '../lib/provision.mjs'

const HEADER = `#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp==1.27.0", "websockets==17.2"]
# ///
"""docstring"""
`

/** 测试统一用这个假数据根目录。 */
const HOME = 'C:\\fake-claude'
const WIN = venvPaths(HOME, 'win32')

/** 离线参数：不读真实环境变量、不扫真实目录。 */
const OFFLINE = { env: {}, readdir: () => [] }

test('parsePep723 从 PEP 723 头读出最低版本与依赖', () => {
  assert.deepEqual(parsePep723(HEADER), {
    minMajor: 3,
    minMinor: 11,
    dependencies: ['mcp==1.27.0', 'websockets==17.2'],
  })
})

test('parsePep723 不接受缺失 requires-python 的头', () => {
  assert.throws(
    () => parsePep723('# /// script\n# dependencies = ["mcp"]\n# ///\n'),
    RuntimeBootstrapError,
  )
})

test('parsePep723 不接受空依赖列表', () => {
  assert.throws(
    () => parsePep723('# /// script\n# requires-python = ">=3.11"\n# dependencies = []\n# ///\n'),
    RuntimeBootstrapError,
  )
})

test('venvPaths 在 Windows 上用 Scripts/python.exe，其他平台用 bin/python', () => {
  assert.equal(WIN.venvDir, join(HOME, 'termius-mcp', '.venv'))
  assert.equal(WIN.python, join(HOME, 'termius-mcp', '.venv', 'Scripts', 'python.exe'))

  const posix = venvPaths('/home/me/.claude', 'linux')
  assert.equal(posix.venvDir, join('/home/me/.claude', 'termius-mcp', '.venv'))
  assert.ok(posix.python.endsWith(join('bin', 'python')))
  assert.ok(!posix.python.includes('Scripts'))
})

test('moduleNameOf 把依赖规格换成可导入的模块名', () => {
  assert.equal(moduleNameOf('mcp==1.27.0'), 'mcp')
  assert.equal(moduleNameOf('websockets==17.2'), 'websockets')
  assert.equal(moduleNameOf('python-dateutil>=2'), 'python_dateutil')
})

test('pythonCandidates：Windows 上先试 py，再试标准安装目录，最后试 PATH', () => {
  const candidates = pythonCandidates({
    platform: 'win32',
    env: { LOCALAPPDATA: 'C:\\Users\\me\\AppData\\Local' },
    exists: () => true,
    readdir: (path) => {
      if (path === join('C:\\Users\\me\\AppData\\Local', 'Programs', 'Python')) {
        return ['Python310', 'Python312', 'Launcher', 'Python313']
      }
      throw Object.assign(new Error('ENOENT'), { code: 'ENOENT' })
    },
  })
  assert.deepEqual(candidates.map(candidate => candidate.file), [
    'py',
    'py',
    join('C:\\Users\\me\\AppData\\Local', 'Programs', 'Python', 'Python313', 'python.exe'),
    join('C:\\Users\\me\\AppData\\Local', 'Programs', 'Python', 'Python312', 'python.exe'),
    join('C:\\Users\\me\\AppData\\Local', 'Programs', 'Python', 'Python310', 'python.exe'),
    'python',
    'python3',
  ])
  assert.deepEqual(candidates[0].prefix, ['-3.11'])
})

test('pythonCandidates：非 Windows 只试 PATH 上的 python', () => {
  const files = pythonCandidates({ platform: 'linux', env: {}, readdir: () => [] }).map(item => item.file)
  assert.deepEqual(files, ['python', 'python3'])
})

/**
 * 造一个假执行器：按命令行前缀决定返回什么，并记录所有调用。
 *
 * @param {Record<string, string | Error>} table 键为 `file arg1 arg2` 前缀
 */
function fakeRunner(table) {
  const calls = []
  const run = async (file, args) => {
    const key = [file, ...args].join(' ')
    calls.push(key)
    for (const [prefix, value] of Object.entries(table)) {
      if (!key.startsWith(prefix)) continue
      if (value instanceof Error) throw value
      return { stdout: value, stderr: '' }
    }
    throw Object.assign(new Error(`未预期的命令：${key}`), { stderr: 'not found' })
  }
  return { run, calls }
}

/** 一个「所有依赖都装好了」的执行器表。 */
function satisfiedTable() {
  return { [`${WIN.python} -c import`]: '' }
}

test('findBasePython 跳过版本不足的解释器', async () => {
  const { run } = fakeRunner({
    'py -3.11 -c': new Error('no 3.11'),
    'py -3 -c': '3.13',
  })
  assert.deepEqual(
    await findBasePython(run, { minMajor: 3, minMinor: 11 }, undefined, { ...OFFLINE, platform: 'win32' }),
    { file: 'py', prefix: ['-3'] },
  )
})

test('findBasePython 找不到合格解释器时返回 null', async () => {
  const { run } = fakeRunner({ 'python -c': '3.9', 'python3 -c': '3.8' })
  assert.equal(
    await findBasePython(run, { minMajor: 3, minMinor: 11 }, undefined, { ...OFFLINE, platform: 'win32' }),
    null,
  )
})

test('ensureRuntime：依赖已齐时只探测、不安装', async () => {
  const { run, calls } = fakeRunner(satisfiedTable())
  const result = await ensureRuntime({
    dataHome: HOME,
    dependencies: ['mcp==1.27.0'],
    minMajor: 3,
    minMinor: 11,
    platform: 'win32',
    ...OFFLINE,
    run,
    exists: () => true,
  })
  assert.deepEqual(result, { python: WIN.python, venvDir: WIN.venvDir, provisioned: false })
  assert.equal(calls.filter(call => call.includes('pip')).length, 0)
  assert.equal(calls.filter(call => call.includes('-m venv')).length, 0)
})

test('ensureRuntime：venv 缺失时创建并安装依赖', async () => {
  let created = false
  const venvCommands = []
  const { run, calls } = fakeRunner({
    'py -3.11 -c': '3.12',
    [`${WIN.python} -m pip install`]: '',
    ...satisfiedTable(),
  })
  const result = await ensureRuntime({
    dataHome: HOME,
    dependencies: ['mcp==1.27.0', 'websockets==17.2'],
    minMajor: 3,
    minMinor: 11,
    platform: 'win32',
    ...OFFLINE,
    run: async (file, args, options) => {
      if (args.includes('-m') && args.includes('venv')) {
        created = true
        venvCommands.push([file, ...args].join(' '))
        return { stdout: '' }
      }
      return run(file, args, options)
    },
    exists: () => created,
  })
  assert.equal(result.provisioned, true)
  assert.equal(venvCommands.length, 1)
  assert.ok(venvCommands[0].endsWith(WIN.venvDir), `venv 应建在 ${WIN.venvDir}`)
  const pip = calls.filter(call => call.includes('-m pip install'))
  assert.equal(pip.length, 1)
  assert.match(pip[0], /mcp==1\.27\.0 websockets==17\.2$/)
})

test('ensureRuntime：没有合格 Python 时抛出可操作的错误', async () => {
  await assert.rejects(
    ensureRuntime({
      dataHome: HOME,
      dependencies: ['mcp==1.27.0'],
      minMajor: 3,
      minMinor: 11,
      platform: 'linux',
      ...OFFLINE,
      run: fakeRunner({}).run,
      exists: () => false,
    }),
    (error) => {
      assert.ok(error instanceof RuntimeBootstrapError)
      assert.match(error.message, /Python 3\.11\+/)
      return true
    },
  )
})

test('ensureRuntime：pip 失败时给出联网提示', async () => {
  const failure = Object.assign(new Error('pip failed'), { stderr: 'ERROR: Could not find a version' })
  const { run } = fakeRunner({
    'py -3.11 -c': '3.12',
    [`${WIN.python} -m pip install`]: failure,
  })
  let created = false
  await assert.rejects(
    ensureRuntime({
      dataHome: HOME,
      dependencies: ['mcp==1.27.0'],
      minMajor: 3,
      minMinor: 11,
      platform: 'win32',
      run: async (file, args, options) => {
        if (args.includes('-m') && args.includes('venv')) {
          created = true
          return { stdout: '' }
        }
        return run(file, args, options)
      },
      exists: () => created,
    }),
    (error) => {
      assert.ok(error instanceof RuntimeBootstrapError)
      assert.match(error.message, /安装依赖失败（需要联网）：ERROR: Could not find a version/)
      return true
    },
  )
})