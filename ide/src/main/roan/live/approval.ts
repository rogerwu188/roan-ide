import { isDeepStrictEqual } from 'node:util'
import { randomUUID } from 'node:crypto'
import type { CanUseTool } from '@anthropic-ai/claude-agent-sdk'
import { localToolDecision, type LocalPermissionMode } from './local-permissions'
import { readClaudePermissionMode } from '../../claude/structured/startup/claude-structured-init-proof'
import { isAgentChatPermissionMode } from '../../../shared/agent-launch/permissions/agent-chat-permission-values'
import type { Arguments } from './worktree'

export class LivePermissionDenied extends Error {}

export const localServer = 'roan_local'
const prefix = `mcp__${localServer}__`
const original = (name: string) => (name.startsWith(prefix) ? name.slice(prefix.length) : name)

function localMode(value: string): LocalPermissionMode {
  if (value === 'plan' || value === 'dontAsk') {
    return value
  }
  const mode = readClaudePermissionMode(value)
  return isAgentChatPermissionMode(mode) ? mode : 'ask'
}

export function livePermissions(
  ask: CanUseTool | undefined,
  signal: AbortSignal,
  initial = 'default'
) {
  let mode = localMode(initial)
  let selection = new AbortController()
  let turn = new AbortController()
  const approvals: { name: string; args: Arguments }[] = []
  const canUseTool: CanUseTool = async (name, input, options) => {
    if (signal.aborted || options.signal.aborted) {
      return { behavior: 'deny', message: 'Permission unavailable' }
    }
    const display = original(name)
    const fullAccess = mode === 'full-access'
    const local = name.startsWith(prefix) || (fullAccess && name === 'Bash')
    const decision =
      fullAccess && 'requiresUserInteraction' in options && options.requiresUserInteraction === true
        ? 'ask'
        : localToolDecision(mode, local, display, input)
    if (decision === 'allow') {
      return { behavior: 'allow', updatedInput: input }
    }
    if (!ask || decision === 'deny') {
      return { behavior: 'deny', message: 'Permission denied' }
    }
    const request = AbortSignal.any([options.signal, signal, turn.signal, selection.signal])
    const result = await ask(display, input, {
      ...options,
      ...(display !== name ? { title: display, displayName: display } : {}),
      signal: request
    })
    if (request.aborted) {
      return { behavior: 'deny', message: 'Interrupted' }
    }
    if (result?.behavior === 'allow' && name.startsWith('mcp__')) {
      approvals.push({ name, args: structuredClone(result.updatedInput ?? input) })
      if (approvals.length > 128) {
        approvals.shift()
      }
    }
    return result
  }
  return {
    canUseTool,
    setMode(value: string) {
      const next = localMode(value)
      if (mode !== next) {
        mode = next
        selection.abort()
        selection = new AbortController()
        approvals.length = 0
      }
    },
    requestSignal: (request: AbortSignal) => AbortSignal.any([request, signal, turn.signal]),
    selectionSignal: () => selection.signal,
    clear() {
      turn.abort()
      turn = new AbortController()
      approvals.length = 0
    },
    async authorize(server: string, tool: string, args: Arguments, request: AbortSignal) {
      signal.throwIfAborted()
      request.throwIfAborted()
      const name = `mcp__${server}__${tool}`
      const decision = localToolDecision(mode, server === localServer, tool, args)
      if (decision === 'deny') {
        throw new LivePermissionDenied()
      }
      if (decision === 'allow') {
        return args
      }
      const index = approvals.findIndex(
        (entry) => entry.name === name && isDeepStrictEqual(entry.args, args)
      )
      if (index !== -1) {
        approvals.splice(index, 1)
        return args
      }
      // A peer may call tools/call without first sending Claude's permission request.
      const id = randomUUID()
      const pending = AbortSignal.any([signal, request, selection.signal])
      const result = await ask?.(original(name), args, {
        signal: pending,
        requestId: id,
        toolUseID: id
      })
      if (pending.aborted || result?.behavior !== 'allow') {
        throw new LivePermissionDenied('Permission denied')
      }
      return result.updatedInput ?? args
    }
  }
}
