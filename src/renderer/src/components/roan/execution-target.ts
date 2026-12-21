import type { ExecutionHostId } from '../../../../shared/execution-host/execution-host'
import type { TuiAgent } from '../../../../shared/agent-launch/catalog/tui-agent'
import type { RoanAuthStatus, RoanTaskDetail } from '../../../../shared/roan/types'
import type { Scope } from './project-chat'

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

// reviewOwner already binds the normalized server URL and signed-in email.
// Never serialize workspace IDs (they contain paths), files or draft state.
function preferenceKey(scope: Scope): string {
  return 'roan.chat.location.v1.' + JSON.stringify([scope.expectedOwner, scope.project])
}

export function initialMode(scope: Scope, parent: string | null): Mode {
  if (parent || !scope.expectedOwner || !scope.project) return 'pool'
  try {
    const saved = window.localStorage.getItem(preferenceKey(scope))
    if (saved === 'local' || saved === 'ssh') return saved
  } catch { /* Storage may be disabled. */ }
  return 'pool'
}

export function rememberMode(scope: Scope, mode: Mode): void {
  if (!scope.expectedOwner || !scope.project) return
  try {
    window.localStorage.setItem(preferenceKey(scope), mode)
  } catch { /* Keep the current choice in the open composer. */ }
}

export function poolInfo(task?: RoanTaskDetail | null, source?: RoanAuthStatus['source']): string {
  const report = task?.exec_model as { models?: unknown; adapter?: unknown } | undefined
  const models = Array.isArray(report?.models)
    ? report.models.filter((m): m is string => typeof m === 'string' && Boolean(m.trim()))
    : []
  const agent = task?.adapter || (typeof report?.adapter === 'string' && report.adapter)
  return [
    task?.worker_label || task?.worker_id || '由池分配',
    agent || '执行器由调度中心选择',
    models.join('、') || '模型未上报',
    source === 'keychain' ? 'ROAN 账号（钥匙串）' : source === 'env' ? 'ROAN 账号（环境变量）' : '当前 ROAN 账号'
  ].join(' · ')
}

export function sameDestination(a: Destination, b: Destination): boolean {
  return a.mode === b.mode && a.hostId === b.hostId && a.host === b.host &&
    a.workspace === b.workspace && a.folderId === b.folderId &&
    a.path === b.path && a.generation === b.generation
}

export function validDestination(target: Destination): boolean {
  return Boolean(target.workspace && target.path.trim() && target.host.trim() &&
    (target.mode === 'local' ? target.hostId === 'local'
      : target.mode === 'ssh' && /^runtime:.+/.test(target.hostId)))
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
  if (!validDestination(target) || !live()) return 'failed'
  const check = await port.check()
  if (!check || !sameDestination(check, target) || check.agent !== target.agent ||
      check.model !== target.model || !live() || !port.activate() || !live()) return 'failed'
  let issued = false
  try {
    const outcome = await port.start(() => {
      if (issued || !live()) return false
      issued = true
      return true
    })
    return issued || outcome === 'failed' ? outcome : 'unknown'
  } catch {
    return issued ? 'unknown' : 'failed'
  }
}
