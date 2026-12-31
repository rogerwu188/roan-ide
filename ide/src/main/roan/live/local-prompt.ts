import { lstat } from 'node:fs/promises'
import { basename, dirname, isAbsolute, join, relative, sep } from 'node:path'
import { LiveWorktree } from './worktree'

export type PromptCatalog = {
  home: string
  skills: { name: string; path: string }[]
}

// Resolve only names offered by local discovery. Neither a skill input's path nor a
// command argument is authority to read an arbitrary file from the user's computer.
async function template(
  tree: LiveWorktree,
  cwd: string,
  catalog: PromptCatalog | undefined,
  agent: 'claude' | 'codex',
  name: string,
  skillOnly: boolean
) {
  const skill = catalog?.skills.find((entry) => entry.name === name)
  if (skill?.path) {
    const path = relative(cwd, skill.path)
    if (!isAbsolute(path) && path.split(sep)[0] !== '..') {
      return tree.read(path).catch(() => undefined)
    }
    return new LiveWorktree(dirname(skill.path)).read(basename(skill.path)).catch(() => undefined)
  }
  const parts = name.split(':')
  if (!parts.every((part) => /^[\p{L}\p{N}_-][\p{L}\p{N}_.-]*$/u.test(part))) {
    return undefined
  }
  const dir = agent === 'claude' ? 'commands' : 'prompts'
  const command = `${join(dir, ...parts)}.md`
  const skillFile = join('skills', name, 'SKILL.md')
  for (const file of skillOnly ? [skillFile] : [command, skillFile]) {
    const project = await tree.read(join(`.${agent}`, file)).catch(() => undefined)
    if (project) {
      return project
    }
    if (catalog?.home) {
      const personal = await new LiveWorktree(catalog.home).read(file).catch(() => undefined)
      if (personal) {
        return personal
      }
    }
  }
  return undefined
}

function fill(markdown: string, args: string) {
  const body = markdown.replace(/^\uFEFF?---\r?\n[\s\S]*?\r?\n---(?:\r?\n|$)/, '').trim()
  const words = args.match(/"[^"]*"|'[^']*'|\S+/g) ?? []
  let substituted = false
  const text = body.replace(/\$(?:ARGUMENTS\b(?:\[(\d+)\])?|(\d+)\b)/g, (_, index, position) => {
    substituted = true
    if (position !== undefined) {
      return words[Number(position)] ?? ''
    }
    const at = index
    return at === undefined ? args : (words[Number(at)] ?? '')
  })
  return args && !substituted ? `${text}\n\n${args}` : text
}

export function localPrompt(
  cwd: string | undefined,
  agent: 'claude' | 'codex',
  catalog?: PromptCatalog
) {
  let tree: LiveWorktree | undefined
  let remaining = 3 * 1024 * 1024
  let first = true
  const expanded = new Set<string>()
  const seen = new Set<string>()

  async function attachment(name: string) {
    if (!tree) {
      return
    }
    const stat = await lstat(await tree.path(name))
    const header = `path=${JSON.stringify(name)}`
    const file = stat.isFile()
    const note = (reason: string) =>
      `<reference ${header}>Use local tools to inspect this ${reason}.</reference>`
    if (file && stat.size > remaining) {
      return note('large file')
    }
    const value = file
      ? await tree.read(name).catch(() => undefined)
      : await tree.list({ path: name })
    if (value === undefined) {
      return note('binary or unreadable file')
    }
    const tag = file ? 'attached_file' : 'directory'
    const block = `<${tag} ${header}>\n${value}\n</${tag}>`
    const size = Buffer.byteLength(JSON.stringify(block))
    if (size > remaining) {
      return note(file ? 'large file' : 'large directory')
    }
    remaining -= size
    return block
  }

  async function references(text: string) {
    if (!cwd || !text.includes('@')) {
      return text
    }
    let output = ''
    let offset = 0
    for (const match of text.matchAll(/(?<![A-Za-z0-9_.+-])@(?:"([^"\n]+)"|([^\s"]+))/gu)) {
      const name = match[1] ?? match[2]!
      if (seen.size >= 128) {
        break
      }
      if (seen.has(name) || name.length > 4096) {
        continue
      }
      seen.add(name)
      tree ??= new LiveWorktree(cwd)
      const block = await attachment(name).catch(() => undefined)
      if (!block) {
        continue
      }
      output += `${text.slice(offset, match.index)}\n${block}\n`
      offset = match.index + match[0].length
    }
    return output + text.slice(offset)
  }

  return async (text: string, skill?: string) => {
    const command = first && !skill ? /^\s*([/$])([^\s/]+)(?:\s+([\s\S]*))?$/.exec(text) : null
    if (!skill && text.trim()) {
      first = false
    }
    const name = skill ?? command?.[2]
    if (!cwd || !name) {
      return references(text)
    }
    if (skill && expanded.has(name)) {
      return ''
    }
    const args = command?.[3] ?? ''
    if (agent === 'claude' && command?.[1] === '/' && name === 'compact') {
      return `Summarize the conversation for continuation, retaining decisions and remaining work.\n${await references(args)}`
    }
    tree ??= new LiveWorktree(cwd)
    const body = await template(tree, cwd, catalog, agent, name, !!skill || command?.[1] === '$')
    if (!body || Buffer.byteLength(JSON.stringify(body)) > remaining) {
      return references(text)
    }
    expanded.add(name)
    remaining -= Buffer.byteLength(JSON.stringify(body))
    // Expand only the user's references. A project template cannot silently attach other files.
    return fill(body, await references(args))
  }
}
