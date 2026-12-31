import { textOnlyLabelsCopiedFiles } from '../../../../shared/native-chat/input/composer/native-chat-clipboard-event'
import { createNonSecureContextUuid } from '../../../../shared/identifiers/non-secure-context-uuid'

/** The parts of a paste event's clipboard this composer reads. Nothing else is consulted. */
export type ChatPasteClipboard = {
  readonly items?: ArrayLike<{
    readonly kind?: string
    readonly type?: string
    getAsFile?: () => File | null
  }>
  readonly files?: ArrayLike<File>
  getData?: (format: string) => string
}

const IMAGE_EXTENSIONS: Readonly<Record<string, string>> = {
  'image/png': 'png',
  'image/jpeg': 'jpg',
  'image/jpg': 'jpg',
  'image/webp': 'webp',
  'image/gif': 'gif',
  'image/bmp': 'bmp',
  'image/svg+xml': 'svg',
  'image/avif': 'avif',
  'image/heic': 'heic',
  'image/heif': 'heif',
  'image/tiff': 'tiff'
}

function pastedName(file: File, index: number, now: number): string {
  const type = typeof file.type === 'string' ? file.type.toLowerCase() : ''
  const extension = IMAGE_EXTENSIONS[type]
  const base = `roan-paste-${now}-${index + 1}-${createNonSecureContextUuid()}`
  return extension ? `${base}.${extension}` : base
}

function clipboardText(clipboard: ChatPasteClipboard | null | undefined): string {
  try {
    const value = clipboard?.getData?.('text/plain')
    return typeof value === 'string' ? value : ''
  } catch {
    return ''
  }
}

/**
 * Files this paste event actually exposes. Only `clipboardData.items`/`files` are read:
 * no filesystem path lookup, no fresh clipboard read, no disk access. A file listed in
 * both places, or twice in one, is attached once; an unnamed clipboard image (a screenshot
 * on some platforms) gets a valid attachment name.
 */
export function pastedChatFiles(
  clipboard: ChatPasteClipboard | null | undefined,
  now: number = Date.now()
): File[] {
  if (!clipboard) return []
  const fromItems: File[] = []
  const items = clipboard.items
  if (items) {
    for (let index = 0; index < items.length; index += 1) {
      const item = items[index]
      if (!item || item.kind !== 'file') continue
      let file: File | null = null
      try {
        file = item.getAsFile?.() ?? null
      } catch {
        file = null
      }
      if (file) fromItems.push(file)
    }
  }
  const candidates = fromItems
  if (!candidates.length && clipboard.files) {
    for (let index = 0; index < clipboard.files.length; index += 1) {
      const file = clipboard.files[index]
      if (file) candidates.push(file)
    }
  }
  const seen = new Set<File>()
  const result: File[] = []
  for (const file of candidates) {
    // Same File object listed twice in one payload: attach it once. Distinct files that
    // share a name and size stay distinct.
    if (seen.has(file)) continue
    seen.add(file)
    const name = typeof file.name === 'string' ? file.name.trim() : ''
    if (name) {
      result.push(file)
      continue
    }
    try {
      result.push(
        new File([file], pastedName(file, result.length, now), {
          type: file.type || '',
          lastModified: file.lastModified
        })
      )
    } catch {
      result.push(file)
    }
  }
  return result
}

const LOCAL_PATH_LINE = /^(?:file:\/\/\S.*|\/.*|[A-Za-z]:[\\/].*|\\\\\S.*)$/

/** Text that is only local paths (file:// URLs, POSIX, Windows drive or UNC paths). */
function textOnlyLocalPaths(text: string): boolean {
  const lines = text
    .split(/\r\n|\r|\n/)
    .map((line) => line.trim())
    .filter(Boolean)
  return lines.length > 0 && lines.every((line) => LOCAL_PATH_LINE.test(line))
}

/**
 * Text that still belongs in the prompt beside the attached files. Text that only names
 * or paths the copied files (Finder labels, file:// URLs, POSIX/Windows paths) is dropped
 * so local paths never travel into the message; any real prose stays for the default paste.
 */
export function pastedChatText(
  clipboard: ChatPasteClipboard | null | undefined,
  files: readonly File[]
): string {
  const text = clipboardText(clipboard)
  if (!files.length || !text) return text
  if (
    textOnlyLabelsCopiedFiles(
      text,
      files.map((file) => file.name)
    )
  )
    return ''
  return textOnlyLocalPaths(text) ? '' : text
}
