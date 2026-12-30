import { createHash } from 'node:crypto'
import { translateMain } from '../i18n/main-translate'
import { assertRasterImagePreviewWithinLimits } from '../../shared/file-preview/raster-image-preview-limits'
import { MAX_OUTPUT_PREVIEW_BYTES, previewableOutputMime } from '../../shared/roan/output-image'
import type { RoanChatOutputPreviewResult, RoanChatOutputSaveInput } from '../../shared/roan/types'
import { authorizeOutput, stillSameOwner } from './roan-chat-attachments'

const PREVIEW_TIMEOUT_MS = 60_000

function unavailable(): RoanChatOutputPreviewResult {
  return {
    ok: false,
    errorCode: 'PREVIEW_UNAVAILABLE',
    errorMsg: translateMain('roan.couldntLoadTask', 'Couldn’t load task')
  }
}

/** 只把字节读进内存；临时链接不交给渲染层，也不写盘。 */
async function readLimited(url: string): Promise<Uint8Array<ArrayBuffer> | null> {
  try {
    const res = await fetch(url, {
      method: 'GET',
      redirect: 'error',
      credentials: 'omit',
      signal: AbortSignal.timeout(PREVIEW_TIMEOUT_MS)
    })
    if (!res.ok || !res.body) {
      await res.body?.cancel()
      return null
    }
    const chunks: Uint8Array[] = []
    let total = 0
    for await (const chunk of res.body) {
      total += chunk.byteLength
      // 提前退出循环会取消剩余下载。
      if (total > MAX_OUTPUT_PREVIEW_BYTES) {
        return null
      }
      chunks.push(chunk)
    }
    const bytes = new Uint8Array(total)
    let offset = 0
    for (const chunk of chunks) {
      bytes.set(chunk, offset)
      offset += chunk.byteLength
    }
    return bytes
  } catch {
    return null
  }
}

export async function previewChatOutput(
  input: RoanChatOutputSaveInput
): Promise<RoanChatOutputPreviewResult> {
  const found = await authorizeOutput(input)
  if (!found.ok) {
    return found
  }
  const { view, url, cred, owner } = found
  const mime = previewableOutputMime(view)
  if (!mime) {
    return unavailable()
  }
  const bytes = await readLimited(url)
  if (!bytes) {
    return unavailable()
  }
  const sha = typeof view.sha256 === 'string' ? view.sha256.toLowerCase() : ''
  if (
    (typeof view.size === 'number' && bytes.byteLength !== view.size) ||
    (/^[0-9a-f]{64}$/.test(sha) && createHash('sha256').update(bytes).digest('hex') !== sha)
  ) {
    return unavailable()
  }
  try {
    assertRasterImagePreviewWithinLimits(bytes, mime)
  } catch {
    return unavailable()
  }
  // 读取途中换了账号：不把上一位用户的图片交给界面。
  return (await stillSameOwner(cred, owner)) ? { ok: true, bytes, mime } : unavailable()
}
