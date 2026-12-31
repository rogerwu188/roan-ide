import { parseAgentSessionAttachmentStorePath } from '../../native-chat/agent-session-attachments/agent-session-attachment-references.ts'
import { localPrompt, type PromptCatalog } from './local-prompt.ts'
import { randomUUID } from 'node:crypto'
import {
  liveEffort,
  liveModelId,
  plain,
  record,
  rpcId,
  toolSpecs,
  type LiveModels,
  type Wire
} from './live-protocol.ts'
import { toolReceipts, uncertain, type Claim } from './tool-receipts.ts'
import { LiveWorktree } from './worktree.ts'

type Json = Record<string, unknown>
const inlineImage = /^data:image\/(png|jpeg|webp|gif);base64,[A-Za-z0-9+/]+=*$/

async function turnInput(
  items: unknown,
  cwd?: string,
  prompts?: PromptCatalog,
  attachmentRoot?: string
) {
  if (!Array.isArray(items) || !items.length) {
    throw new Error('Empty turn')
  }
  const input: Json[] = []
  const expand = localPrompt(cwd, 'codex', prompts)
  for (const part of items) {
    if (!record(part)) {
      throw new Error('Invalid input')
    }
    if (part.type === 'text' && typeof part.text === 'string') {
      input.push({ type: 'text', text: await expand(part.text) })
    } else if (
      part.type === 'image' &&
      typeof part.url === 'string' &&
      inlineImage.test(part.url)
    ) {
      input.push({ type: 'image', url: part.url })
    } else if (part.type === 'localImage' && typeof part.path === 'string' && cwd) {
      // Pasted images live in the desktop's upload store. Never grant tools access to it.
      const root =
        attachmentRoot && parseAgentSessionAttachmentStorePath(attachmentRoot, part.path)
          ? attachmentRoot
          : cwd
      const url = await new LiveWorktree(root).imageUrl(part.path)
      input.push({ type: 'image', url })
    } else if (part.type === 'skill' && typeof part.name === 'string') {
      const text = await expand(`$${part.name}`, part.name)
      if (text) {
        input.push({ type: 'text', text })
      }
    } else {
      throw new Error('Unsupported local attachment')
    }
  }
  return input
}

export function codexWire(
  instructions: string,
  cwd: string | undefined,
  local: (message: Json) => void,
  respond: (message: Json) => void,
  prompts?: PromptCatalog,
  attachmentRoot?: string,
  catalog?: LiveModels
): Wire {
  let initialized = false
  let notified = false
  let opening: number | string | undefined
  let remote: string | undefined
  let desktop: string | undefined
  let turn: string | undefined
  const pending = new Map<string, { wireId: string | number; claim?: Claim }>()
  const receipts = toolReceipts()
  const offered = new Set<string>()

  function reset(state: 'idle' | 'moved') {
    receipts.reset(state)
    if (pending.size) {
      local({ method: 'roan/live/cancelTools' })
    }
    pending.clear()
    turn = undefined
  }

  return {
    reset,
    async input(message) {
      const { id, method, result } = message
      const params = record(message.params) ? message.params : {}
      if (method === 'initialized' && initialized && !notified && id === undefined) {
        notified = true
        return { method }
      }
      if (!rpcId(id)) {
        return
      }
      if (method === undefined) {
        // Use an opaque local id. A late approval from an old lease cannot answer a new
        // request, even when the replacement worker reuses its predecessor's JSON RPC id.
        if (typeof id !== 'string') {
          return
        }
        const call = pending.get(id)
        if (!call) {
          return
        }
        pending.delete(id)
        const items =
          record(result) && Array.isArray(result.contentItems) ? result.contentItems : []
        const contentItems = items.flatMap((item) =>
          record(item) && item.type === 'inputText' && typeof item.text === 'string'
            ? [{ type: 'inputText', text: item.text }]
            : []
        )
        const unsupported = items.length > 0 && !contentItems.length
        const success = record(result) && result.success === true && !unsupported
        if (!success && !contentItems.length) {
          contentItems.push({
            type: 'inputText',
            text: unsupported ? 'Tool returned no text' : 'Tool call failed'
          })
        }
        call.claim?.save?.({ success, contentItems })
        return { id: call.wireId, result: { success, contentItems } }
      }
      if (method === 'initialize' && !initialized) {
        initialized = true
        return {
          id,
          method,
          params: {
            clientInfo: { name: 'roan_desktop', version: '1' },
            capabilities: { experimentalApi: true }
          }
        }
      }
      if (
        (method === 'thread/start' || method === 'thread/resume') &&
        notified &&
        opening === undefined
      ) {
        opening = id
        if (method === 'thread/resume' && typeof params.threadId === 'string') {
          desktop = params.threadId
        }
        const dynamicTools = toolSpecs(params.dynamicTools)
        for (const tool of dynamicTools) {
          offered.add(tool.name)
        }
        // continue_from was already resolved on creation. The new lease always opens a fresh
        // worker thread and the IDE keeps using the identity proven by its session journal.
        return {
          id,
          method: 'thread/start',
          params: {
            developerInstructions: plain(instructions || params.developerInstructions, 65536),
            dynamicTools
          }
        }
      }
      if (remote && params.threadId === desktop) {
        if (method === 'turn/start') {
          try {
            const input = await turnInput(params.input, cwd, prompts, attachmentRoot)
            const model =
              catalog && typeof params.model === 'string'
                ? liveModelId(catalog, params.model)
                : params.model
            const effort =
              catalog && typeof params.effort === 'string'
                ? liveEffort(catalog, params.effort)
                : params.effort
            return {
              id,
              method,
              params: {
                threadId: remote,
                input,
                ...(typeof model === 'string' && model ? { model } : {}),
                ...(typeof effort === 'string' && effort ? { effort } : {})
              }
            }
          } catch {
            local({ id, error: { code: -32602, message: 'Unsupported local attachment' } })
            return
          }
        }
        if (method === 'turn/interrupt' && turn && params.turnId === turn) {
          return { id, method, params: { threadId: remote, turnId: turn } }
        }
      }
      local({
        id,
        error: {
          code: method === 'turn/interrupt' ? -32600 : -32601,
          message: 'Unsupported live request'
        }
      })
      return undefined
    },
    output(message) {
      const { id, method, params, result } = message
      if (
        record(result) &&
        id === opening &&
        opening !== undefined &&
        record(result.thread) &&
        typeof result.thread.id === 'string'
      ) {
        remote = result.thread.id
        desktop ??= remote
        result.thread.id = desktop
      }
      if (record(result) && record(result.turn) && typeof result.turn.id === 'string') {
        turn = result.turn.id
      }
      if (method === undefined) {
        return message
      }
      if (!record(params)) {
        return
      }
      if (
        method === 'thread/started' &&
        record(params.thread) &&
        typeof params.thread.id === 'string'
      ) {
        params.thread.id = desktop ?? params.thread.id
      }
      if (params.threadId !== undefined) {
        if (!remote || params.threadId !== remote) {
          return
        }
        params.threadId = desktop
      }
      if (method === 'turn/started' && record(params.turn) && typeof params.turn.id === 'string') {
        turn = params.turn.id
      }
      if (method === 'turn/completed') {
        reset('idle')
      }
      if (id !== undefined) {
        if (
          method !== 'item/tool/call' ||
          !rpcId(id) ||
          !turn ||
          params.turnId !== turn ||
          !desktop ||
          params.threadId !== desktop ||
          typeof params.tool !== 'string' ||
          !offered.has(params.tool) ||
          [...pending.values()].some((call) => call.wireId === id)
        ) {
          return
        }
        const claim = receipts.claim('roan_local', params.tool, params.arguments ?? {})
        if (claim?.repeated) {
          const failure = { success: false, contentItems: [{ type: 'inputText', text: uncertain }] }
          respond({ id, result: claim.result ?? failure })
          return
        }
        const token = randomUUID()
        pending.set(token, { wireId: id, claim })
        return { ...message, id: token }
      }
      return message
    }
  }
}
