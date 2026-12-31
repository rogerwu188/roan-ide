import { createHash } from 'node:crypto'
import { record } from './live-protocol.ts'

type Result = Record<string, unknown>
type Receipt = { lease: number; result?: Result; size: number }
export type Claim = { repeated: boolean; result?: Result; save?: (result: Result) => void }

export const uncertain =
  'The previous tool request may have run. Check local state before retrying.'

// The replacement worker may choose new RPC and tool-use ids for an operation the IDE ran
// before it moved. Remember effects for this turn only. Never replay an uncertain effect.
export function toolReceipts() {
  const entries = new Map<string, Receipt>()
  let lease = 0
  let bytes = 0

  function reset(state: 'idle' | 'moved') {
    if (state === 'moved') {
      lease++
    } else {
      entries.clear()
      bytes = 0
      lease = 0
    }
  }

  function claim(server: string, name: string, args: unknown): Claim | undefined {
    if (
      server === 'roan_local' &&
      ['Read', 'Glob', 'Grep', 'LS', 'BashOutput', 'TaskOutput'].includes(name)
    ) {
      return
    }
    const canonical = JSON.stringify([server, name, args], (_, value: unknown) =>
      record(value)
        ? Object.fromEntries(
            Object.keys(value)
              .sort()
              .map((key) => [key, value[key]])
          )
        : value
    )
    const key = createHash('sha256').update(canonical).digest('hex')
    const known = entries.get(key)
    if (known && known.lease !== lease) {
      return { repeated: true, result: known.result }
    }
    if (!known && entries.size >= 4096) {
      return { repeated: true }
    }
    const receipt: Receipt = { lease, size: 0 }
    bytes -= known?.size ?? 0
    entries.set(key, receipt)
    return {
      repeated: false,
      save(result) {
        if (entries.get(key) !== receipt || lease !== receipt.lease) {
          return
        }
        const size = Buffer.byteLength(JSON.stringify(result))
        if (bytes + size > 2 * 1024 * 1024) {
          return
        }
        bytes += size
        receipt.size = size
        receipt.result = result
      }
    }
  }

  return { claim, reset }
}
