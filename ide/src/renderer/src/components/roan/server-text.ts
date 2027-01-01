import { i18n, translate } from '@/i18n/i18n'
import { serviceText, serviceError } from '../../../../shared/roan/service-copy'

/** A summary can have just the code. Media can be held before the first upstream request. */
export function memberQuotaWait(data: unknown, t = translate): string {
  if (!data || typeof data !== 'object') {
    return ''
  }
  const { status, waiting_reason, queue_reason, wait_reason } = data as Record<string, unknown>
  if (
    (status !== 'queued' && status !== 'running') ||
    (waiting_reason ?? queue_reason ?? wait_reason) !== 'member_quota'
  ) {
    return ''
  }
  return (
    serviceText(data, 'wait_reason_text', i18n.language) ||
    serviceText(data, 'queue_reason_text', i18n.language) ||
    t('roan.memberQuotaWaiting', 'Waiting for quota')
  )
}

export function serverText(data: unknown, field: string): string {
  const text = serviceText(data, field, i18n.language)
  if (field === 'queue_reason_text') {
    return memberQuotaWait(data) || text
  }
  // The site also copies the quota hold into the note next to the position.
  return field === 'queue_note' && text === memberQuotaWait(data) ? '' : text
}

export function serverError(data: unknown, t = translate): string {
  return serviceError(serverText(data, 'error_code'), t) || serverText(data, 'error_msg')
}
