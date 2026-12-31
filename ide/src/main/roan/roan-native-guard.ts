import { usesPool } from './live/live-source'
import type { generatePoolText } from './roan-text-generation'
import { isRoanAgentTerminalStart } from '../../shared/roan/terminal-execution'
import { isGenerationAction, roanExecutionChannel } from '../../shared/roan/execution-rpc'
import type { PoolProvider } from '../../shared/roan/pool-selection'

type Revalidate = () => Promise<void>
type Authorize = (
  channel?: PoolProvider | 'personal' | 'session' | 'executor' | 'pool'
) => Promise<Revalidate>

type PoolGenerator = typeof generatePoolText
let authorize: Authorize | undefined
let poolGenerator: (() => PoolGenerator | undefined) | undefined

export function roanPoolGenerator() {
  return poolGenerator?.()
}

// Standalone Node hosts have no desktop identity. Their outgoing desktop RPC is guarded before forwarding.
export function installRoanNativeGuard(
  guard: Authorize,
  pool?: () => PoolGenerator | undefined
): () => void {
  const previous = authorize
  const previousPool = poolGenerator
  authorize = guard
  poolGenerator = pool
  return () => {
    authorize = previous
    poolGenerator = previousPool
  }
}

export function guardRoanPersonalExecution() {
  return authorize?.('personal')
}

export function guardRoanTerminalStart(params: unknown) {
  return isRoanAgentTerminalStart(params) ? authorize?.('personal') : undefined
}

export function guardRoanAcquisition(
  agent: string,
  location?: { executionHostId: string; wslDistro: string | null }
) {
  const local = location?.executionHostId === 'local' && location.wslDistro === null
  if (local && usesPool(agent)) {
    return authorize?.('pool')
  }
  return authorize?.('personal')
}

export function guardRoanRpc(method: string, params: unknown, forwarded = false) {
  if (isGenerationAction(method)) {
    return !forwarded && roanPoolGenerator() ? undefined : authorize?.('personal')
  }
  // An empty local tab only creates a draft. Actual acquisition and the first send still verify login.
  if (
    !forwarded &&
    method === 'agentSession.create' &&
    params &&
    typeof params === 'object' &&
    'agent' in params &&
    typeof params.agent === 'string' &&
    usesPool(params.agent) &&
    !('firstMessage' in params) &&
    !('forkFrom' in params) &&
    !('resumeFrom' in params)
  ) {
    return undefined
  }
  const channel = roanExecutionChannel(method, params)
  if (!channel) {
    return undefined
  }
  // Forwarded personal sessions need consent here because acquisition happens on the other host.
  return authorize?.(forwarded ? 'executor' : channel)
}
