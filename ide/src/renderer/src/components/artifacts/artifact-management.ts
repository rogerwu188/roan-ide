import { createContext } from 'react'
import { toast } from 'sonner'
import type {
  ArtifactCloudOperation,
  ArtifactListItem,
  ArtifactPatch
} from '../../../../shared/artifacts/artifacts'
import { runSharingAction } from '../roan/sharing-auth'
import { callRuntimeRpc } from '@/runtime/rpc/calls/runtime-rpc-call'
import { translate } from '@/i18n/i18n'

export const ArtifactManagement = createContext<{
  busy: boolean
  canShare: boolean
  change: (input: ArtifactPatch) => Promise<boolean>
  rename: (item: ArtifactListItem) => void
}>({ busy: false, canShare: false, change: async () => false, rename: () => {} })

export async function patchArtifact(input: ArtifactPatch): Promise<ArtifactListItem | null> {
  try {
    const result = await runSharingAction(() =>
      callRuntimeRpc<ArtifactCloudOperation<ArtifactListItem>>(
        { kind: 'local' },
        'artifacts.patch',
        input
      )
    )
    if (result.status === 'ok') {
      return result.value
    }
  } catch {
    toast.error(
      translate('roan.artifactChangeFailed', 'Could not update this artifact. Try again.')
    )
  }
  return null
}
