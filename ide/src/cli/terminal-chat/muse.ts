import { randomUUID } from 'node:crypto'
import { z } from 'zod'
import type { AcpJsonRpcPeer } from '../../main/acp/transport/acp-json-rpc-peer'
import type { PickOption } from './acp'

const catalog = z.object({
  activeModelId: z.string().nullish(),
  defaultModelId: z.string().nullish(),
  models: z.array(
    z.object({
      modelId: z.string(),
      providerId: z.string().nullish(),
      profileId: z.string().nullish(),
      displayLabel: z.string().nullish(),
      isContributorModel: z.boolean().optional(),
      reasoningEffortVariants: z.array(z.object({ effort: z.string() })).nullish()
    })
  )
})
const event = z.object({
  sessionId: z.string(),
  turnId: z.string().optional(),
  terminal: z.string().optional(),
  error: z.object({ message: z.string() }).nullish(),
  item: z.object({ kind: z.string(), text: z.string().optional() }).optional()
})

export class LocalMuseChat {
  private sessionId?: string
  private models: z.infer<typeof catalog>['models'] = []
  private modelId?: string
  private effort?: string
  private current?: { fail: (e: Error) => void; finish: () => void; turnId?: string }
  constructor(
    private peer: AcpJsonRpcPeer,
    private pick: PickOption,
    private write: (text: string) => void
  ) {}
  async start(cwd: string) {
    const init = await this.peer.request('initialize', {
      clientInfo: { name: 'roan', version: '1.0.0' },
      capabilities: { experimentalApi: true, userInputDialogs: false, requestedCapabilities: [] }
    })
    z.object({ protocolVersion: z.literal(1) }).parse(init)
    await this.peer.notify('initialized', {})
    const list = catalog.parse(await this.peer.request('model/list', {}))
    this.models = list.models.filter((m) => !m.isContributorModel)
    const session = z
      .object({
        session: z.object({
          sessionId: z.string(),
          model: z.object({ modelId: z.string() }).nullish()
        })
      })
      .parse(
        await this.peer.request('session/start', { commandId: randomUUID(), workspaceRoot: cwd })
      )
    this.sessionId = session.session.sessionId
    this.modelId =
      session.session.model?.modelId ?? list.activeModelId ?? list.defaultModelId ?? undefined
  }
  async choose(name: 'model' | 'effort') {
    if (name === 'model') {
      const choice = await this.pick(
        '/model',
        this.models.map((m) => ({ id: m.modelId, label: m.displayLabel ?? m.modelId }))
      )
      if (choice && choice !== this.modelId) {
        const found = this.models.find((m) => m.modelId === choice)
        await this.peer.request('session/setModel', {
          sessionId: this.sessionId,
          commandId: randomUUID(),
          model: {
            modelId: choice,
            providerId: found?.providerId ?? undefined,
            profileId: found?.profileId ?? undefined,
            displayLabel: found?.displayLabel ?? undefined
          }
        })
        this.modelId = choice
        this.effort = undefined
      }
    } else {
      const levels =
        this.models.find((m) => m.modelId === this.modelId)?.reasoningEffortVariants ?? []
      this.effort =
        (await this.pick(
          '/effort',
          levels.map((v) => ({ id: v.effort, label: v.effort }))
        )) ?? this.effort
    }
  }
  request(method: string, _params: unknown): never {
    throw new Error(method)
  }
  update(method: string, params: unknown) {
    if (!this.current) {
      return
    }
    const data = event.safeParse(params).data
    if (
      !data ||
      data.sessionId !== this.sessionId ||
      (this.current.turnId && this.current.turnId !== data.turnId)
    ) {
      return
    }
    if (method === 'item/completed' && data.item?.kind === 'agentMessage' && data.item.text) {
      this.write(data.item.text)
    }
    if (method === 'turn/completed') {
      if (data.terminal === 'completed') {
        this.current.finish()
      } else {
        this.current.fail(new Error(data.error?.message ?? data.terminal ?? method))
      }
    }
  }
  close() {
    this.current?.fail(new Error('MSP EOF'))
  }
  async prompt(text: string) {
    const result = Promise.withResolvers<void>()
    this.current = { finish: result.resolve, fail: result.reject }
    try {
      const request = this.peer
        .request('turn/start', {
          sessionId: this.sessionId,
          commandId: randomUUID(),
          input: [{ type: 'text', text }],
          ifBusy: 'queue',
          reasoningEffort: this.effort
        })
        .then((response) => {
          if (this.current) {
            this.current.turnId = z.object({ turnId: z.string().optional() }).parse(response).turnId
          }
        })
      await Promise.all([request, result.promise])
    } finally {
      this.current = undefined
    }
  }
}
