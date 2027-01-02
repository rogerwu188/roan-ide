import { selectWorktreeHostDisplayLabel } from '@/runtime/hosts/display/execution-host-display-label'
import { useAppStore } from '@/store/index'
import { buildDocPreviewDocumentIdentity } from './doc-preview-document-identity'
import { useMemo } from 'react'
export function useDocPreviewOwner(worktreeId: string, filePath: string) {
  const worktreeRoot = useAppStore((store) => store.getKnownWorktreeById(worktreeId)?.path ?? null)
  const hostLabel = useAppStore((store) => selectWorktreeHostDisplayLabel(store, worktreeId))
  const identity = useMemo(
    () => buildDocPreviewDocumentIdentity({ filePath, worktreeRoot, hostLabel }),
    [filePath, hostLabel, worktreeRoot]
  )
  return { worktreeRoot, identity, hostLabel }
}
