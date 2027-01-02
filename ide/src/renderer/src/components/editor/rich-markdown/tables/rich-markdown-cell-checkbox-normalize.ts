import type { Node as ProseMirrorNode, ResolvedPos } from '@tiptap/pm/model'
import type { EditorState, PluginKey, Transaction } from '@tiptap/pm/state'
import { type Range, collectRanges } from './rich-markdown-cell-changes'
export { CELL_CHECKBOX_CLOSE_HISTORY_META } from './rich-markdown-cell-changes'
type ScanCtx = {
  ranges: readonly Range[]
  anchors: readonly ResolvedPos[]
  checkboxType: ProseMirrorNode['type']
  invalid: Map<number, ProseMirrorNode>
  simple: boolean
}

const isTableCellNode = (node: ProseMirrorNode | null | undefined): boolean =>
  node?.type.name === 'tableCell' || node?.type.name === 'tableHeader'

export function isFirstParagraphInTableCell($pos: ResolvedPos): boolean {
  return (
    $pos.depth >= 2 &&
    $pos.parent.type.name === 'paragraph' &&
    isTableCellNode($pos.node($pos.depth - 1)) &&
    $pos.index($pos.depth - 1) === 0
  )
}

function handleLeaf(
  node: ProseMirrorNode,
  start: number,
  firstInCell: boolean,
  ctx: ScanCtx,
  leadingOnly = false
): boolean {
  if (node.type === ctx.checkboxType) {
    ctx.invalid.set(start - 1, node)
    return true
  }
  if (node.type.name === 'codeBlock' || node.childCount === 0) {
    return true
  }
  if (!node.inlineContent) {
    return false
  }
  const valid = firstInCell && node.type.name === 'paragraph'
  if (leadingOnly) {
    const first = node.child(0)
    const second = first.type !== ctx.checkboxType && node.childCount > 1 ? node.child(1) : null
    if (first.type === ctx.checkboxType && !valid) {
      ctx.invalid.set(start, first)
    } else if (second?.type === ctx.checkboxType) {
      ctx.invalid.set(start + first.nodeSize, second)
    }
    return true
  }
  node.forEach((child, offset) => {
    if (child.type === ctx.checkboxType && !(valid && offset === 0)) {
      ctx.invalid.set(start + offset, child)
    }
  })
  return true
}

function scanSubtree(node: ProseMirrorNode, start: number, first: boolean, ctx: ScanCtx): void {
  if (handleLeaf(node, start, first, ctx)) {
    return
  }
  const isCell = isTableCellNode(node)
  node.forEach((child, offset, i) => scanSubtree(child, start + offset + 1, isCell && i === 0, ctx))
}

function locateChild(
  node: ProseMirrorNode,
  start: number,
  depth: number,
  target: number,
  anchors: readonly ResolvedPos[]
): { childIdx: number; childPos: number } {
  let childIdx = 0
  let childPos = start
  let bestDist = Math.abs(target - start)
  const consider = (idx: number, pos: number): void => {
    const dist = Math.abs(target - pos)
    if (dist < bestDist) {
      childIdx = idx
      childPos = pos
      bestDist = dist
    }
  }
  consider(node.childCount, start + node.content.size)
  for (const $a of anchors) {
    if ($a.depth > depth && $a.start(depth) === start) {
      consider($a.index(depth), $a.before(depth + 1))
    }
  }
  while (childIdx > 0 && childPos > target) {
    childIdx -= 1
    childPos -= node.child(childIdx).nodeSize
  }
  while (childIdx < node.childCount && childPos + node.child(childIdx).nodeSize <= target) {
    childPos += node.child(childIdx).nodeSize
    childIdx += 1
  }
  return { childIdx, childPos }
}

function scanRanges(
  node: ProseMirrorNode,
  start: number,
  depth: number,
  rStart: number,
  rEnd: number,
  ctx: ScanCtx,
  firstInCell = false
): void {
  if (rStart >= rEnd) {
    return
  }
  const end = start + node.content.size
  const lead = ctx.simple && ctx.ranges[rStart][0] >= start && ctx.ranges[rEnd - 1][1] <= end
  if (handleLeaf(node, start, firstInCell, ctx, lead)) {
    return
  }
  let { childIdx, childPos } = locateChild(node, start, depth, ctx.ranges[rStart][0], ctx.anchors)

  if (isTableCellNode(node)) {
    if (childIdx === 0 && ctx.ranges[rEnd - 1][1] < childPos + node.child(0).nodeSize) {
      return scanRanges(node.child(0), childPos + 1, depth + 1, rStart, rEnd, ctx, true)
    }
    for (; childIdx < node.childCount; childIdx += 1) {
      const child = node.child(childIdx)
      scanSubtree(child, childPos + 1, childIdx === 0, ctx)
      childPos += child.nodeSize
    }
    return
  }

  let r = rStart
  while (r < rEnd && childIdx < node.childCount) {
    const [rangeFrom, rangeTo] = ctx.ranges[r]
    if (rangeFrom > childPos && end - rangeFrom < rangeFrom - childPos) {
      const next = locateChild(node, start, depth, rangeFrom, ctx.anchors)
      if (next.childIdx > childIdx) {
        ;({ childIdx, childPos } = next)
        if (childIdx >= node.childCount) {
          break
        }
      }
    }
    const child = node.child(childIdx)
    const childEnd = childPos + child.nodeSize
    if (rangeTo < childPos || (rangeTo === childPos && rangeFrom < rangeTo)) {
      r += 1
      continue
    }
    if (rangeFrom >= childEnd) {
      childPos = childEnd
      childIdx += 1
      continue
    }
    let subEnd = r + 1
    let fullyCovered = rangeFrom <= childPos && rangeTo >= childEnd
    while (subEnd < rEnd && ctx.ranges[subEnd][0] < childEnd) {
      fullyCovered ||= ctx.ranges[subEnd][0] <= childPos && ctx.ranges[subEnd][1] >= childEnd
      subEnd += 1
    }
    if (fullyCovered) {
      scanSubtree(child, childPos + 1, false, ctx)
    } else {
      scanRanges(child, childPos + 1, depth + 1, r, subEnd, ctx)
    }
    childPos = childEnd
    childIdx += 1
    while (r < subEnd && ctx.ranges[r][1] <= childEnd) {
      r += 1
    }
  }
}

export function findInvalidCellCheckboxesInTransactions(
  trs: readonly Transaction[],
  newState: EditorState,
  checkboxType: ProseMirrorNode['type'],
  skipMetaKey: PluginKey
): { invalid: Map<number, ProseMirrorNode>; shouldCloseHistory: boolean } {
  const invalid = new Map<number, ProseMirrorNode>()
  const { ranges, simple, shouldCloseHistory } = collectRanges(
    trs,
    newState.doc,
    checkboxType,
    skipMetaKey
  )
  if (ranges.length === 0) {
    return { invalid, shouldCloseHistory }
  }
  const { $from, $to } = newState.selection
  const anchors = $from.pos === $to.pos ? [$from] : [$from, $to]
  const ctx: ScanCtx = { ranges, anchors, checkboxType, invalid, simple }
  const $hit =
    ranges.length === 1
      ? anchors.find(
          ($a) =>
            $a.depth >= 1 &&
            $a.parent.inlineContent &&
            ranges[0][0] >= $a.start($a.depth) &&
            ranges[0][1] <= $a.end($a.depth)
        )
      : undefined
  if ($hit) {
    handleLeaf($hit.parent, $hit.start($hit.depth), isFirstParagraphInTableCell($hit), ctx, simple)
  } else {
    scanRanges(newState.doc, 0, 0, 0, ranges.length, ctx)
  }
  return { invalid, shouldCloseHistory }
}
