import { createHash } from 'node:crypto'
import { z } from 'zod'
import { automationWebhookTrigger } from '../../shared/automation-event-triggers'
import type { Automation } from '../../shared/automations/automation-definition'
import { hookIdOfRule } from '../../shared/connector-webhook-contract'
import type { WebhookEnvelope } from '../../shared/connector-webhook-routes'
import {
  matchesWebhookCall,
  webhookBodyFits,
  webhookCallSubject
} from '../../../cloud/packages/connector-contract/src/webhook-matcher'

export const remoteId = z.string().regex(/^[A-Za-z0-9_-]{1,128}$/)
const delivery = z.object({
  callId: remoteId,
  hookId: remoteId,
  automationId: z.string(),
  botId: z.string(),
  event: z.string().max(512),
  project: z.string(),
  adapter: z.enum(['generic', 'github', 'linear']),
  receivedAt: z.string(),
  payload: z.record(z.string(), z.unknown())
})

// The local automation and call-file formats have fixed, shorter identifiers.
export function localId(kind: 'hook' | 'call', id: string) {
  const digest = createHash('sha256').update(id).digest('hex')
  return kind === 'hook' ? 'wh_' + digest.slice(0, 16) : 'call_' + digest.slice(0, 20)
}

export type SiteEvent = {
  callId: string
  automationId: string
  triggerId: string
  epoch: number
  occurredAt: number
  subject?: string
}

export async function collectSiteEvents(input: {
  deliveries: unknown[]
  automations: () => readonly Automation[]
  binding: (
    hookId: string
  ) => { project: string; epoch: number; remote: string; adapter?: string } | null
  current: () => boolean
  save: (event: SiteEvent, envelope: WebhookEnvelope, matched: boolean) => boolean
  acknowledge: (ids: string[]) => Promise<void>
}) {
  const ack: string[] = []
  for (const raw of input.deliveries.slice(0, 16)) {
    if (!input.current()) return
    const parsed = delivery.safeParse(raw)
    if (!parsed.success) continue
    const item = parsed.data
    if (ack.includes(item.callId)) continue
    const automation = input
      .automations()
      .find((a) => a.id === item.automationId && a.bot?.botId === item.botId)
    if (!automation?.enabled) continue
    const rule = automationWebhookTrigger(automation)
    // Changing the sender gives the site a new address, but the automation keeps its local rule.
    if (!rule) continue
    const hookId = hookIdOfRule(rule.id)
    if (!hookId) continue
    const binding = input.binding(hookId)
    if (
      !binding ||
      binding.project !== item.project ||
      binding.remote !== item.hookId ||
      (binding.adapter ?? 'generic') !== item.adapter
    )
      continue
    const receivedAt = Date.parse(item.receivedAt)
    if (!Number.isFinite(receivedAt) || !webhookBodyFits(item.payload)) continue
    const headers: Record<string, string> = { 'x-roan-event': item.event }
    if (item.adapter === 'github') headers['x-github-event'] = item.event
    const view = { headers, body: item.payload }
    const event = {
      callId: localId('call', item.callId),
      automationId: automation.id,
      triggerId: rule.id,
      epoch: binding.epoch,
      occurredAt: receivedAt,
      subject: webhookCallSubject(rule, view)
    }
    const envelope: WebhookEnvelope = {
      receivedAt,
      headers,
      contentType: 'application/json',
      truncated: false,
      body: { kind: 'json', value: item.payload }
    }
    if (input.save(event, envelope, matchesWebhookCall(rule, view))) ack.push(item.callId)
  }
  if (ack.length && input.current()) await input.acknowledge([...new Set(ack)])
}
