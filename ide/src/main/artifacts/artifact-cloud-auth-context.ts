import {
  type ArtifactShareScope,
  captureArtifactShareLifecycle,
  isArtifactShareLifecycleCurrent
} from './artifact-share-record-store'

export type ArtifactRateLimitReplay = {
  claim: () => boolean
  assertCanReplay: () => void
}

export type ArtifactAuthContext = {
  profileId: string
  scope: ArtifactShareScope
  intentScope: ArtifactShareScope
  assertCurrent: () => void
  assertCanSend: () => void
  rateLimitReplay: ArtifactRateLimitReplay
}

export function artifactAuthContext(
  session: {
    profileId: string
    owner: string
    replayOwner: string
    apiUrl: string
    assertCurrent(): void
  },
  userDataPath: string
): ArtifactAuthContext {
  const { profileId, owner, apiUrl } = session
  const generation = captureArtifactShareLifecycle(profileId, userDataPath)
  const assertCurrent = (): void => {
    session.assertCurrent()
    if (!isArtifactShareLifecycleCurrent(profileId, userDataPath, generation)) {
      throw new Error('Artifact records changed')
    }
  }
  let claimed = false
  const scope = {
    cloudUserId: owner,
    cloudProfileId: profileId,
    cloudOrganizationId: '',
    apiOrigin: apiUrl
  }
  return {
    profileId,
    scope,
    intentScope: { ...scope, cloudUserId: session.replayOwner },
    assertCurrent,
    assertCanSend: assertCurrent,
    rateLimitReplay: {
      claim: () => {
        if (claimed) {
          return false
        }
        claimed = true
        return true
      },
      assertCanReplay: assertCurrent
    }
  }
}
