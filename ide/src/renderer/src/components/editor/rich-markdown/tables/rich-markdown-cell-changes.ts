import type { Node as ProseMirrorNode } from '@tiptap/pm/model'
import type { PluginKey, Transaction } from '@tiptap/pm/state'
import { ReplaceStep } from '@tiptap/pm/transform'

const EXACT_STEP_REMAP_LIMIT = 32
const CROSS_TR_REMAP_LIMIT = 1024
export const CELL_CHECKBOX_CLOSE_HISTORY_META = 'close-history'

export type Range = [number, number]
function collectTransactionChangedRanges(tr: Transaction): Range[] {
  const { maps } = tr.mapping
  const entries: { i: number; oS: number; oE: number; nS: number; nE: number }[] = []
  let monotonic = true
  for (let i = 0; i < maps.length; i += 1) {
    let oS = Infinity
    let oE = -1
    let nS = Infinity
    let nE = -1
    let count = 0
    maps[i].forEach((oldStart, oldEnd, newStart, newEnd) => {
      count += 1
      oS = Math.min(oS, oldStart)
      oE = Math.max(oE, oldEnd)
      nS = Math.min(nS, newStart)
      nE = Math.max(nE, newEnd)
    })
    monotonic &&= count === 1
    if (count > 0) {
      entries.push({ i, oS, oE, nS, nE })
    }
  }
  if (entries.length === 0 || maps.length === 1) {
    return entries.length === 0 ? [] : [[entries[0].nS, entries[0].nE]]
  }
  if (monotonic && entries.length === maps.length) {
    let desc = true
    let asc = true
    for (let i = 1; i < entries.length && (desc || asc); i += 1) {
      desc &&= entries[i].oE < entries[i - 1].nS
      asc &&= entries[i].oS > entries[i - 1].nE
    }
    if (desc) {
      let suffixDelta = 0
      return entries.reduceRight<Range[]>((acc, e) => {
        acc.push([e.nS + suffixDelta, e.nE + suffixDelta])
        suffixDelta += e.nE - e.nS - (e.oE - e.oS)
        return acc
      }, [])
    }
    if (asc) {
      return entries.map((e): Range => [e.nS, e.nE])
    }
  }
  if (maps.length <= EXACT_STEP_REMAP_LIMIT) {
    return entries.map((e): Range => {
      const rest = tr.mapping.slice(e.i + 1)
      return [rest.map(e.nS, -1), rest.map(e.nE, 1)]
    })
  }
  // O(steps) fallback for large non-monotonic transactions: sweep one bounding span forward.
  let minFrom = Infinity
  let maxTo = -1
  for (let i = 0, ei = 0; i < maps.length; i += 1) {
    if (maxTo >= 0) {
      minFrom = maps[i].map(minFrom, -1)
      maxTo = maps[i].map(maxTo, 1)
    }
    if (ei < entries.length && entries[ei].i === i) {
      minFrom = Math.min(minFrom, entries[ei].nS)
      maxTo = Math.max(maxTo, entries[ei].nE)
      ei += 1
    }
  }
  return maxTo >= 0 ? [[minFrom, maxTo]] : []
}

export function collectRanges(
  trs: readonly Transaction[],
  doc: ProseMirrorNode,
  checkboxType: ProseMirrorNode['type'],
  skipMetaKey: PluginKey
): { ranges: Range[]; simple: boolean; shouldCloseHistory: boolean } {
  const maxPos = doc.content.size
  const ranges: Range[] = []
  let remainingMaps = trs.reduce((sum, tr) => sum + tr.mapping.maps.length, 0)
  let simple = true
  let shouldCloseHistory = false
  let leadingInserts = 0
  for (let i = 0; i < trs.length; i += 1) {
    const tr = trs[i]
    remainingMaps -= tr.mapping.maps.length
    if (!tr.docChanged) {
      continue
    }
    const skipMeta: unknown = tr.getMeta(skipMetaKey)
    if (skipMeta) {
      if (skipMeta === CELL_CHECKBOX_CLOSE_HISTORY_META) {
        shouldCloseHistory = true
      }
      continue
    }
    if (simple) {
      simple = tr.steps.every((s, stepIndex) => {
        if (!(s instanceof ReplaceStep) || s.slice.openStart || s.slice.openEnd) {
          return false
        }
        const preDoc = tr.docs[stepIndex]
        if (!preDoc) {
          return false
        }
        const $from = preDoc.resolve(s.from)
        const $to = s.to === s.from ? $from : preDoc.resolve(s.to)
        if (!$from.sameParent($to) || !$from.parent.inlineContent) {
          return false
        }
        const { content } = s.slice
        for (let c = 0; c < content.childCount; c += 1) {
          const child = content.child(c)
          if (!child.isInline || !child.isLeaf || child.type === checkboxType) {
            return false
          }
        }
        if (content.childCount > 0) {
          if (leadingInserts > 0) {
            return false
          }
          if (
            s.to === s.from &&
            $from.parentOffset === 0 &&
            $from.parent.firstChild?.type === checkboxType
          ) {
            if (content.childCount > 1) {
              return false
            }
            leadingInserts = 1
          }
        }
        return true
      })
    }
    const trRanges = collectTransactionChangedRanges(tr)
    if (trRanges.length === 0) {
      continue
    }
    const toMap =
      remainingMaps > 0 && trRanges.length * remainingMaps > CROSS_TR_REMAP_LIMIT
        ? [trRanges.reduce(([a, b], [f, t]): Range => [Math.min(a, f), Math.max(b, t)])]
        : trRanges
    for (let [from, to] of toMap) {
      for (let next = i + 1; next < trs.length; next += 1) {
        from = trs[next].mapping.map(from, -1)
        to = trs[next].mapping.map(to, 1)
      }
      const clampedFrom = Math.max(0, Math.min(from, maxPos))
      ranges.push([clampedFrom, Math.max(clampedFrom, Math.min(to, maxPos))])
    }
  }
  if (ranges.length <= 1) {
    return { ranges, simple, shouldCloseHistory }
  }
  ranges.sort((a, b) => a[0] - b[0] || a[1] - b[1])
  const merged: Range[] = [ranges[0]]
  for (let i = 1; i < ranges.length; i += 1) {
    const prev = merged.at(-1)!
    const next = ranges[i]
    if (next[0] <= prev[1]) {
      prev[1] = Math.max(prev[1], next[1])
    } else {
      merged.push(next)
    }
  }
  return { ranges: merged, simple, shouldCloseHistory }
}
