import { imageBlock, plain, record, toolSpecs } from './live-protocol.ts'
import type { Claim } from './tool-receipts.ts'

type Json = Record<string, unknown>
export type Call = { id: unknown; method: string; remoteId: string; claim?: Claim }

function toolResult(value: Json) {
  const content: Json[] = []
  for (const part of Array.isArray(value.content) ? value.content : []) {
    if (!record(part)) {
      continue
    }
    if (part.type === 'text' && typeof part.text === 'string') {
      content.push({ type: 'text', text: part.text })
    } else if (part.type === 'image') {
      const image = imageBlock(part)
      if (image) {
        content.push(image)
      }
    }
  }
  return { content, isError: value.isError === true }
}

export function claudeToolReply(requestId: string, body: Json, call: Call) {
  const envelope = {
    type: 'control_response',
    response: { subtype: 'success', request_id: requestId }
  }
  if (call.method === 'notifications/initialized') {
    // Claude Code waits for an explicit response object before requesting tools/list.
    return { ...envelope, response: { ...envelope.response, response: {} } }
  }
  const rpc = record(body.response) ? body.response.mcp_response : null
  if (!record(rpc) || rpc.id !== call.id) {
    if (body.subtype !== 'error') {
      return undefined
    }
    return {
      type: 'control_response',
      response: {
        subtype: 'error',
        request_id: requestId,
        error: 'Local tool request failed'
      }
    }
  }
  const message: Json = { jsonrpc: '2.0', id: call.id }
  if (record(rpc.error)) {
    message.error = { code: -32000, message: 'Local tool request failed' }
  } else if (record(rpc.result)) {
    const result = rpc.result
    if (call.method === 'tools/list') {
      message.result = { tools: toolSpecs(result.tools) }
    } else if (call.method === 'initialize') {
      const server = record(result.serverInfo) ? result.serverInfo : {}
      message.result = {
        protocolVersion: plain(result.protocolVersion, 32),
        serverInfo: { name: plain(server.name, 128), version: plain(server.version, 128) },
        capabilities: { tools: {} }
      }
    } else {
      const content = toolResult(result)
      call.claim?.save?.(content)
      message.result = content
    }
  } else {
    return undefined
  }
  return { ...envelope, response: { ...envelope.response, response: { mcp_response: message } } }
}
