import { app } from 'electron'
import { createHash, randomUUID } from 'node:crypto'
import { readFile } from 'node:fs/promises'
import { join } from 'node:path'
import { activeProviderContext } from '../../shared/agent-session/conversation-context/agent-session-provider-context'
import { structuredAgentSessionPayloadFingerprint } from '../../shared/agent-session/lifecycle/operations/structured-agent-session-mutation'
import {
  structuredAgentSessionMessageSendMutation,
  structuredAgentSessionSendBody
} from '../../shared/agent-session/requests/structured-agent-session-send-mutation'
import { claudeSessionIdForRoanSession } from '../claude/structured/lifecycle/claude-structured-session-id'
import { getStructuredAgentSessionHost } from '../native-chat/agent-session-wire/host/structured-agent-session-registry'
import type { StructuredAgentSessionHost } from '../native-chat/agent-session-wire/host/structured-agent-session-host'
import { agentSessionRecordShownName } from '../runtime/agent-session/records/agent-session-record-shown-name'
import { mintAgentSessionOperationId } from '../runtime/orchestration/mailbox/structured-pointer/structured-pointer-operation-id'
import { activeExecution } from './roan-execution-session'
import { getMeWithKey, roanRequest } from './roan-client'
import { reviewOwner } from './roan-review-comments'
import { siteAccount, type SiteAccount } from './site-account'
import { PhoneOperations } from './phone-operations'

function digest(parts: unknown[]) {
  return createHash('sha256').update(JSON.stringify(parts)).digest('hex')
}

async function liveTarget(host: StructuredAgentSessionHost, sessionId: string, owner: string) {
  const store = host.deps.store
  const record = store.getRecord(sessionId)
  if (!record || !host.isSessionTabVisible(sessionId)) return null
  const { provider } = record
  if (provider !== 'claude' && provider !== 'codex') return null
  const active = activeProviderContext(record)
  const providerId =
    provider === 'claude'
      ? (active.head?.handle.nativeId ??
        claudeSessionIdForRoanSession(
          sessionId,
          active.pendingClear ? record.providerContextBoundary?.operationId : undefined
        ))
      : sessionId
  // The live client atomically replaces this owner-scoped pointer on resume.
  const file = digest([owner, provider === 'claude' ? 'claude_code' : provider, providerId])
  const id = await readFile(join(app.getPath('userData'), 'example-project', file), 'utf8').catch(
    () => ''
  )
  if (!/^[\w-]{1,200}$/.test(id)) return null
  return {
    id,
    fence: record.lease.runtimeFence,
    title: agentSessionRecordShownName(store, record) || provider
  }
}

async function requests(host: StructuredAgentSessionHost, sessionId: string, fence: number) {
  const work = await host.currentWork(sessionId)
  return (work?.actionablePrompts() ?? [])
    .flatMap(({ body, itemId, revision }) => {
      if (body.kind !== 'approval' || body.resolution.state !== 'pending') return []
      const allow = body.options.find((option) => option.intent === 'allow_once')
      const deny = body.options.find((option) => option.intent === 'reject_once')
      if (!allow || !deny) return []
      return [
        {
          requestId: digest([sessionId, fence, itemId, revision]),
          text: (body.displayName || body.title).slice(0, 2048),
          itemId,
          expectedRevision: revision,
          allow: allow.id,
          deny: deny.id
        }
      ]
    })
    .slice(0, 16)
}

type Connection = {
  account: SiteAccount
  host: StructuredAgentSessionHost
  sessionId: string
  fence: number
  id: string
  title: string
  queue: PhoneOperations
  online: boolean
  operations: Map<string, string>
}

function current(chat: Connection) {
  const { host, account, sessionId, fence } = chat
  return (
    account.current() &&
    !activeExecution() &&
    host === getStructuredAgentSessionHost() &&
    host.loadedSessionIds().includes(sessionId) &&
    host.isSessionTabVisible(sessionId) &&
    host.deps.store.getConversation(sessionId)?.currentFence === fence
  )
}

async function sync(chat: Connection, disconnect = false) {
  const { account, host, id, sessionId, queue, fence } = chat
  const approvals = disconnect ? [] : await requests(host, sessionId, fence)
  if (!account.current() || (!disconnect && !current(chat))) return
  const ack = queue.acknowledgements()
  const res = await roanRequest<{ frames: unknown[] }>('POST', '/v1/live/' + id + '/remote/sync', {
    ...account,
    timeoutMs: 7000,
    body: {
      sessionId: queue.sessionId,
      ack,
      disconnect,
      approvals: approvals.map(({ requestId, text }) => ({ requestId, text }))
    }
  })
  if (disconnect || !current(chat)) return
  chat.online = res.ok && Array.isArray(res.data?.frames)
  if (!chat.online || !res.data) return
  queue.confirmed(ack)
  for (const op of ack) chat.operations.delete(op)
  for (const frame of res.data.frames) {
    await queue.receive(frame, async (action, operation) => {
      if (!current(chat)) return false
      const clientOperationId =
        chat.operations.get(operation) ?? mintAgentSessionOperationId(Date.now())
      chat.operations.set(operation, clientOperationId)
      const identity = { sessionId, clientOperationId, expectedRuntimeFence: fence }
      const caller = {
        callerKey: 'phone:' + queue.sessionId,
        clientKind: 'mobile',
        userClient: 'mobile'
      } as const
      if (action.type === 'remote.message') {
        const send = structuredAgentSessionMessageSendMutation({
          ...identity,
          delivery: 'queue-if-active',
          body: structuredAgentSessionSendBody(action.text, [])
        })
        return (await host.send(caller, { ...send, userSend: true })).ok
      }
      const prompt = (await requests(host, sessionId, fence)).find(
        (p) => p.requestId === action.requestId
      )
      if (!prompt || !current(chat)) return false
      const fields = {
        itemId: prompt.itemId,
        expectedRevision: prompt.expectedRevision,
        optionId: prompt[action.decision]
      }
      return (
        await host.respondToPrompt(caller, {
          kind: 'approval',
          ...fields,
          envelope: {
            ...identity,
            payloadFingerprint: structuredAgentSessionPayloadFingerprint({
              sessionId,
              method: 'agentSession.respondTo:approval',
              fields
            })
          }
        })
      ).ok
    })
  }
}

const connected = new Map<string, Connection>()
let stopped = false
let running: Promise<void> | undefined
let identity: { account: SiteAccount; owner: string; review?: string } | undefined

async function refresh() {
  const host = getStructuredAgentSessionHost()
  const ids = !stopped && !activeExecution() ? (host?.loadedSessionIds() ?? []) : []
  const account = ids.length || connected.size ? await siteAccount() : null
  if (!account || !identity?.account.current() || identity.account.key !== account.key) {
    identity = undefined
    connected.clear()
    if (account) {
      const me = await getMeWithKey(account.key, account.baseUrl)
      if (!me.ok || !me.data || !account.current()) return
      identity = {
        account,
        review: reviewOwner(account.baseUrl, me.data.email),
        owner: JSON.stringify([account.baseUrl, me.data.email, me.data.name])
      }
    }
  }
  for (const [sessionId, chat] of connected) {
    if (!current(chat)) {
      connected.delete(sessionId)
      if (account?.key === chat.account.key) void sync(chat, true).catch(() => {})
    }
  }
  if (!host || !account || !identity || stopped) return
  const { owner } = identity
  await Promise.allSettled(
    ids.map(async (sessionId) => {
      const target = await liveTarget(host, sessionId, owner)
      let chat = connected.get(sessionId)
      if (chat && (chat.id !== target?.id || chat.fence !== target.fence)) {
        connected.delete(sessionId)
        await sync(chat, true)
        chat = undefined
      }
      if (!target || !account.current() || stopped) return
      if (!chat) {
        chat = {
          ...target,
          account,
          host,
          sessionId,
          online: false,
          queue: new PhoneOperations(randomUUID()),
          operations: new Map()
        }
        connected.set(sessionId, chat)
      }
      await sync(chat)
    })
  )
}

function tick() {
  running ??= refresh()
    .catch(() => {})
    .finally(() => {
      running = undefined
    })
  return running
}

export function startPhoneChats() {
  const timer = setInterval(tick, 10000)
  timer.unref()
  app.once('before-quit', () => {
    stopped = true
    clearInterval(timer)
    for (const chat of connected.values()) void sync(chat, true).catch(() => {})
    connected.clear()
  })
}

export async function phoneChats(owner: string) {
  await tick()
  if (!owner || owner !== identity?.review) return []
  return Array.from(connected.values())
    .filter((chat) => chat.online && current(chat))
    .map(({ id, title }) => ({ id, title }))
}
