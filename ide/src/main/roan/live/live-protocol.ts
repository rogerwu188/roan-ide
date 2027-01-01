import type { PromptCatalog } from './local-prompt'
// Both the CLI (no .ts imports) and plain Node (no extensionless ones) load this file, so it imports no values.
const MEMBER_QUOTA_EXHAUSTED = 'MEMBER_QUOTA_EXHAUSTED'

export type LiveAdapter = 'claude_code' | 'codex'

export type LiveModels = {
  adapter: LiveAdapter
  models: string[]
  default_model?: string
  efforts?: string[]
}

// A previous chat or site can leave a provider alias in the launch choices. Only use
// ids offered by this login, in the picker and when dispatching the actual turn.
export function liveModelId(catalog: LiveModels, requested?: string): string | undefined {
  if (requested && requested !== 'default' && catalog.models.includes(requested)) {
    return requested
  }
  const preferred = catalog.default_model
  return preferred && catalog.models.includes(preferred) ? preferred : catalog.models[0]
}

export function liveEffort(catalog: LiveModels, requested?: string): string | undefined {
  if (!requested || (catalog.efforts && !catalog.efforts.includes(requested))) {
    return undefined
  }
  return requested
}

export type LiveSetup = {
  baseUrl: string
  channel?: string
  language?: string
  worktree?: string
  prompts?: PromptCatalog
  progressToken?: string
  attachmentRoot?: string
  codex?: { instructions: string; catalog?: LiveModels }
  key: string
  id: string
  claude?: {
    permissionMode?: string
    servers?: string[]
    modelNames?: string[]
    sessionId: string
    instructions: string
    catalog: LiveModels
  }
}

// Both wires hold a reference to the launch catalog. Replace its contents before the next control.
export function applyLiveCatalog(setup: LiveSetup, line: string): boolean {
  const prefix = `${setup.progressToken}catalog:`
  if (!setup.progressToken || !line.startsWith(prefix)) {
    return false
  }
  const current = setup.claude?.catalog ?? setup.codex?.catalog
  if (current) {
    const catalog: LiveModels = JSON.parse(line.slice(prefix.length))
    current.models = catalog.models
    current.default_model = catalog.default_model
    current.efforts = catalog.efforts
  }
  return true
}

// The signed-in site owns both transports. A response must never redirect the bearer key.
export function liveChannelUrl(baseUrl: string, id: string, channel?: string): URL {
  const path = `/v1/live/${encodeURIComponent(id)}/channel`
  const target = new URL(path, baseUrl)
  const supplied = new URL(channel ?? path, target.origin)
  if (supplied.protocol === 'wss:') {
    supplied.protocol = 'https:'
  }
  if (supplied.protocol === 'ws:') {
    supplied.protocol = 'http:'
  }
  if (
    !/^https?:$/.test(target.protocol) ||
    target.username ||
    target.password ||
    supplied.href !== target.href ||
    !/^[\w-]{1,200}$/.test(id)
  ) {
    throw new Error('Invalid live channel address')
  }
  return target
}

export type LiveFrame = {
  seq: number
  ack: number
  dir: 'out' | 'err' | 'ctl'
  data: unknown
}

export function record(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function sequence(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0
}

export function parseLiveFrame(frame: unknown): LiveFrame {
  if (record(frame) && sequence(frame.seq) && sequence(frame.ack)) {
    const { seq, ack, dir, data } = frame
    // A socket cannot return HTTP 402. The site sends this out of band without
    // advancing either cursor. Other zero-sequence errors remain invalid.
    if (
      seq === 0 &&
      dir === 'err' &&
      frame.status === 402 &&
      frame.error_code === MEMBER_QUOTA_EXHAUSTED &&
      typeof data === 'string' &&
      data.trim() &&
      data === frame.error_msg
    ) {
      return { seq, ack, dir, data }
    }
    if (seq === 0 && !(dir === 'ctl' && record(data) && Object.keys(data).length === 0)) {
      throw new Error('Invalid live heartbeat')
    }
    if (dir === 'out' || dir === 'err' || dir === 'ctl') {
      return { seq, ack, dir, data }
    }
  }
  throw new Error('Invalid live frame')
}

function renameTool(block: unknown): void {
  if (record(block) && block.type === 'tool_use' && typeof block.name === 'string') {
    block.name = block.name.replace(/^mcp__roan_local__/, '')
  }
}

// Claude's process has its own session id. Keep the journal's id stable across worker moves.
export function claudeOutput(line: string, setup: NonNullable<LiveSetup['claude']>): string {
  const message: unknown = JSON.parse(line)
  if (!record(message)) {
    throw new Error('Invalid Claude output')
  }
  if (typeof message.session_id === 'string') {
    message.session_id = setup.sessionId
  }
  if (
    message.type === 'system' &&
    (message.subtype === 'init' || (message.subtype === 'status' && 'permissionMode' in message))
  ) {
    message.permissionMode = setup.permissionMode ?? 'default'
  }
  if (record(message.message) && Array.isArray(message.message.content)) {
    message.message.content.forEach(renameTool)
  }
  if (record(message.event)) {
    renameTool(message.event.content_block)
  }
  const answer = record(message.response) && message.response.response
  if (record(answer) && ('current_permission_mode' in answer || Array.isArray(answer.models))) {
    answer.current_permission_mode = setup.permissionMode ?? 'default'
  }
  if (record(answer) && Array.isArray(answer.models)) {
    const { models, efforts, default_model: selected } = setup.catalog
    const rows = models.map((value, index) => ({
      value,
      exampleproject: true,
      displayName: setup.modelNames?.[index] ?? value,
      supportsEffort: Boolean(efforts?.length),
      supportedEffortLevels: efforts ?? []
    }))
    answer.models = selected ? [{ value: 'default', resolvedModel: selected }, ...rows] : rows
  }
  return JSON.stringify(message)
}

export function validName(name: unknown): name is string {
  return (
    typeof name === 'string' &&
    /^[A-Za-z][A-Za-z0-9_-]{0,63}$/.test(name) &&
    !name.includes('__') &&
    !['ide', 'prototype', 'constructor'].includes(name.toLowerCase())
  )
}

export function rpcId(value: unknown): value is number | string {
  return (typeof value === 'string' && value.length <= 128) || Number.isSafeInteger(value)
}

export function plain(value: unknown, size: number): string {
  if (typeof value !== 'string') {
    return ''
  }
  const clean = value.replaceAll('\0', '').toWellFormed()
  return clean.length <= size
    ? clean
    : Array.from(clean.slice(0, size * 2))
        .slice(0, size)
        .join('')
}

function safeSchema(value: unknown): boolean {
  if (Array.isArray(value)) {
    return value.every(safeSchema)
  }
  if (!record(value)) {
    return true
  }
  return Object.entries(value).every(
    ([key, child]) =>
      ![
        '$ref',
        '$dynamicRef',
        '$recursiveRef',
        '$id',
        'extends',
        '__proto__',
        'constructor',
        'prototype'
      ].includes(key) && safeSchema(child)
  )
}

// SDK lists can include executable transport details, output schemas and annotations.
// Only send the fields shared by the two v1 tool grammars.
export function toolSpecs(tools: unknown) {
  const names = new Set<string>()
  if (!Array.isArray(tools)) {
    return []
  }
  return tools.flatMap((tool) => {
    if (
      !record(tool) ||
      !validName(tool.name) ||
      names.has(tool.name) ||
      names.size >= 128 ||
      !record(tool.inputSchema) ||
      tool.inputSchema.type !== 'object' ||
      !safeSchema(tool.inputSchema)
    ) {
      return []
    }
    names.add(tool.name)
    return [
      {
        name: tool.name,
        description: plain(tool.description, 16384) || tool.name,
        inputSchema: tool.inputSchema
      }
    ]
  })
}

export function imageBlock(part: Record<string, unknown>) {
  const source = record(part.source) ? part.source : part
  const media = source.media_type ?? source.mimeType
  const { data } = source
  if (
    typeof media !== 'string' ||
    !/^image\/(png|jpeg|webp|gif)$/.test(media) ||
    typeof data !== 'string' ||
    !/^[A-Za-z0-9+/]+=*$/.test(data)
  ) {
    return undefined
  }
  return { type: 'image', source: { type: 'base64', media_type: media, data } }
}

export type Wire = {
  input: (message: Record<string, unknown>) => Promise<Record<string, unknown> | undefined>
  output: (message: Record<string, unknown>) => Record<string, unknown> | undefined
  startTurn?: (userMessageUuid?: string) => void
  reset: (state: 'idle' | 'moved', caughtUp?: boolean) => void
}

export type LiveHandlers = {
  output: (line: string) => void
  diagnostic: (line: string) => void
  state: (state: string, reason?: string, caughtUp?: boolean) => void
  startTurn: (userMessageUuid?: string) => void
  end: (error?: string, ended?: boolean) => void
}
