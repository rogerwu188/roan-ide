import { isKnownRasterImageMimeType } from '../file-preview/raster-image-preview-limits'
import type { RoanTaskOutput } from './task-status-types'

/** 超过此大小的图片不自动预览，仍可下载。 */
export const MAX_OUTPUT_PREVIEW_BYTES = 20 * 1024 * 1024

const MIME_BY_EXTENSION: Record<string, string> = {
  png: 'image/png',
  jpg: 'image/jpeg',
  jpeg: 'image/jpeg',
  gif: 'image/gif',
  webp: 'image/webp',
  bmp: 'image/bmp'
}

/** 可预览的位图类型；其他文件和过大的图片返回 undefined。 */
export function previewableOutputMime(
  file: Pick<RoanTaskOutput, 'name' | 'mime' | 'size'>
): string | undefined {
  if (typeof file.size === 'number' && file.size > MAX_OUTPUT_PREVIEW_BYTES) {
    return undefined
  }
  const mime = typeof file.mime === 'string' ? file.mime.split(';', 1)[0].trim().toLowerCase() : ''
  if (isKnownRasterImageMimeType(mime)) {
    return mime
  }
  const extension = typeof file.name === 'string' ? file.name.split('.').pop()?.toLowerCase() : ''
  return extension && Object.hasOwn(MIME_BY_EXTENSION, extension)
    ? MIME_BY_EXTENSION[extension]
    : undefined
}
