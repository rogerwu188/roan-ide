import type { NativeChatComposerProps } from './native-chat-composer-types'
import type { useNativeChatComposerAttachments } from '../attachments/chips/use-native-chat-composer-attachments'
import type { useNativeChatFileDrops } from '../attachments/intake/use-native-chat-file-drops'
import { useLayoutEffect, type RefObject } from 'react'
export function composerPasteOptions(
  fileDrops: ReturnType<typeof useNativeChatFileDrops>,
  attachments: ReturnType<typeof useNativeChatComposerAttachments>,
  structuredTransport: boolean
) {
  return {
    resolveAttachmentOwner: fileDrops.resolveAttachmentOwner,
    attachCopiedFiles: fileDrops.attachExternalPaths,
    captureCopiedFiles: fileDrops.captureCopiedFiles,
    captureExternalPaths: fileDrops.captureExternalPaths,
    beginPendingImageAttachment: attachments.beginPendingImageAttachment,
    // Settles into the scope cache, which outlives a composer a prompt card unmounted.
    resolvePendingImageAttachment: attachments.pendingChips.resolve,
    revealPendingImageAttachment: attachments.revealPendingImageAttachment,
    dropPendingImageAttachment: attachments.dropPendingImageAttachment,
    pastedTextEditor: structuredTransport ? attachments.scopeEditor : null
  }
}
export function useComposerNoticeLayout(
  root: RefObject<HTMLDivElement | null>,
  hasNotices: boolean
) {
  useLayoutEffect(() => {
    const sibling = root.current?.parentElement
    if (sibling?.hasAttribute('data-native-chat-composer-dock-sibling')) {
      sibling.toggleAttribute('data-composer-has-notices', hasNotices)
    }
  }, [root, hasNotices])
}

export function composerPasteTarget(
  paneKey: string,
  targetPtyId: NativeChatComposerProps['targetPtyId'],
  structuredTransport: NativeChatComposerProps['structuredTransport']
) {
  return JSON.stringify([
    paneKey,
    targetPtyId,
    structuredTransport?.sessionId,
    structuredTransport?.worktreeId,
    structuredTransport?.runtimeEnvironmentId
  ])
}
