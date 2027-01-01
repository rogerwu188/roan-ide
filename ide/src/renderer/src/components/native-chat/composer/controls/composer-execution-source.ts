import {
  canRunRoanNative,
  canUsePoolExecutor,
  isPoolChat
} from '../../../../../../shared/roan/execution-policy'
import type { RoanAuthStatus } from '../../../../../../shared/roan/types'

export function composerExecutionSource(
  agent: string,
  structured: boolean,
  status: RoanAuthStatus | null
): { kind: 'local' } | { kind: 'pool'; owner?: string } | null {
  if (canRunRoanNative(status)) {
    return { kind: 'local' }
  }
  if (!structured || !isPoolChat(agent, 'local', status)) {
    return null
  }
  return canUsePoolExecutor(status) && status?.reviewOwner
    ? { kind: 'pool', owner: status.reviewOwner }
    : { kind: 'pool' }
}
