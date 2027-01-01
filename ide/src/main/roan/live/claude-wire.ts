import { claudeToolReply, type Call } from './claude-tool-reply.ts'
import { localPrompt, type PromptCatalog } from './local-prompt.ts'
import { randomUUID } from 'node:crypto'
import {
  claudeOutput,
  imageBlock,
  liveModelId,
  plain,
  record,
  rpcId,
  validName,
  type LiveSetup,
  type Wire
} from './live-protocol.ts'
import { toolReceipts, uncertain, type Claim } from './tool-receipts.ts'

type Json = Record<string, unknown>
const methods = ['initialize', 'notifications/initialized', 'tools/list', 'tools/call']

async function prompt(content: unknown, cwd?: string, prompts?: PromptCatalog) {
  const parts: Json[] = []
  const expand = localPrompt(cwd, 'claude', prompts)
  for (const item of typeof content === 'string'
    ? [{ type: 'text', text: content }]
    : Array.isArray(content)
      ? content
      : []) {
    if (!record(item)) {
      throw new Error('Invalid user message')
    }
    if (item.type === 'image') {
      const image = imageBlock(item)
      if (!image) {
        throw new Error('Invalid inline image')
      }
      parts.push(image)
      continue
    }
    if (item.type !== 'text' || typeof item.text !== 'string') {
      throw new Error('Unsupported attachment')
    }
    parts.push({ type: 'text', text: await expand(item.text) })
  }
  if (!parts.length) {
    throw new Error('Empty prompt')
  }
  return parts.length === 1 && parts[0]?.type === 'text' ? parts[0].text : parts
}

export function claudeWire(
  setup: NonNullable<LiveSetup['claude']>,
  cwd: string | undefined,
  local: (message: Json) => void,
  respond: (message: Json) => void,
  prompts?: PromptCatalog
): Wire {
  const pending = new Map<string, Call>()
  setup = { ...setup }
  const receipts = toolReceipts()
  const servers = new Set<string>()
  const submitted = new Map<string, unknown>()
  let initialization: { id: string; settled: boolean } | undefined
  let active = false
  let activeUserUuid: string | undefined
  return {
    startTurn(uuid) {
      active = true
      activeUserUuid = uuid
    },
    reset(state, caughtUp) {
      receipts.reset(state)
      if (state === 'idle') {
        // A parked worker needs the first turn to wake up. Use only the site's catalog until then.
        if (caughtUp && initialization && !initialization.settled && !active) {
          initialization.settled = true
          const response = {
            request_id: initialization.id,
            subtype: 'success',
            response: { models: [] }
          }
          local(
            JSON.parse(claudeOutput(JSON.stringify({ type: 'control_response', response }), setup))
          )
        }
        active = false
        if (activeUserUuid) {
          submitted.delete(activeUserUuid)
        }
        activeUserUuid = undefined
      }
      for (const id of pending.keys()) {
        local({ type: 'control_cancel_request', request_id: id })
      }
      pending.clear()
    },
    async input(message) {
      if (message.type === 'user' && record(message.message)) {
        try {
          const content = await prompt(message.message.content, cwd, prompts)
          const uuid = typeof message.uuid === 'string' ? plain(message.uuid, 128) : undefined
          if (uuid) {
            submitted.set(uuid, message.message.content)
          }
          return {
            type: 'user',
            message: { role: 'user', content },
            ...(uuid ? { uuid } : {})
          }
        } catch (error) {
          const reason = error instanceof Error ? error.message : 'Invalid local attachment'
          local({
            type: 'result',
            subtype: 'error_during_execution',
            session_id: setup.sessionId,
            is_error: true,
            errors: [reason],
            result: reason
          })
          return
        }
      }
      if (message.type === 'control_response' && record(message.response)) {
        const id = message.response.request_id
        if (typeof id !== 'string') {
          return
        }
        const call = pending.get(id)
        if (!call) {
          return
        }
        const result = claudeToolReply(call.remoteId, message.response, call)
        if (result) {
          pending.delete(id)
        }
        return result
      }
      const { request_id, request } = message
      if (
        message.type !== 'control_request' ||
        typeof request_id !== 'string' ||
        !record(request)
      ) {
        return
      }
      const control = { type: 'control_request', request_id }
      if (request.subtype === 'initialize' && !initialization) {
        initialization = { id: request_id, settled: false }
        for (const name of setup.servers ?? []) {
          if (validName(name) && servers.size < 16) {
            servers.add(name)
          }
        }
        return {
          ...control,
          request: {
            subtype: 'initialize',
            sdkMcpServers: [...servers],
            appendSystemPrompt: plain(setup.instructions, 65536)
          }
        }
      }
      if (request.subtype === 'set_model') {
        const model = request.model === 'default' ? null : (request.model ?? null)
        if (
          model === null ||
          (typeof model === 'string' && model.length > 0 && model.length <= 128)
        ) {
          const selected = model === null ? null : liveModelId(setup.catalog, model)
          return { ...control, request: { subtype: 'set_model', model: selected } }
        }
      }
      // The session's permission ladder owns this selection. Nothing on the worker
      // may change how the IDE authorizes local tools.
      if (
        request.subtype === 'set_permission_mode' &&
        typeof request.mode === 'string' &&
        ['default', 'acceptEdits', 'auto', 'bypassPermissions', 'plan', 'dontAsk'].includes(
          request.mode
        )
      ) {
        setup.permissionMode = request.mode
        local({
          type: 'system',
          subtype: 'status',
          status: null,
          uuid: randomUUID(),
          session_id: setup.sessionId,
          permissionMode: request.mode
        })
        local({
          type: 'control_response',
          response: { request_id, subtype: 'success', response: {} }
        })
        return
      }
      if (request.subtype === 'interrupt') {
        if (active) {
          return { ...control, request: { subtype: 'interrupt' } }
        }
        local({
          type: 'control_response',
          response: { request_id, subtype: 'success', response: {} }
        })
        return
      }
      // Unsupported SDK controls are settled here. They cannot change a worker's permissions.
      local({
        type: 'control_response',
        response: { request_id, subtype: 'error', error: 'Unsupported live control' }
      })
      return undefined
    },
    output(message) {
      if (
        initialization &&
        message.type === 'control_response' &&
        record(message.response) &&
        message.response.request_id === initialization.id
      ) {
        if (initialization.settled) {
          return
        }
        initialization.settled = true
      }
      // Echo the original prompt before its first confirmed output, without expanded file contents.
      if (activeUserUuid && submitted.has(activeUserUuid)) {
        if (message.type === 'user' && message.uuid === activeUserUuid) {
          submitted.delete(activeUserUuid)
        } else if (message.type === 'stream_event' || message.type === 'assistant') {
          local({
            type: 'user',
            uuid: activeUserUuid,
            session_id: setup.sessionId,
            parent_tool_use_id: null,
            isReplay: true,
            message: { role: 'user', content: submitted.get(activeUserUuid) }
          })
          submitted.delete(activeUserUuid)
        }
      }
      if (message.type === 'result' && message.parent_tool_use_id == null) {
        // The worker rebuilds the user message without its desktop UUID. Only one turn is in flight.
        if (activeUserUuid) {
          submitted.delete(activeUserUuid)
          if (!message.user_message_uuid && !message.user_message_uuids) {
            message = { ...message, user_message_uuid: activeUserUuid }
          }
        }
        active = false
        activeUserUuid = undefined
      }
      if (message.type === 'control_request') {
        const { request_id, request } = message
        if (
          typeof request_id !== 'string' ||
          !record(request) ||
          [...pending.values()].some((call) => call.remoteId === request_id) ||
          request.subtype !== 'mcp_message' ||
          typeof request.server_name !== 'string' ||
          !servers.has(request.server_name) ||
          !record(request.message)
        ) {
          return
        }
        const { method, id } = request.message
        if (
          typeof method !== 'string' ||
          !methods.includes(method) ||
          (method !== 'notifications/initialized' && !rpcId(id))
        ) {
          return
        }
        let claim: Claim | undefined
        if (method === 'tools/call') {
          const { params } = request.message
          if (!active || !record(params) || !validName(params.name)) {
            return
          }
          claim = receipts.claim(request.server_name, params.name, params.arguments ?? {})
          if (claim?.repeated) {
            const result = claim.result ?? {
              isError: true,
              content: [{ type: 'text', text: uncertain }]
            }
            const mcp_response = { id, jsonrpc: '2.0', result }
            respond({
              type: 'control_response',
              response: {
                request_id,
                subtype: 'success',
                response: { mcp_response }
              }
            })
            return
          }
        }
        const token = randomUUID()
        pending.set(token, { method, id, remoteId: request_id, claim })
        return { ...message, request_id: token }
      }
      return JSON.parse(claudeOutput(JSON.stringify(message), setup))
    }
  }
}
