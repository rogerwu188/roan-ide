import { downloadBytes } from './roan-range-download'
import { translateMain } from '../i18n/main-translate'
import { assertRasterImagePreviewWithinLimits } from '../../shared/file-preview/raster-image-preview-limits'
import { MAX_OUTPUT_PREVIEW_BYTES, previewableOutputMime } from '../../shared/roan/output-image'
import type { RoanChatOutputPreviewResult, RoanChatOutputSaveInput } from '../../shared/roan/types'
import { authorizeOutput, outputSource, stillSameOwner } from './roan-chat-attachments'

function unavailable(): RoanChatOutputPreviewResult {
  return {
    ok: false,
    errorCode: 'PREVIEW_UNAVAILABLE',
    errorMsg: translateMain('roan.couldntLoadTask', 'Couldn’t load task')
  }
}

export async function previewChatOutput(
  input: RoanChatOutputSaveInput
): Promise<RoanChatOutputPreviewResult> {
  const found = await authorizeOutput(input)
  if (!found.ok) {
    return found
  }
  const { view, cred, owner } = found
  const mime = previewableOutputMime(view)
  if (!mime) {
    return unavailable()
  }
  let bytes: Uint8Array<ArrayBuffer>
  try {
    bytes = await downloadBytes(outputSource(found, input), MAX_OUTPUT_PREVIEW_BYTES)
    assertRasterImagePreviewWithinLimits(bytes, mime)
  } catch {
    return unavailable()
  }
  // 读取途中换了账号：不把上一位用户的图片交给界面。
  return (await stillSameOwner(cred, owner)) ? { ok: true, bytes, mime } : unavailable()
}
