import { translate } from '@/i18n/i18n'
import type { ExecutionHostId } from '../../../../shared/execution-host/execution-host'
import type { TuiAgent } from '../../../../shared/agent-launch/catalog/tui-agent'
import type { RoanTaskDetail } from '../../../../shared/roan/types'
import { adapterLabel } from './roan-pool-view'
import { taskModels } from './execution-model'

export type NativeMode = 'local' | 'ssh'
export type Mode = 'pool' | NativeMode
export type Destination = {
  mode: NativeMode
  hostId: ExecutionHostId
  host: string
  workspace: string
  folderId?: string
  path: string
  // In-memory only. Replacing a checkout, runtime or tunnel retires the selection.
  generation: string
}
export type Choice = { agent: TuiAgent; model?: string }
export type CheckedTarget = Destination & Choice
export type Outcome = 'sent' | 'draft' | 'failed' | 'unknown'

export function poolInfo(task?: RoanTaskDetail | null): string {
  if (!task) {
    return translate('roan.pendingSend', 'Pending send')
  }
  const { adapter, summary, legacy, requested, measured } = taskModels(task)
  const finished =
    task.finishing || ['succeeded', 'failed', 'cancelled', 'stopped'].includes(task.status)
  const showSummary = !finished || legacy || requested || measured
  return [
    task.worker_label || task.worker_id,
    adapter && adapterLabel(adapter),
    showSummary && summary
  ]
    .filter(Boolean)
    .join(' · ')
}

export function sameDestination(a: Destination, b: Destination): boolean {
  return (
    a.mode === b.mode &&
    a.hostId === b.hostId &&
    a.host === b.host &&
    a.workspace === b.workspace &&
    a.folderId === b.folderId &&
    a.path === b.path &&
    a.generation === b.generation
  )
}

export function validDestination(target: Destination): boolean {
  return Boolean(
    target.workspace &&
    target.path.trim() &&
    target.host.trim() &&
    (target.mode === 'local'
      ? target.hostId === 'local'
      : target.mode === 'ssh' && /^runtime:.+/.test(target.hostId))
  )
}

type Handoff = {
  current: () => boolean
  check: () => Promise<CheckedTarget | null>
  matches: () => boolean
  activate: () => boolean
  start: (beforeCreate: () => boolean) => Promise<Outcome>
}

// Refuse a stale confirmation even if it was valid when the picker opened.
// Nothing here has access to the pool submit API.
export async function handoff(target: CheckedTarget, port: Handoff): Promise<Outcome> {
  const live = () => port.current() && port.matches()
  if (!validDestination(target) || !live()) {
    return 'failed'
  }
  const check = await port.check()
  if (
    !check ||
    !sameDestination(check, target) ||
    check.agent !== target.agent ||
    check.model !== target.model ||
    !live() ||
    !port.activate() ||
    !live()
  ) {
    return 'failed'
  }
  let issued = false
  try {
    const outcome = await port.start(() => {
      if (issued || !live()) {
        return false
      }
      issued = true
      return true
    })
    return issued || outcome === 'failed' ? outcome : 'unknown'
  } catch {
    return issued ? 'unknown' : 'failed'
  }
}
