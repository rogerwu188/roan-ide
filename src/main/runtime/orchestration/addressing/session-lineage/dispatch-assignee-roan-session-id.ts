import {
  parseRoanSessionAddress,
  type RoanSessionId
} from '../../../../../shared/agent-session/identity/roan-session-address'
import { structuredWorkerRoanSessionIdForIncarnation } from '../../terminal-authority/structured-sessions/structured-worker-identity'
import { canonicalRoanSessionId } from './canonical-roan-session-id'

/** Resolve structured incarnations or chat addresses to bare session ids; PTYs have none. */
export function dispatchAssigneeRoanSessionId(assignee: {
  handle: string
  processIncarnation: string | null | undefined
}): RoanSessionId | null {
  const roanSessionId =
    structuredWorkerRoanSessionIdForIncarnation(assignee.processIncarnation) ??
    parseRoanSessionAddress(assignee.handle)
  return roanSessionId === null ? null : canonicalRoanSessionId(roanSessionId)
}
