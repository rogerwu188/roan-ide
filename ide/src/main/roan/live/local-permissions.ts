import { homedir } from 'node:os'
import { posix } from 'node:path'
import type { AgentChatPermissionMode } from '../../../shared/agent-launch/permissions/agent-chat-permission-values'
import type { Arguments } from './worktree'

export type LocalPermissionMode = AgentChatPermissionMode | 'plan' | 'dontAsk'
export const fileTools = new Set(['Write', 'Edit', 'MultiEdit', 'NotebookEdit'])
const reads = new Set(['Read', 'LS', 'Grep', 'Glob', 'TodoWrite', 'TaskOutput', 'BashOutput'])

// These calls execute via /bin/bash -c, outside the provider's command sandbox.
// Keep the automatic path to single, literal invocations. No redirects, expansions,
// command chaining, traversal or user-supplied execution flags.
function readCommand(command: string): boolean {
  if (process.platform === 'win32' || /[\r\n]/.test(command)) {
    return false
  }
  const line = command.trim()
  if (/^(pwd|ls(?: -[alh1]+)?|whoami|uname(?: -[amsr]+)?)$/.test(line)) {
    return true
  }
  if (/^(echo|printf) [\w .,:=+'"%/-]+$/.test(line)) {
    return true
  }
  return /^(cat|ls|wc) [\w.][\w./-]*$/.test(line) && !line.split(/[ /]/).includes('..')
}

// Normalize equivalent spellings of whole trees, including dot segments, before
// checking a recursive removal. Ordinary cleanup of a named build folder is fine.
function criticalTree(word: string): boolean {
  if (!word || word.startsWith('-')) {
    return false
  }
  const target = posix
    .normalize(word)
    .replace(/\/+$/, '')
    .replace(/(?:^|\/)\*+$/, '')
  return (
    target === '' ||
    target === '.' ||
    target === '..' ||
    target === homedir() ||
    /^(?:~|\$HOME|\$\{HOME\}|\$PWD|\$\{PWD\}|\/(?:Users|home)(?:\/[^/]+)?)$/i.test(target) ||
    /^\/(?:System|etc|usr|bin|sbin|var|opt|Library|Volumes|Applications|private|root|boot|dev|proc|sys|lib)$/i.test(
      target
    )
  )
}

// High-impact commands require a human decision even when routine prompts are skipped.
// This is a guard for common high-impact commands, not a shell sandbox.
function destructive(command: string): boolean {
  const line = command.replace(/['"\\]/g, '')
  if (
    /(?:^|[\s/;&|()])(?:mkfs(?:\.\w+)?|diskutil\s+(?:erase|partition)\w*|format\s+\w:)(?:\s|$)/i.test(
      line
    )
  ) {
    return true
  }
  if (/(?:\bof\s*=|>)\s*\/dev\/(?:r?disk|sd|nvme|hd|vd)/i.test(line)) {
    return true
  }
  if (/:\s*\(\s*\)\s*\{\s*:\s*\|\s*:\s*&/.test(line)) {
    return true
  }
  return line.split(/[;&|\n()]/).some((part) => {
    const args = part.trim().split(/\s+/)
    const rm = args.findIndex((word) => /(^|\/)rm$/.test(word))
    if (rm === -1) {
      return false
    }
    const targets = args.slice(rm + 1)
    return (
      targets.some((word) => /^(-[^-]*r|--recursive)/i.test(word)) && targets.some(criticalTree)
    )
  })
}

export function localToolDecision(
  mode: LocalPermissionMode,
  local: boolean,
  name: string,
  args: Arguments
): 'allow' | 'ask' | 'deny' {
  const restricted = mode === 'plan' || mode === 'dontAsk'
  if (local && name === 'Bash') {
    if (typeof args.command !== 'string') {
      return 'deny'
    }
    if (destructive(args.command)) {
      return restricted ? 'deny' : 'ask'
    }
  }
  // Full access covers all offered tools, including host and user-configured MCP.
  // An answer to a question or a plan is never a permission grant.
  if (mode === 'full-access') {
    return /(?:^|__)(?:AskUserQuestion|ExitPlanMode)$/.test(name) ? 'ask' : 'allow'
  }
  // In the other modes an external server never inherits worktree grants.
  if (!local) {
    return restricted ? 'deny' : 'ask'
  }
  if (reads.has(name)) {
    return 'allow'
  }
  if (
    name === 'Bash' &&
    typeof args.command === 'string' &&
    (mode === 'auto' || mode === 'plan') &&
    !args.run_in_background &&
    readCommand(args.command)
  ) {
    return 'allow'
  }
  if (restricted) {
    return 'deny'
  }
  if (fileTools.has(name) && (mode === 'auto' || mode === 'accept-edits')) {
    // The worktree host separately rejects escapes and links. Sensitive configuration
    // can still execute code on a subsequent project load, so ask about those edits.
    const path = args.file_path ?? args.notebook_path
    if (
      typeof path === 'string' &&
      !/(^|[/\\])(?:\.(?![./\\])|node_modules(?:[/\\]|$))/i.test(path)
    ) {
      return 'allow'
    }
  }
  return 'ask'
}
