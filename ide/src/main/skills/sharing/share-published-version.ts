import type { SkillCloudService } from '../cloud/skill-cloud-package-service'
import type {
  SkillCloudOperation,
  SkillCloudShare
} from '../../../shared/skills/sharing/skill-cloud-contract'

/** An unpinned link already serves the new version. Do not leave extra live links on updates. */
export async function sharePublishedVersion(
  cloud: Pick<SkillCloudService, 'createShare'> & Partial<Pick<SkillCloudService, 'getPackage'>>,
  input: {
    packageId: string
    preparationId: string
    updating: boolean
    signal: AbortSignal
    current: () => boolean
  }
): Promise<SkillCloudOperation<SkillCloudShare>> {
  const { packageId, preparationId, updating, signal, current } = input
  if (updating && cloud.getPackage) {
    const result = await cloud.getPackage(packageId, {})
    if (result.status !== 'ok') {
      return result
    }
    signal.throwIfAborted()
    if (!current() || result.value.id !== packageId) {
      throw new Error('skill-share-account-changed')
    }
    const existing = result.value.management?.shares.find(
      (link) =>
        link.url &&
        !link.pinnedVersionId &&
        (!link.expiresAt || Date.parse(link.expiresAt) > Date.now())
    )
    if (existing?.url) {
      return { status: 'ok', value: { id: existing.id, url: existing.url } }
    }
  }
  return cloud.createShare(packageId, { idempotencyKey: `${preparationId}_share`, signal })
}
