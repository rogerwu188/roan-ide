import { runSharingAction } from '@/components/roan/sharing-auth'
import type {
  ArtifactCloudOperation,
  ArtifactPublishedLink
} from '../../../../shared/artifacts/artifacts'
import { callRuntimeRpc } from '@/runtime/rpc/calls/runtime-rpc-call'

const LOCAL_RUNTIME = { kind: 'local' } as const

export async function getPublishedArtifactLink(
  sourceKey: string
): Promise<ArtifactPublishedLink | null> {
  const result = await runSharingAction(() =>
    callRuntimeRpc<ArtifactCloudOperation<ArtifactPublishedLink | null>>(
      LOCAL_RUNTIME,
      'artifacts.getPublishedLink',
      { sourceKey }
    )
  )
  if (result.status === 'ok') {
    return result.value
  }
  throw new Error(result.status)
}
