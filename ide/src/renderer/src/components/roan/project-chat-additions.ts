import { serverText } from './server-text'
import { translate } from '@/i18n/i18n'
import type { RoanTaskAddition } from '../../../../shared/roan/types'
import { parseRoanTimestamp } from '../../../../shared/roan/utc-time'

export function validAddition(value: RoanTaskAddition): boolean {
  return Boolean(
    value &&
    (typeof value.id === 'string' ? value.id.trim() : Number.isSafeInteger(value.id)) &&
    typeof value.prompt === 'string' &&
    ['pending', 'received', 'done', 'failed'].includes(value.state)
  )
}

// A poll can already contain the accepted message when the POST (or its retry) returns.
export function mergeAdditions(
  previous: RoanTaskAddition[] = [],
  updates: RoanTaskAddition[] = []
): RoanTaskAddition[] {
  const rows = new Map<RoanTaskAddition['id'], RoanTaskAddition>()
  const order = new Set<RoanTaskAddition['id']>()
  for (const list of [previous, updates]) {
    if (!Array.isArray(list)) {
      continue
    }
    for (const item of list) {
      if (!validAddition(item)) {
        continue
      }
      if (list === updates) {
        order.add(item.id)
      }
      const prior = rows.get(item.id)
      if (
        prior &&
        prior.state !== item.state &&
        (prior.state === 'done' || prior.state === 'failed' || item.state === 'pending')
      ) {
        continue
      }
      rows.set(item.id, item)
    }
  }
  // A complete snapshot also orders messages first seen on another device.
  // A single POST response or a lagging snapshot must keep locally accepted messages.
  const messages =
    order.size === rows.size ? [...order].map((id) => rows.get(id)!) : [...rows.values()]
  if (messages.every((item) => Number.isFinite(parseRoanTimestamp(item.created_at)))) {
    messages.sort((a, b) => parseRoanTimestamp(a.created_at) - parseRoanTimestamp(b.created_at))
  }
  return messages
}

export function additionStatus(message: RoanTaskAddition): string {
  switch (message.state) {
    case 'pending':
      return translate('roan.deliveredAwaitingProcessing', 'Delivered, awaiting processing')
    case 'received':
      return translate('roan.processing', 'Processing')
    case 'done':
      return translate('roan.replied', 'Replied')
    case 'failed':
      return translate('roan.notProcessed', 'Not processed · {{value0}}', {
        value0: serverText(message, 'reason') || translate('roan.unknownReason', 'Unknown reason')
      })
  }
}
