import { ResolvedPos, type Node as ProseMirrorNode } from '@tiptap/pm/model'
import { SelectionRange } from '@tiptap/pm/state'
import { CellSelection } from '@tiptap/pm/tables'
export type SelectedCellPlacement = {
  rowIndex: number
  rowPos: number
  row: ProseMirrorNode
  cellIndex: number
  cellPos: number
  cellOffsetInRow: number
  cell: ProseMirrorNode
}

function hasResolvedPosPath(
  value: ResolvedPos
): value is ResolvedPos & { readonly path: readonly unknown[] } {
  return 'path' in value && Array.isArray(value.path)
}

function createResolvedPos(
  pos: number,
  path: readonly unknown[],
  parentOffset: number
): ResolvedPos | null {
  const created: unknown = Reflect.construct(ResolvedPos, [pos, path, parentOffset])
  return created instanceof ResolvedPos ? created : null
}

export function buildLinearCellSelection(
  doc: ProseMirrorNode,
  tableStart: number,
  tableDepth: number,
  anchorOffset: number,
  headOffset: number,
  selectedOffsets: readonly number[],
  placements: ReadonlyMap<number, SelectedCellPlacement>
): CellSelection | null {
  const anchorInfo = placements.get(anchorOffset)
  const headInfo = placements.get(headOffset)
  if (!anchorInfo || !headInfo) {
    return null
  }
  const $tableStart = doc.resolve(tableStart)
  if (!hasResolvedPosPath($tableStart) || $tableStart.depth !== tableDepth) {
    return CellSelection.create(doc, anchorInfo.cellPos, headInfo.cellPos)
  }
  const prefix = $tableStart.path.slice(0, tableDepth * 3)
  const newTable = $tableStart.node(tableDepth)

  const resolveCell = (info: SelectedCellPlacement): ResolvedPos | null =>
    createResolvedPos(
      info.cellPos,
      [...prefix, newTable, info.rowIndex, info.rowPos, info.row, info.cellIndex, info.cellPos],
      info.cellOffsetInRow
    )

  const buildRange = (info: SelectedCellPlacement): SelectionRange | null => {
    const from = info.cellPos + 1
    const to = from + info.cell.content.size
    const basePath = [
      ...prefix,
      newTable,
      info.rowIndex,
      info.rowPos,
      info.row,
      info.cellIndex,
      info.cellPos,
      info.cell
    ]
    const $from = createResolvedPos(from, [...basePath, 0, from], 0)
    const $to = createResolvedPos(
      to,
      [...basePath, info.cell.childCount, to],
      info.cell.content.size
    )
    return $from && $to ? new SelectionRange($from, $to) : null
  }

  const headRange = buildRange(headInfo)
  const $anchorCell = resolveCell(anchorInfo)
  const $headCell = resolveCell(headInfo)
  if (!headRange || !$anchorCell || !$headCell) {
    return CellSelection.create(doc, anchorInfo.cellPos, headInfo.cellPos)
  }

  const ranges: SelectionRange[] = [headRange]
  for (let i = 0; i < selectedOffsets.length; i += 1) {
    const offset = selectedOffsets[i]
    if (offset === headOffset) {
      continue
    }
    const info = placements.get(offset)
    const range = info ? buildRange(info) : null
    if (!range) {
      return CellSelection.create(doc, anchorInfo.cellPos, headInfo.cellPos)
    }
    ranges.push(range)
  }

  // Construct CellSelection directly from precomputed cell positions to avoid O(N^2) doc.resolve/nodeAt loops.
  const selection: unknown = Object.assign(Object.create(CellSelection.prototype), {
    $anchor: ranges[0].$from,
    $head: ranges[0].$to,
    ranges,
    $anchorCell,
    $headCell
  })
  return selection instanceof CellSelection
    ? selection
    : CellSelection.create(doc, anchorInfo.cellPos, headInfo.cellPos)
}
