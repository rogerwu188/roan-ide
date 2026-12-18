import { isRoanSessionId, type RoanSessionId } from './roan-session-address'

/** A literal ROAN IDE session id for a test, checked by the same predicate production uses. */
export function testRoanSessionId(id: string): RoanSessionId {
  if (!isRoanSessionId(id)) {
    throw new Error(`Not an ROAN IDE session id: ${id}`)
  }
  return id
}
