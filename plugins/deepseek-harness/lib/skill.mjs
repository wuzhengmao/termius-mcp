/**
 * SKILL.md 解析：把 YAML frontmatter 拆成 skill 注册需要的字段。
 *
 * 包内 SKILL.md 与仓库 skills/ 下那份保持同一份内容，frontmatter 是唯一真相，
 * 插件不再另写技能名与描述。
 *
 * @module dsh-termius-mcp/skill
 */

/**
 * 解析带 frontmatter 的 Markdown。
 *
 * @param {string} text SKILL.md 全文
 * @returns {{ name: string, description: string, content: string }}
 * @throws {Error} frontmatter 或必填字段缺失
 */
export function parseSkillMarkdown(text) {
  const match = /^---\r?\n([\s\S]*?)\r?\n---\r?\n?/.exec(text)
  if (match === null) {
    throw new Error('SKILL.md 缺少 YAML frontmatter')
  }

  const fields = {}
  for (const line of match[1].split(/\r?\n/)) {
    const entry = /^([A-Za-z0-9_-]+)\s*:\s*(.*)$/.exec(line)
    if (entry === null) continue
    fields[entry[1]] = unquote(entry[2].trim())
  }

  const content = text.slice(match[0].length).trim()
  if (!fields.name) throw new Error('SKILL.md 的 frontmatter 缺少 name')
  if (!fields.description) throw new Error('SKILL.md 的 frontmatter 缺少 description')
  if (content === '') throw new Error('SKILL.md 只有 frontmatter，没有正文')

  return { name: fields.name, description: fields.description, content }
}

/**
 * 去掉成对的单双引号。
 *
 * @param {string} value 原始值
 * @returns {string}
 */
function unquote(value) {
  if (value.length < 2) return value
  const first = value[0]
  if ((first === '"' || first === "'") && value[value.length - 1] === first) {
    return value.slice(1, -1)
  }
  return value
}