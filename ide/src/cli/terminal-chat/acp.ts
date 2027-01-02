import {
  acpSelectByCategory,
  acpEffortOption,
  acpListedModels,
  acpSelectChoices
} from '../../main/acp/options/acp-select-choices'
import {
  InitializeResponseSchema,
  NewSessionResponseSchema,
  SessionModelStateSchema,
  SessionNotificationSchema,
  RequestPermissionRequestSchema,
  SetSessionConfigOptionResponseSchema,
  PromptResponseSchema,
  type SessionConfigOption
} from '../../main/acp/generated/acp-protocol.generated'
import type { AcpJsonRpcPeer } from '../../main/acp/transport/acp-json-rpc-peer'

export type PickOption = (
  prompt: string,
  choices: readonly { id: string; label: string }[]
) => Promise<string | undefined>

export class LocalAcpChat {
  private id?: string
  private options: SessionConfigOption[] = []
  private legacy: ReturnType<typeof SessionModelStateSchema.parse> | null = null
  constructor(
    private peer: AcpJsonRpcPeer,
    private pick: PickOption,
    private write: (text: string) => void
  ) {}
  async start(cwd: string) {
    const init = InitializeResponseSchema.parse(
      await this.peer.request('initialize', {
        protocolVersion: 1,
        clientCapabilities: {},
        clientInfo: { name: 'roan', version: '1' }
      })
    )
    if (init.protocolVersion !== 1) {
      throw new Error(`ACP ${init.protocolVersion}`)
    }
    const session = NewSessionResponseSchema.parse(
      await this.peer.request('session/new', { cwd, mcpServers: [] })
    )
    this.id = session.sessionId
    this.options = session.configOptions ?? []
    this.legacy = SessionModelStateSchema.safeParse(session.models).data ?? null
  }
  update(method: string, params: unknown) {
    if (method !== 'session/update') {
      return
    }
    const data = SessionNotificationSchema.safeParse(params).data
    if (!data || data.sessionId !== this.id) {
      return
    }
    const u = data.update
    if (u.sessionUpdate === 'agent_message_chunk' && u.content.type === 'text') {
      this.write(u.content.text)
    }
    if (u.sessionUpdate === 'config_option_update') {
      this.options = u.configOptions
    }
  }
  async request(method: string, params: unknown) {
    if (method !== 'session/request_permission') {
      throw new Error(method)
    }
    const p = RequestPermissionRequestSchema.parse(params)
    if (p.sessionId !== this.id || !this.id) {
      throw new Error('sessionId')
    }
    const optionId = await this.pick(
      p.toolCall.title ?? p.toolCall.toolCallId,
      p.options.map((o) => ({ id: o.optionId, label: o.name }))
    )
    return { outcome: optionId ? { outcome: 'selected', optionId } : { outcome: 'cancelled' } }
  }
  async choose(name: 'model' | 'effort') {
    const option =
      name === 'model'
        ? acpSelectByCategory(this.options, 'model')
        : (acpEffortOption(this.options) ??
          this.options.find(
            (o) => o.type === 'select' && /^(?:reasoning[_-]?)?effort$/i.test(o.id)
          ))
    const select = option?.type === 'select' ? option : null
    const choices =
      name === 'model'
        ? acpListedModels(select, this.legacy)
        : select
          ? acpSelectChoices(select).map((c) => ({ id: c.value, label: c.name }))
          : []
    const value = await this.pick(select?.name ?? `/${name}`, choices)
    if (!value || !choices.some((c) => c.id === value)) {
      return
    }
    if (select) {
      const answer = await this.peer.request('session/set_config_option', {
        sessionId: this.id,
        configId: select.id,
        value
      })
      this.options = SetSessionConfigOptionResponseSchema.parse(answer).configOptions
    } else if (name === 'model') {
      await this.peer.request('session/set_model', { sessionId: this.id, modelId: value })
    }
  }
  async prompt(text: string) {
    const reply = await this.peer.request(
      'session/prompt',
      { sessionId: this.id, prompt: [{ type: 'text', text }] },
      { timeoutMs: null }
    )
    const { stopReason } = PromptResponseSchema.parse(reply)
    if (stopReason !== 'end_turn') {
      this.write(`[${stopReason}]`)
    }
  }
}
