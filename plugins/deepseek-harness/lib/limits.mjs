/**
 * limits.json 的加载与校验。
 *
 * 这份配置是版本库里的源文件，不在 gitignore 的 runtime/ 里：
 *   1. 仓库根 `limits.json` 是唯一源；
 *   2. 两个插件包根各有一份由 `sync-runtime.mjs` 同步的副本，随 npm 包分发；
 *   3. 老版本的包可能只有 `runtime/limits.json`，保留为最后一个开发期候选。
 *
 * 某一路径缺失只跳过该候选，不影响下一个；只有全部缺失时才算真的没有配置。
 * mcpToolCallTimeoutMs 必须严格大于 maxWaitSeconds * 1000 + minTimeoutMarginMs，
 * 否则 MCP 客户端会先超时，而插件还在前台等。
 *
 * @module dsh-termius-mcp/lib/limits
 */

import { existsSync, readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

/** 本包根目录（含 limits.json 的那一层）。 */
export const PACKAGE_ROOT = join(dirname(fileURLToPath(import.meta.url)), '..')

/** 默认候选顺序：包根副本 → 旧 runtime 副本 → 开发期仓库根。 */
export const LIMIT_CANDIDATES = [
  join(PACKAGE_ROOT, 'limits.json'),
  join(PACKAGE_ROOT, 'runtime', 'limits.json'),
  join(PACKAGE_ROOT, '..', '..', 'limits.json'),
]

/**
 * 读第一份存在的 limits.json。
 *
 * @param {string[]} [candidates] 测试可注入的候选路径
 * @returns {Record<string, unknown>}
 */
export function loadLimits(candidates = LIMIT_CANDIDATES) {
  const tried = []
  for (const candidate of candidates) {
    tried.push(candidate)
    if (!existsSync(candidate)) continue
    let text
    try {
      text = readFileSync(candidate, 'utf8')
    } catch (error) {
      throw new Error(`limits.json 无法读取：${candidate}：${error.message}`)
    }
    try {
      return JSON.parse(text)
    } catch (error) {
      throw new Error(`limits.json 无法解析：${candidate}：${error.message}`)
    }
  }
  throw new Error(`找不到 limits.json；已尝试：${tried.join(', ')}`)
}

/**
 * 校验超时预算的大小关系。配置自相矛盾时宁可加载失败，也不让长任务在
 * 客户端层先超时、而插件还在原地等。
 *
 * @param {Record<string, unknown>} data
 * @returns {Record<string, unknown>}
 */
export function validateLimits(data) {
  const timeout = Number(data?.mcpToolCallTimeoutMs)
  const waitMs = Number(data?.maxWaitSeconds) * 1000
  const margin = Number(data?.minTimeoutMarginMs)
  if (![timeout, waitMs, margin].every(Number.isFinite)) {
    throw new Error(
      'limits.json 缺少 mcpToolCallTimeoutMs / maxWaitSeconds / minTimeoutMarginMs',
    )
  }
  if (!(timeout > waitMs + margin)) {
    throw new Error(
      'limits.json 自相矛盾：mcpToolCallTimeoutMs 必须大于 '
      + 'maxWaitSeconds * 1000 + minTimeoutMarginMs',
    )
  }
  return data
}