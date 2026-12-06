/**
 * 运行时引导：解析 PEP 723 头、定位或创建 venv、安装依赖。
 *
 * 这里是本包唯一会「写磁盘 / 起子进程」的地方，因此全部依赖由调用方注入
 * （`run` / `platform` / `signal`），单元测试可以完全离线地跑。
 *
 * 与 plugins/deepseek-harness/lib/provision.mjs 同源；本文件把数据目录抽象成
 * `dataHome`，Claude Code 传 `~/.claude`，DSH 传 `~/.dsh`。
 *
 * @module termius-mcp-plugin/provision
 */

import { execFile } from 'node:child_process'
import { existsSync, readdirSync } from 'node:fs'
import { join } from 'node:path'

/** 单条子进程命令的默认超时（venv 创建、pip 安装在 Windows 上可能很慢）。 */
const DEFAULT_TIMEOUT_MS = 900_000

/** 子进程输出上限，防止异常输出撑爆内存。 */
const MAX_BUFFER_BYTES = 8 * 1024 * 1024

/** 引导失败时抛出，调用方据此给出可操作的提示而不是堆栈。 */
export class RuntimeBootstrapError extends Error {
  /**
   * @param {string} message 面向人的一句话说明
   */
  constructor(message) {
    super(message)
    this.name = 'RuntimeBootstrapError'
  }
}

/**
 * 解析 server.py 顶部的 PEP 723 头。依赖清单与最低 Python 版本只从该头读取，
 * JS 侧不再另写一份版本号，避免两处漂移。
 *
 * @param {string} header server.py 开头若干行（取前几千字节即可）
 * @returns {{ minMajor: number, minMinor: number, dependencies: string[] }}
 * @throws {RuntimeBootstrapError} 头部缺失或字段不可解析
 */
export function parsePep723(header) {
  const block = /#\s*\/\/\/\s*script[^\n]*\n([\s\S]*?)#\s*\/\/\//i.exec(header)
  const body = block === null ? header : block[1]

  const requiresMatch = /requires-python\s*=\s*"([^"]*)"/.exec(body)
  if (requiresMatch === null) {
    throw new RuntimeBootstrapError('server.py 的 PEP 723 头里没有 requires-python 声明')
  }
  const versionMatch = />=\s*(\d+)\.(\d+)/.exec(requiresMatch[1])
  if (versionMatch === null) {
    throw new RuntimeBootstrapError(`server.py 的 requires-python 无法解析版本下限：${requiresMatch[1]}`)
  }

  const depsMatch = /dependencies\s*=\s*\[([\s\S]*?)\]/.exec(body)
  const dependencies = depsMatch === null
    ? []
    : [...depsMatch[1].matchAll(/"([^"]+)"/g)].map(match => match[1])
  if (dependencies.length === 0) {
    throw new RuntimeBootstrapError('server.py 的 PEP 723 头里 dependencies 为空')
  }

  return {
    minMajor: Number.parseInt(versionMatch[1], 10),
    minMinor: Number.parseInt(versionMatch[2], 10),
    dependencies,
  }
}

/**
 * venv 的固定位置：`<dataHome>/termius-mcp/.venv`。
 * 不放在插件目录内——重装或升级插件会清空包目录，venv 必须留在用户数据区。
 *
 * @param {string} dataHome 客户端数据根目录（Claude Code 是 `~/.claude`）
 * @param {string} [platform] 用于判断 Scripts/ 还是 bin/
 * @returns {{ venvDir: string, python: string }}
 */
export function venvPaths(dataHome, platform = process.platform) {
  const venvDir = join(dataHome, 'termius-mcp', '.venv')
  const python = platform === 'win32'
    ? join(venvDir, 'Scripts', 'python.exe')
    : join(venvDir, 'bin', 'python')
  return { venvDir, python }
}

/**
 * 依次尝试的解释器。
 *
 * Windows 上 `py` 启动器最可靠，但**很多机器根本没装**（安装时没勾选），而装好的
 * Python 又常常不在 PATH 上，所以除了 `py` 与 PATH 里的 python，还要扫一遍官方
 * 安装器的默认目录（`%LOCALAPPDATA%\Programs\Python`、`%ProgramFiles%\Python`、
 * `C:\`），版本从高到低。
 *
 * @param {object} [options]
 * @param {Record<string, string | undefined>} [options.env] 环境变量
 * @param {string} [options.platform] 平台
 * @param {(path: string) => string[]} [options.readdir] 目录列举
 * @param {(path: string) => boolean} [options.exists] 存在性判断
 * @returns {Array<{ file: string, prefix: string[] }>}
 */
export function pythonCandidates(options = {}) {
  const {
    env = process.env,
    platform = process.platform,
    readdir = readdirSync,
    exists = existsSync,
  } = options

  const candidates = []
  if (platform === 'win32') {
    candidates.push({ file: 'py', prefix: ['-3.11'] }, { file: 'py', prefix: ['-3'] })
    for (const dir of installedPythonDirs(env, readdir)) {
      const exe = join(dir, 'python.exe')
      if (exists(exe)) candidates.push({ file: exe, prefix: [] })
    }
  }
  candidates.push({ file: 'python', prefix: [] }, { file: 'python3', prefix: [] })
  return candidates
}

/**
 * 官方安装器默认目录下的 Python，版本从高到低。
 *
 * @param {Record<string, string | undefined>} env
 * @param {(path: string) => string[]} readdir
 * @returns {string[]}
 */
function installedPythonDirs(env, readdir) {
  const roots = [
    env.LOCALAPPDATA === undefined ? null : join(env.LOCALAPPDATA, 'Programs', 'Python'),
    env.ProgramFiles === undefined ? null : join(env.ProgramFiles, 'Python'),
    env['ProgramFiles(x86)'] === undefined ? null : join(env['ProgramFiles(x86)'], 'Python'),
    'C:\\',
  ].filter(root => root !== null)

  const found = []
  for (const root of roots) {
    let entries
    try {
      entries = readdir(root)
    } catch {
      continue
    }
    for (const entry of entries) {
      const match = /^Python(\d)(\d+)$/i.exec(entry)
      if (match === null) continue
      found.push({ dir: join(root, entry), major: Number(match[1]), minor: Number(match[2]) })
    }
  }
  found.sort((left, right) => right.major - left.major || right.minor - left.minor)
  return found.map(item => item.dir)
}

/**
 * 把 `mcp==1.27.0` 这样的依赖规格换成可导入的模块名。
 *
 * @param {string} spec PEP 508 依赖规格
 * @returns {string}
 */
export function moduleNameOf(spec) {
  return spec.split(/[\s@<>=!~;\[]/)[0].trim().replace(/-/g, '_')
}

/**
 * 默认执行器：跑一条命令，带超时与输出上限，失败时把 stdout/stderr 挂到 error 上。
 *
 * @param {string} file 可执行文件
 * @param {string[]} args 参数
 * @param {{ signal?: AbortSignal, timeout?: number }} [options]
 * @returns {Promise<{ stdout: string, stderr: string }>}
 */
export function execRunner(file, args, options = {}) {
  return new Promise((resolve, reject) => {
    execFile(
      file,
      args,
      {
        timeout: options.timeout ?? DEFAULT_TIMEOUT_MS,
        maxBuffer: MAX_BUFFER_BYTES,
        windowsHide: true,
        signal: options.signal,
      },
      (error, stdout, stderr) => {
        if (error !== null && error !== undefined) {
          error.stdout = stdout
          error.stderr = stderr
          reject(error)
          return
        }
        resolve({ stdout: String(stdout), stderr: String(stderr) })
      },
    )
  })
}

/**
 * 探测某个启动方式背后的 Python 版本；不可用返回 null（例如没有 `py` 启动器）。
 *
 * @param {(file: string, args: string[], options?: object) => Promise<{ stdout: string }>} run
 * @param {{ file: string, prefix: string[] }} candidate
 * @param {AbortSignal} [signal]
 * @returns {Promise<{ major: number, minor: number } | null>}
 */
async function probeVersion(run, candidate, signal) {
  try {
    const { stdout } = await run(
      candidate.file,
      [...candidate.prefix, '-c', 'import sys;print("%d.%d" % sys.version_info[:2])'],
      { signal, timeout: 30_000 },
    )
    const match = /(\d+)\.(\d+)/.exec(stdout.trim())
    if (match === null) return null
    return { major: Number.parseInt(match[1], 10), minor: Number.parseInt(match[2], 10) }
  } catch {
    return null
  }
}

/**
 * 找一个满足最低版本的 Python 启动方式。
 *
 * @param {(file: string, args: string[], options?: object) => Promise<{ stdout: string }>} run
 * @param {{ minMajor: number, minMinor: number }} min
 * @param {AbortSignal} [signal]
 * @returns {Promise<{ file: string, prefix: string[] } | null>}
 */
export async function findBasePython(run, min, signal, candidateOptions = {}) {
  for (const candidate of pythonCandidates(candidateOptions)) {
    const version = await probeVersion(run, candidate, signal)
    if (version === null) continue
    if (version.major > min.minMajor || (version.major === min.minMajor && version.minor >= min.minMinor)) {
      return candidate
    }
  }
  return null
}

/**
 * venv 里的解释器能否导入全部依赖。
 *
 * @param {(file: string, args: string[], options?: object) => Promise<unknown>} run
 * @param {string} python venv 解释器路径
 * @param {string[]} dependencies 依赖规格列表
 * @param {AbortSignal} [signal]
 * @returns {Promise<boolean>}
 */
async function importsSatisfied(run, python, dependencies, signal) {
  const modules = dependencies.map(moduleNameOf).join(', ')
  try {
    await run(python, ['-c', `import ${modules}`], { signal, timeout: 120_000 })
    return true
  } catch {
    return false
  }
}

/**
 * 确保 `<dataHome>/termius-mcp/.venv` 存在且依赖齐全，返回可用的解释器。
 *
 * 幂等：依赖已齐时只做一次 import 探测就返回，不重复安装。
 *
 * @param {object} options
 * @param {string} options.dataHome 客户端数据根目录（Claude Code 是 `~/.claude`）
 * @param {string[]} options.dependencies 依赖规格列表（来自 PEP 723 头）
 * @param {number} options.minMajor 最低 Python 主版本
 * @param {number} options.minMinor 最低 Python 次版本
 * @param {AbortSignal} [options.signal] 插件卸载时中止
 * @param {(file: string, args: string[], options?: object) => Promise<{ stdout?: string }>} [options.run] 执行器
 * @param {(path: string) => boolean} [options.exists] 路径存在性判断
 * @param {(path: string) => string[]} [options.readdir] 目录列举（用于扫描已安装的 Python）
 * @param {Record<string, string | undefined>} [options.env] 环境变量
 * @param {string} [options.platform] 平台判断
 * @param {(message: string) => void} [options.log] 进度回调
 * @returns {Promise<{ python: string, venvDir: string, provisioned: boolean }>}
 * @throws {RuntimeBootstrapError} 没有可用 Python，或安装后仍无法导入
 */
export async function ensureRuntime(options) {
  const {
    dataHome,
    dependencies,
    minMajor,
    minMinor,
    signal,
    run = execRunner,
    exists = existsSync,
    readdir = readdirSync,
    env = process.env,
    platform = process.platform,
    log = () => {},
  } = options

  const { venvDir, python } = venvPaths(dataHome, platform)

  if (exists(python) && await importsSatisfied(run, python, dependencies, signal)) {
    return { python, venvDir, provisioned: false }
  }

  const base = await findBasePython(run, { minMajor, minMinor }, signal, { env, platform, readdir, exists })
  if (base === null) {
    throw new RuntimeBootstrapError(
      `找不到 Python ${minMajor}.${minMinor}+。请先安装 Python（Windows 可用 py 启动器）后重试。`,
    )
  }

  if (!exists(python)) {
    log(`创建虚拟环境：${venvDir}`)
    try {
      await run(base.file, [...base.prefix, '-m', 'venv', venvDir], { signal })
    } catch (error) {
      throw new RuntimeBootstrapError(`创建虚拟环境失败：${describe(error)}`)
    }
  }
  if (!exists(python)) {
    throw new RuntimeBootstrapError(`虚拟环境创建后仍找不到解释器：${python}`)
  }

  log(`安装依赖：${dependencies.join(' ')}`)
  try {
    await run(
      python,
      ['-m', 'pip', 'install', '--disable-pip-version-check', '--no-input', '--quiet', ...dependencies],
      { signal },
    )
  } catch (error) {
    throw new RuntimeBootstrapError(`安装依赖失败（需要联网）：${describe(error)}`)
  }

  if (!await importsSatisfied(run, python, dependencies, signal)) {
    throw new RuntimeBootstrapError('依赖安装完成但仍无法导入，venv 可能已损坏，删除 <dataHome>/termius-mcp/.venv 后重试')
  }

  return { python, venvDir, provisioned: true }
}

/**
 * 把子进程失败压成一行人话，优先用 stderr 的最后一行。
 *
 * @param {unknown} error
 * @returns {string}
 */
function describe(error) {
  const stderr = typeof error === 'object' && error !== null ? error.stderr : undefined
  if (typeof stderr === 'string' && stderr.trim() !== '') {
    const lines = stderr.trim().split(/\r?\n/)
    return lines[lines.length - 1]
  }
  return error instanceof Error ? error.message : String(error)
}