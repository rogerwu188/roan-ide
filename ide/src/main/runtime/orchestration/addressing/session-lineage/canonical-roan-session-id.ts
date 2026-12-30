import {
  isRoanSessionId,
  type RoanSessionId
} from '../../../../../shared/agent-session/identity/roan-session-address'
import {
  clearedInto,
  readAgentSessionRecordStore,
  type AgentSessionRecordReader
} from './structured-session-lineage'

type ClearLineageReader = Pick<
  AgentSessionRecordReader,
  'listRecords' | 'lineageRevision' | 'listClearedFrom' | 'latestClearedFrom'
>

/** Address by the /clear root to preserve Runs and mail; without records, retain the supplied id. */
export function canonicalRoanSessionId(
  roanSessionId: RoanSessionId,
  store: ClearLineageReader | null = readAgentSessionRecordStore()
): RoanSessionId {
  return createCanonicalRoanSessionResolver(store)(roanSessionId)
}

/** A chat row's ROAN IDE session ID: its conversation's /clear root, from one lineage index. */
export function createChatRoanSessionIdResolver(
  store: ClearLineageReader | null = readAgentSessionRecordStore()
): (sessionId: string) => string {
  const root = createCanonicalRoanSessionResolver(store)
  return (sessionId) => (isRoanSessionId(sessionId) ? root(sessionId) : sessionId)
}

/** Clear edges per lineage revision: mail checks ask per message, and must not rescan every record each time. */
const clearEdgesByRevision = new WeakMap<object, ReadonlyMap<string, string>>()

export function createCanonicalRoanSessionResolver(
  store: ClearLineageReader | null
): (id: RoanSessionId) => RoanSessionId {
  if (!store) {
    return (id) => id
  }
  if (store.latestClearedFrom) {
    return (id) =>
      canonicalRoanSessionFromPredecessor(
        id,
        (session) => store.latestClearedFrom!(session) ?? undefined
      )
  }
  if (store.listClearedFrom) {
    return (id) =>
      canonicalRoanSessionFromPredecessor(id, (session) => store.listClearedFrom!(session).at(-1))
  }
  const revision = store.lineageRevision?.()
  let clearedFrom = revision ? clearEdgesByRevision.get(revision) : undefined
  if (!clearedFrom) {
    const edges = new Map<string, string>()
    for (const record of store.listRecords()) {
      const next = clearedInto(record)
      if (next) {
        edges.set(next, record.sessionId)
      }
    }
    clearedFrom = edges
    if (revision) {
      clearEdgesByRevision.set(revision, edges)
    }
  }
  const edges = clearedFrom
  return (id) => canonicalRoanSessionFromEdges(id, edges)
}

export function canonicalRoanSessionFromEdges(
  roanSessionId: RoanSessionId,
  clearedFrom: ReadonlyMap<string, string>
): RoanSessionId {
  return canonicalRoanSessionFromPredecessor(roanSessionId, (id) => clearedFrom.get(id))
}

function canonicalRoanSessionFromPredecessor(
  roanSessionId: RoanSessionId,
  predecessor: (id: string) => string | undefined
): RoanSessionId {
  // The visited set bounds corrupt chains; valid clear lineage is acyclic.
  let root: string = roanSessionId
  const earlier = new Set([root])
  let prior = predecessor(root)
  while (prior && !earlier.has(prior)) {
    earlier.add(prior)
    root = prior
    prior = predecessor(root)
  }
  // Record ids are minted as ROAN IDE session ids; one that is not cannot name the conversation.
  return isRoanSessionId(root) ? root : roanSessionId
}
