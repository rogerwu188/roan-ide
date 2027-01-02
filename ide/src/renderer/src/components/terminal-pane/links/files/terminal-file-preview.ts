import { decodeBase64Bytes } from '@/lib/base64-bytes'
import type { PaneLinkPreview } from '@/lib/pane-manager/terminal-links/pane-link-tooltip'
import { getRelativePathInsideWorktree } from '@/runtime/files/runtime-file-routing'
import {
  rangeReadTarget,
  readRuntimeFileChunk
} from '@/runtime/files/reads/runtime-file-range-client'
import {
  filePreviewForPath,
  isRasterImagePath
} from '../../../../../../shared/file-preview/file-preview-kind'
import { assertRasterImagePreviewWithinLimits } from '../../../../../../shared/file-preview/raster-image-preview-limits'
import { MAX_FILE_RANGE_READ_BYTES } from '../../../../../../shared/file-content/file-range-read'
import type { FileLinkTarget } from './terminal-file-link-target'

/** A hover never grants access to an external path or wakes a stopped host. */
export async function readTerminalFilePreview(
  target: FileLinkTarget
): Promise<PaneLinkPreview | null> {
  const { absolutePath: filePath, fileContext, line } = target
  const relativePath = getRelativePathInsideWorktree(fileContext.worktreePath, filePath)
  if (!fileContext.sourceHostResolved || !relativePath || target.isKnownWorktreeRoot) {
    return null
  }
  const media = filePreviewForPath(filePath)
  if (media && !isRasterImagePath(filePath)) {
    return null
  }
  const args = {
    ...fileContext,
    worktreeId: fileContext.worktreeId ?? undefined,
    filePath,
    relativePath
  }
  const length = media ? MAX_FILE_RANGE_READ_BYTES : 32 * 1024
  const chunk = await readRuntimeFileChunk(args, rangeReadTarget(args), 0, length)
  if (!chunk.bytesRead || chunk.bytesRead > length) {
    return null
  }
  const bytes = decodeBase64Bytes(chunk.contentBase64)
  if (bytes.length !== chunk.bytesRead) {
    return null
  }
  if (media) {
    if (!chunk.eof) {
      return null
    }
    assertRasterImagePreviewWithinLimits(bytes, media.mimeType)
    return { kind: 'image', src: `data:${media.mimeType};base64,${chunk.contentBase64}` }
  }
  if (bytes.includes(0)) {
    return null
  }
  const text = new TextDecoder('utf-8', { fatal: true }).decode(bytes, { stream: !chunk.eof })
  const lines = text.split(/\r?\n/)
  const start = line && line <= lines.length ? Math.max(0, line - 4) : 0
  const snippet = lines
    .slice(start, start + 8)
    .map((row) => row.slice(0, 160))
    .join('\n')
    .trimEnd()
  return snippet ? { kind: 'text', text: snippet } : null
}
