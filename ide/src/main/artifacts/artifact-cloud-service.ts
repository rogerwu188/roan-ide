import { randomUUID } from 'node:crypto'
import type {
  ArtifactCloudOperation,
  ArtifactCloudOptions,
  ArtifactDetails,
  ArtifactPatch,
  ArtifactListOptions,
  ArtifactListPage,
  ArtifactListItem,
  ArtifactPublishedLink,
  ArtifactPublishResult,
  ArtifactWriteRequest
} from '../../shared/artifacts/artifacts'
import { assertArtifactSharingAllowed } from '../../shared/artifacts/artifact-sharing-gate'
import { withSharingSession } from '../roan/roan-sharing-session'
import {
  getArtifactShareRecord,
  syncArtifactExpiration,
  refreshArtifactShareRecordExpiration,
  removeArtifactShareRecords
} from './artifact-share-record-store'
import { artifactRequest, artifactWriteBody } from './artifact-cloud-request'
import { ArtifactPublisher } from './artifact-publisher'
import { RoanCloudRequestError } from '../roan-profiles/cloud-auth/profile-cloud-client'
import { isTeamFeatureBlocked } from '../roan-profiles/cloud-auth/active-team-capabilities'
import { ROAN_CLOUD_TEAM_POLICY_FLAGS } from '../../shared/roan-profiles/roan-cloud-team-policy'

import { type ArtifactAuthContext, artifactAuthContext } from './artifact-cloud-auth-context'

async function deleteArtifactRequest(
  apiUrl: string,
  token: string,
  path: string,
  auth: ArtifactAuthContext,
  editToken?: string
): Promise<void> {
  try {
    await artifactRequest<void>(apiUrl, token, path, {
      method: 'DELETE',
      rateLimitReplay: auth.rateLimitReplay,
      ...(editToken ? { editToken } : {})
    })
  } catch (error) {
    if (
      !(error instanceof RoanCloudRequestError) ||
      error.statusCode !== 404 ||
      error.errorCode !== 'artifact_not_found'
    ) {
      throw error
    }
  }
}

export class ArtifactCloudService {
  private readonly publisher: ArtifactPublisher

  /** Read the publish gate per request; revoking old links remains available when publishing is disabled. */
  constructor(
    private readonly userDataPath: string,
    private readonly isSharingEnabled: () => boolean
  ) {
    this.publisher = new ArtifactPublisher(userDataPath)
  }

  list(options: ArtifactListOptions): Promise<ArtifactCloudOperation<ArtifactListPage>> {
    return this.withAuth(options, async (token, apiUrl, auth) => {
      const query = options.cursor ? `?cursor=${encodeURIComponent(options.cursor)}` : ''
      return artifactRequest<ArtifactListPage>(apiUrl, token, query, {
        rateLimitReplay: auth.rateLimitReplay
      })
    })
  }

  read(id: string): Promise<ArtifactCloudOperation<ArtifactDetails>> {
    return this.withAuth({}, (token, apiUrl, auth) =>
      artifactRequest<ArtifactDetails>(apiUrl, token, `/${encodeURIComponent(id)}`, {
        rateLimitReplay: auth.rateLimitReplay
      })
    )
  }

  patch(input: ArtifactPatch): Promise<ArtifactCloudOperation<ArtifactListItem>> {
    const change = (token: string, apiUrl: string, auth: ArtifactAuthContext) =>
      this.patchItem(input, token, apiUrl, auth)
    return input.public ? this.withSharingAuth({}, change) : this.withAuth({}, change)
  }

  private patchItem(
    { id, title, public: visible }: ArtifactPatch,
    token: string,
    apiUrl: string,
    auth: ArtifactAuthContext
  ) {
    return this.publisher.runForSlug(id, auth, async () => {
      auth.assertCanSend()
      const item = await artifactRequest<ArtifactListItem>(
        apiUrl,
        token,
        `/${encodeURIComponent(id)}`,
        {
          method: 'PATCH',
          body: { title, public: visible },
          rateLimitReplay: auth.rateLimitReplay
        }
      )
      await syncArtifactExpiration(
        auth.profileId,
        this.userDataPath,
        auth.scope,
        id,
        item.artifact.expiresAt,
        auth.assertCurrent
      )
      return item
    })
  }

  getPublishedLink(
    request: ArtifactCloudOptions & { sourceKey: string }
  ): Promise<ArtifactCloudOperation<ArtifactPublishedLink | null>> {
    return this.withAuth(request, async (token, apiUrl, auth) => {
      const record = await getArtifactShareRecord(
        auth.profileId,
        this.userDataPath,
        request.sourceKey,
        auth.scope
      )
      // The read waited on the disk; a sign-out meanwhile must not hand back its link.
      auth.assertCurrent()
      if (!record) {
        return null
      }
      try {
        const item = await artifactRequest<ArtifactDetails>(
          apiUrl,
          token,
          `/${encodeURIComponent(record.slug)}`,
          {
            rateLimitReplay: auth.rateLimitReplay
          }
        )
        return { slug: record.slug, shareUrl: item.shareUrl }
      } catch (error) {
        if (
          !(error instanceof RoanCloudRequestError) ||
          error.statusCode !== 404 ||
          error.errorCode !== 'artifact_not_found'
        ) {
          throw error
        }
        await removeArtifactShareRecords(
          auth.profileId,
          this.userDataPath,
          auth.scope,
          { slug: record.slug },
          auth.assertCurrent
        )
        return null
      }
    })
  }

  // Keep gate failures asynchronous for callers’ promise chains.
  async share(request: ArtifactWriteRequest): Promise<ArtifactCloudOperation<ArtifactListItem>> {
    const idempotencyKey = randomUUID()
    return this.withSharingAuth(request, async (token, apiUrl, auth) => {
      const { item } = await this.publisher.publish(request, token, apiUrl, auth, idempotencyKey)
      return item.shareUrl
        ? item
        : this.patchItem({ id: item.artifact.slug, public: true }, token, apiUrl, auth)
    })
  }

  async publish(
    request: ArtifactWriteRequest
  ): Promise<ArtifactCloudOperation<ArtifactPublishResult>> {
    const idempotencyKey = randomUUID()
    return this.withSharingAuth(request, (token, apiUrl, auth) =>
      this.publisher.publish(request, token, apiUrl, auth, idempotencyKey)
    )
  }

  async update(request: ArtifactWriteRequest): Promise<ArtifactCloudOperation<ArtifactListItem>> {
    return this.withSharingAuth(request, (token, apiUrl, auth) =>
      this.publisher.runForSource(request.sourceKey, auth, async () => {
        auth.assertCurrent()
        const record = await getArtifactShareRecord(
          auth.profileId,
          this.userDataPath,
          request.sourceKey,
          auth.scope
        )
        if (!record) {
          throw new Error('This file has not been shared from the active ROAN IDE profile.')
        }
        return this.publisher.runForSlug(record.slug, auth, async () => {
          auth.assertCanSend()
          const response = await artifactRequest<ArtifactListItem>(
            apiUrl,
            token,
            `/${record.slug}`,
            {
              method: 'PUT',
              editToken: record.editToken,
              body: artifactWriteBody(request),
              rateLimitReplay: auth.rateLimitReplay
            }
          )
          await refreshArtifactShareRecordExpiration(
            auth.profileId,
            this.userDataPath,
            request.sourceKey,
            auth.scope,
            record,
            response.artifact.expiresAt,
            auth.assertCurrent
          )
          return response
        })
      })
    )
  }

  unshare(
    request: ArtifactCloudOptions & { sourceKey: string }
  ): Promise<ArtifactCloudOperation<void>> {
    return this.withAuth(request, (token, apiUrl, auth) =>
      this.publisher.runForSource(request.sourceKey, auth, async () => {
        auth.assertCurrent()
        const record = await getArtifactShareRecord(
          auth.profileId,
          this.userDataPath,
          request.sourceKey,
          auth.scope
        )
        if (!record) {
          throw new Error('This file has not been shared from the active ROAN IDE profile.')
        }
        await this.patchItem({ id: record.slug, public: false }, token, apiUrl, auth)
      })
    )
  }

  delete(id: string, options: ArtifactCloudOptions): Promise<ArtifactCloudOperation<void>> {
    return this.withAuth(options, (token, apiUrl, auth) =>
      this.publisher.runForSlug(id, auth, async () => {
        auth.assertCanSend()
        await deleteArtifactRequest(apiUrl, token, `/${encodeURIComponent(id)}`, auth)
        await removeArtifactShareRecords(
          auth.profileId,
          this.userDataPath,
          auth.scope,
          { slug: id },
          auth.assertCurrent
        )
      })
    )
  }

  private async withSharingAuth<T>(
    options: ArtifactCloudOptions,
    operation: (token: string, apiUrl: string, auth: ArtifactAuthContext) => Promise<T>
  ): Promise<ArtifactCloudOperation<T>> {
    const assertAllowed = (): void => {
      if (isTeamFeatureBlocked(ROAN_CLOUD_TEAM_POLICY_FLAGS.artifactSharing)) {
        throw new Error('Artifact sharing is turned off by your team.')
      }
      assertArtifactSharingAllowed(this.isSharingEnabled)
    }
    assertAllowed()
    return this.withAuth(options, (token, apiUrl, auth) => {
      assertAllowed()
      return operation(token, apiUrl, auth)
    })
  }

  private async withAuth<T>(
    _options: ArtifactCloudOptions,
    operation: (token: string, apiUrl: string, auth: ArtifactAuthContext) => Promise<T>
  ): Promise<ArtifactCloudOperation<T>> {
    return withSharingSession(this.userDataPath, async (session) => {
      const auth = artifactAuthContext(session, this.userDataPath)
      const value = await operation(session.token, session.apiUrl, auth)
      auth.assertCurrent()
      return value
    })
  }
}
