import { isAgentSessionId } from './agent-session-id'
import { isTerminalHandle } from '../../terminal/terminal-handle-prefix'
import { ROAN_SESSION_ADDRESS_PREFIX } from './roan-session-address-prefix'

/** ROAN IDE-minted structured session identity (record id/ROAN_AGENT_SESSION_ID), never provider identity. Orchestration stores bare lineage-root ids after /clear,
 * not live replacement ids; derive mail spelling roan_session_id:<id> alongside run:/dispatch: addresses.
 * Resolve execution location from records. PTYs have no id today; never use pane keys because later agents inherit panes. */

declare const roanSessionIdBrand: unique symbol
declare const roanSessionAddressBrand: unique symbol

/** A bare ROAN IDE session id; only `isRoanSessionId` and `parseRoanSessionAddress` produce one. */
export type RoanSessionId = string & { readonly [roanSessionIdBrand]: true }
/** An `roan_session_id:<id>` mail address; only `formatRoanSessionAddress` produces one. */
export type RoanSessionAddress = string & { readonly [roanSessionAddressBrand]: true }

export function isRoanSessionId(id: string): id is RoanSessionId {
  return isAgentSessionId(id) && !isTerminalHandle(id)
}

/** A plain random UUID; the agent is on the record, never in the ID. */
export function createRoanSessionId(randomUuid: () => string): RoanSessionId {
  const id = randomUuid()
  // Always true for a UUID; the check brands the id without a type assertion.
  if (!isRoanSessionId(id)) {
    throw new Error(`Not an ROAN IDE session id: ${id}`)
  }
  return id
}

export function formatRoanSessionAddress(roanSessionId: RoanSessionId): RoanSessionAddress {
  const address = `${ROAN_SESSION_ADDRESS_PREFIX}${roanSessionId}`
  // Always true for a checked id; the check brands the address without a type assertion.
  if (!isRoanSessionAddress(address)) {
    throw new Error(`Not an ROAN IDE session id: ${roanSessionId}`)
  }
  return address
}

/** The bare ROAN IDE session id of an `roan_session_id:<id>` address; anything else reads as null. */
export function parseRoanSessionAddress(address: string | null | undefined): RoanSessionId | null {
  if (!address?.startsWith(ROAN_SESSION_ADDRESS_PREFIX)) {
    return null
  }
  const id = address.slice(ROAN_SESSION_ADDRESS_PREFIX.length)
  return isRoanSessionId(id) ? id : null
}

function isRoanSessionAddress(address: string): address is RoanSessionAddress {
  return parseRoanSessionAddress(address) !== null
}
