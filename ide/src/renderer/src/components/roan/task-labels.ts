import { translate } from '@/i18n/i18n'
import type { RoanTask } from '../../../../shared/roan/types'

export function isMyTask(task: RoanTask, myName: string): boolean {
  return !!myName && typeof task.submitter === 'string' && task.submitter.trim() === myName
}

function clientLabel(task: RoanTask, t: typeof translate): string {
  const app = typeof task.client_app === 'string' && task.client_app.trim()
  if (app) return app
  const source = typeof task.source === 'string' ? task.source.trim() : ''
  switch (source) {
    case 'mcp':
      return t('roan.sourceMcp', 'Claude connector')
    case 'api':
      return t('roan.sourceApi', 'API')
    case 'cli':
      return t('roan.sourceCli', 'Command line')
    case 'admin':
      return t('roan.sourceAdmin', 'ROAN OS')
    default:
      return source || t('roan.unknown', 'Unknown')
  }
}

export function taskOrigin(task: RoanTask, myName: string, t = translate): string {
  const name = typeof task.submitter === 'string' && task.submitter.trim()
  const who = isMyTask(task, myName)
    ? t('roan.taskMe', 'Me')
    : name || t('roan.unknown', 'Unknown')
  return [who, clientLabel(task, t)].join(' · ')
}

export function statusLabel(status?: string | null, t = translate): string {
  if (!status) {
    return t('roan.unknown', 'Unknown')
  }
  switch (status) {
    case 'queued':
      return t('roan.queued', 'Queued')
    case 'leased':
      return t('roan.claimed', 'Claimed')
    case 'running':
      return t('roan.running', 'Running')
    case 'succeeded':
      return t('roan.completed', 'Completed')
    case 'failed':
      return t('roan.failed', 'Failed')
    case 'stopped':
      return t('roan.runStopped', 'Stopped')
    case 'cancelled':
      return t('roan.canceled', 'Canceled')
    default:
      return t('roan.unknown', 'Unknown')
  }
}

export function receiptLabel(type: string, t = translate): string | undefined {
  switch (type) {
    case 'addition_received':
    case 'append_received':
    case 'appended':
      return t('roan.runReceived', 'Follow-up received')
    case 'accepted':
      return t('roan.received', 'Received')
    case 'started':
      return t('roan.started', 'Started')
    case 'waiting':
      return t('roan.waiting', 'Waiting')
    case 'retry':
      return t('roan.requeued', 'Requeued')
    case 'finished':
      return t('roan.finished', 'Finished')
    case 'policy_changed':
      return t('roan.taskPolicyUpdated', 'Task policy updated')
    case 'handoff':
      return t('roan.handedOff', 'Handed off')
    case 'merge_pending':
      return t('roan.awaitingMerge', 'Awaiting merge')
    case 'merge_returned':
      return t('roan.mergeRejected', 'Merge rejected')
    default:
      return undefined
  }
}
