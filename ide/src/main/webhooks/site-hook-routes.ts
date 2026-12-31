import { readFileSync, readdirSync, rmSync, statSync } from 'node:fs'
import { join } from 'node:path'
import { z } from 'zod'
import { writeSecureFile } from '../../shared/secure-storage/secure-file'
import { WebhookEnvelope, WebhookView } from '../../shared/connector-webhook-routes'
import type { WebhookAdapterId } from '../../shared/connector-webhook-contract'
import type { WebhookSecretParams } from '../../shared/rpc-contract/webhooks-params'
import type { SiteAccount } from '../roan/site-account'
import type { ConnectorResult } from '../connector-cloud/connector-cloud-request'
import type { WebhookCloudCalls } from './webhook-cloud-routes'
import { localId, remoteId } from './site-hook-inbox'
import { WEBHOOK_LEDGER_RETENTION_MS } from './webhook-host-ledger'

const root = '/v1/connector/webhooks'
const senders = ['generic', 'github', 'linear'] as const
type Sender = (typeof senders)[number]
const remoteHook = z.object({
  hookId: remoteId,
  botId: z.string(),
  automationId: z.string().nullable(),
  project: z.string(),
  state: z.enum(['live', 'paused']),
  adapter: z.enum(senders),
  epoch: z.number().int(),
  url: z.string(),
  secret: z.string().optional(),
  pendingCalls: z.number().int()
})
const binding = z.object({
  remote: remoteId,
  adapter: z.enum(senders).optional(),
  offset: z.number().int().nonnegative().optional(),
  operation: z.string().optional(),
  project: z.string(),
  epoch: z.number().int(),
  secret: z.string().optional()
})
const inbox = z.object({
  hookId: z.string(),
  envelope: WebhookEnvelope.optional(),
  ignored: z.boolean()
})
type Cipher = { encryptString: (text: string) => Buffer; decryptString: (bytes: Buffer) => string }
class Refused extends Error {
  constructor(readonly status: number) {
    super('Site callback unavailable')
  }
}

export class SiteHookRoutes {
  constructor(
    readonly directory: string,
    readonly account: SiteAccount,
    private readonly cipher: Cipher,
    private readonly project: () => Promise<string>
  ) {}

  private readonly changing = new Set<string>()
  private enabled: Sender[] = []

  async discover() {
    const info = z
      .object({ version: z.literal(1), adapters: z.array(z.string()) })
      .parse(await this.request('/v1/connector'))
    this.enabled = senders.filter((sender) => info.adapters.includes(sender))
    return this.enabled.includes('generic')
  }

  adapters(): WebhookAdapterId[] {
    return this.enabled.map((sender) => (sender === 'generic' ? 'standard' : sender))
  }

  async request(path: string, method = 'GET', body?: unknown): Promise<unknown> {
    if (!this.account.current() || !path.startsWith('/v1/connector')) throw new Refused(401)
    const url = new URL(path, this.account.baseUrl)
    if (url.origin !== this.account.baseUrl) throw new Refused(400)
    const response = await fetch(url.href, {
      method,
      redirect: 'error',
      signal: AbortSignal.timeout(12000),
      headers: { Authorization: 'Bearer ' + this.account.key, 'Content-Type': 'application/json' },
      body: JSON.stringify(body)
    })
    if (!response.ok) throw new Refused(response.status)
    const data = response.status === 204 ? null : await response.json()
    if (!this.account.current()) throw new Refused(401)
    return data
  }

  private file(id: string) {
    if (!/^(?:wh_[a-f0-9]{16}|call_[a-f0-9]{20})$/.test(id)) throw new Refused(404)
    return join(this.directory, id + '.bin')
  }

  private read(id: string): unknown {
    if (!this.account.current()) throw new Refused(401)
    try {
      return JSON.parse(
        this.cipher.decryptString(Buffer.from(readFileSync(this.file(id), 'utf8'), 'base64'))
      )
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code === 'ENOENT') return null
      throw new Refused(503)
    }
  }

  private save(id: string, data: unknown) {
    if (
      !this.account.current() ||
      !writeSecureFile(
        this.file(id),
        this.cipher.encryptString(JSON.stringify(data)).toString('base64'),
        { ownerOnly: true, durable: true, shouldPublish: this.account.current }
      )
    )
      throw new Refused(503)
  }

  binding(id: string) {
    return binding.nullable().parse(this.read(id))
  }
  private path(id: string) {
    const link = this.binding(id)
    if (!link) throw new Refused(404)
    return root + '/' + link.remote
  }
  private checkUrl(raw: string) {
    const url = new URL(raw, this.account.baseUrl)
    if (
      url.origin !== this.account.baseUrl ||
      url.username ||
      url.password ||
      url.search ||
      url.hash ||
      !/^\/(?:v1\/)?hooks\/[\w-]+$/.test(url.pathname)
    )
      throw new Refused(400)
    return url.href
  }
  private view(data: unknown, local?: string, replacing?: { previous: string; operation: string }) {
    const hook = remoteHook.parse(data)
    const id = local ?? localId('hook', hook.hookId)
    const previous = this.binding(id)
    if (
      local &&
      (previous?.remote !== (replacing?.previous ?? hook.hookId) ||
        previous?.project !== hook.project)
    )
      throw new Refused(404)
    if (!local && previous && previous.remote !== hook.hookId) throw new Refused(409)
    this.checkUrl(hook.url)
    // Generations are monotonic for the local rule even if a replacement starts at epoch one.
    const offset =
      replacing && previous?.remote !== hook.hookId
        ? (previous?.epoch ?? 0)
        : (previous?.offset ?? 0)
    const epoch = hook.epoch + offset
    if (previous && epoch < previous.epoch) throw new Refused(409)
    const view = WebhookView.parse({
      ...hook,
      hookId: id,
      adapter: hook.adapter === 'generic' ? 'standard' : hook.adapter,
      url: this.account.baseUrl + '/v1/hooks',
      epoch,
      keyGeneration: epoch,
      previousKeyExpiresAt: null,
      lastCall: null
    })
    if (replacing || hook.secret || previous?.epoch !== epoch)
      this.save(id, {
        remote: hook.hookId,
        project: hook.project,
        adapter: hook.adapter,
        epoch,
        offset,
        operation: replacing?.operation,
        // Linear owns its key. It is never returned by the site or saved locally.
        secret:
          hook.adapter === 'linear'
            ? undefined
            : (hook.secret ?? (previous?.epoch === epoch ? previous.secret : undefined))
      })
    return view
  }

  async reveal(id: string) {
    const hook = remoteHook.parse(await this.request(this.path(id)))
    const stored = this.binding(id)
    if (
      !stored ||
      hook.hookId !== stored.remote ||
      stored.epoch !== hook.epoch + (stored.offset ?? 0) ||
      (stored.adapter ?? 'generic') !== hook.adapter ||
      (!stored.secret && hook.adapter !== 'linear')
    )
      throw new Refused(404)
    return { url: this.checkUrl(hook.url), key: stored.secret ?? '' }
  }

  private async changeSender(id: string, body: Omit<WebhookSecretParams, 'hookId'>) {
    if (this.changing.has(id)) throw new Refused(409)
    this.changing.add(id)
    try {
      await this.discover()
      const adapter = body.adapter === 'standard' ? 'generic' : body.adapter
      if (!this.adapters().includes(body.adapter)) throw new Refused(400)
      const { operationId, generate, secret } = body
      if (
        generate
          ? adapter === 'linear' || secret !== undefined
          : !secret || secret.trim().length < 16 || secret.length > 1024
      )
        throw new Refused(400)
      const link = this.binding(id)
      if (!link) throw new Refused(404)
      if (link.operation === operationId) {
        if (link.adapter !== adapter) throw new Refused(409)
        return { secret: generate ? link.secret : undefined }
      }
      const path = this.path(id)
      const current = remoteHook.parse(await this.request(path))
      if (
        current.hookId !== link.remote ||
        current.state !== 'paused' ||
        current.pendingCalls ||
        current.project !== link.project ||
        (link.adapter ?? 'generic') !== current.adapter ||
        current.epoch + (link.offset ?? 0) !== link.epoch ||
        !current.automationId
      )
        throw new Refused(409)
      const same = current.adapter === adapter
      const next = remoteHook.parse(
        await this.request(same ? path + '/rotate' : root, 'POST', {
          operationId,
          secret,
          ...(same
            ? { stopNow: false }
            : {
                adapter,
                botId: current.botId,
                project: link.project,
                automationId: current.automationId
              })
        })
      )
      if (
        next.adapter !== adapter ||
        next.project !== link.project ||
        next.botId !== current.botId ||
        next.automationId !== current.automationId ||
        same !== (next.hookId === current.hookId) ||
        (adapter !== 'linear' && !next.secret)
      )
        throw new Refused(409)
      try {
        if (!same) {
          // The site creates a live hook. Keep it paused until the owner has configured the sender.
          const paused = remoteHook.parse(
            await this.request(root + '/' + next.hookId + '/state', 'PUT', { state: 'paused' })
          )
          if (
            paused.hookId !== next.hookId ||
            paused.state !== 'paused' ||
            paused.epoch !== next.epoch
          )
            throw new Refused(409)
          next.state = paused.state
        }
        this.view(next, id, { previous: link.remote, operation: operationId })
      } catch (error) {
        // A failed pause or local write must not leave the new address accepting events.
        if (!same) await this.request(root + '/' + next.hookId, 'DELETE').catch(() => undefined)
        throw error
      }
      // Only retire the previous paused address after the replacement is durably bound.
      if (!same) await this.request(path, 'DELETE').catch(() => undefined)
      return { secret: generate ? next.secret : undefined }
    } finally {
      this.changing.delete(id)
    }
  }

  persist(callId: string, hookId: string, envelope: WebhookEnvelope, matched: boolean) {
    const seen = inbox.nullable().parse(this.read(callId))
    if (seen) return seen.hookId === hookId && !seen.ignored
    this.save(callId, { hookId, ignored: !matched, envelope: matched ? envelope : undefined })
    return matched
  }

  prune() {
    for (const name of readdirSync(this.directory)) {
      if (!/^call_[0-9a-f]{20}\.bin$/.test(name)) continue
      const path = join(this.directory, name)
      if (statSync(path).mtimeMs < Date.now() - WEBHOOK_LEDGER_RETENTION_MS)
        rmSync(path, { force: true })
    }
  }

  private async result<T>(fn: () => Promise<T>): Promise<ConnectorResult<T>> {
    try {
      if (!this.account.current()) throw new Refused(401)
      return { ok: true, value: await fn() }
    } catch (error) {
      return {
        ok: false,
        status: error instanceof Refused ? error.status : null,
        error: null,
        retryAfterMs: null
      }
    }
  }

  readonly routes: WebhookCloudCalls = {
    mint: (body) =>
      this.result(async () =>
        this.view(
          await this.request(root, 'POST', {
            ...body,
            project: await this.project(),
            adapter: 'generic'
          })
        )
      ),
    list: (botId) =>
      this.result(async () => {
        const { hooks } = z.object({ hooks: z.array(z.unknown()) }).parse(await this.request(root))
        const aliases = new Map<string, string>()
        for (const name of readdirSync(this.directory)) {
          if (!/^wh_[a-f0-9]{16}\.bin$/.test(name)) continue
          const id = name.slice(0, -4)
          const link = this.binding(id)
          if (link) aliases.set(link.remote, id)
        }
        return {
          hooks: hooks.flatMap((raw) => {
            const parsed = remoteHook.safeParse(raw)
            if (
              !parsed.success ||
              parsed.data.botId !== botId ||
              !this.enabled.includes(parsed.data.adapter)
            )
              return []
            const id = aliases.get(parsed.data.hookId)
            return id ? [this.view(parsed.data, id)] : []
          })
        }
      }),
    get: (id) => this.result(async () => this.view(await this.request(this.path(id)), id)),
    setState: (id, body) =>
      this.result(async () => {
        if (this.changing.has(id)) throw new Refused(503)
        return this.view(
          await this.request(this.path(id) + '/state', 'PUT', { state: body.state }),
          id
        )
      }),
    remove: (id) =>
      this.result(async () => {
        if (this.changing.has(id)) throw new Refused(503)
        await this.request(this.path(id), 'DELETE')
        rmSync(this.file(id), { force: true })
        return undefined
      }),
    rotate: (id, body) =>
      this.result(async () => {
        if (this.changing.has(id)) throw new Refused(409)
        const target = this.path(id)
        const pending = body.stopNow ? remoteHook.parse(await this.request(target)).pendingCalls : 0
        const changed = remoteHook.parse(await this.request(target + '/rotate', 'POST', body))
        this.view(changed, id)
        return { cancelledCalls: pending }
      }),
    reveal: (id) => this.result(async () => ({ key: (await this.reveal(id)).key })),
    setSecret: (id, body) => this.result(() => this.changeSender(id, body)),
    sample: () => null,
    calls: (id) =>
      this.result(async () => {
        const { calls } = z
          .object({
            calls: z.array(
              z.object({ callId: remoteId, receivedAt: z.string(), state: z.string() })
            )
          })
          .parse(await this.request(this.path(id) + '/calls'))
        return {
          calls: calls.map((row) => {
            const callId = localId('call', row.callId)
            const saved = inbox.nullable().parse(this.read(callId))
            return {
              kind: 'call' as const,
              callId,
              receivedAt: Date.parse(row.receivedAt),
              state: saved?.ignored ? ('ignored' as const) : ('queued' as const)
            }
          })
        }
      }),
    envelope: (id) =>
      this.result(async () => {
        const saved = inbox.nullable().parse(this.read(id))
        if (!saved?.envelope) throw new Refused(404)
        return saved.envelope
      }),
    start: (id, runId) =>
      this.result(async () => {
        const saved = inbox.nullable().parse(this.read(id))
        if (!saved?.envelope || !this.binding(saved.hookId)) throw new Refused(404)
        return { started: true as const, runId }
      })
  }
}
