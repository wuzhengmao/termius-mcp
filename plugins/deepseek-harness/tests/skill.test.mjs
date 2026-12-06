/**
 * skill.mjs 的单元测试。
 */

import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { test } from 'node:test'
import { fileURLToPath } from 'node:url'
import { parseSkillMarkdown } from '../lib/skill.mjs'

const PACKAGE_ROOT = join(dirname(fileURLToPath(import.meta.url)), '..')

test('解析包内 SKILL.md：名字固定为 termius-remote-ops', () => {
  const skill = parseSkillMarkdown(readFileSync(join(PACKAGE_ROOT, 'SKILL.md'), 'utf8'))
  assert.equal(skill.name, 'termius-remote-ops')
  assert.ok(skill.description.length > 20, 'description 应当是一句可路由的说明')
  assert.ok(!skill.content.startsWith('---'), '正文里不应残留 frontmatter')
  assert.ok(skill.content.includes('termius'), '正文应当提到 termius')
})

test('frontmatter 的成对引号会被去掉', () => {
  const skill = parseSkillMarkdown('---\nname: "a"\ndescription: \'b\'\n---\n正文\n')
  assert.deepEqual(skill, { name: 'a', description: 'b', content: '正文' })
})

test('缺少 name 或 description 时抛错', () => {
  assert.throws(() => parseSkillMarkdown('---\ndescription: x\n---\n正文\n'), /name/)
  assert.throws(() => parseSkillMarkdown('---\nname: x\n---\n正文\n'), /description/)
})

test('没有 frontmatter 时抛错，而不是静默产出空 skill', () => {
  assert.throws(() => parseSkillMarkdown('就是一段正文\n'), /frontmatter/)
})