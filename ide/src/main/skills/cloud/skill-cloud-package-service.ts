import { executionGeneration } from '../../roan/roan-execution-session'
import { randomUUID } from 'node:crypto'
import type {
  SkillCloudDownloadGrant,
  SkillCloudInstallTarget,
  SkillCloudOwnedShare,
  SkillCloudOperation,
  SkillCloudOptions,
  SkillCloudPackageDetails,
  SkillCloudPublishRequest,
  SkillCloudPublishResult,
  SkillCloudShare,
  SkillCloudVersion
} from '../../../shared/skills/sharing/skill-cloud-contract'
import { assertSharingUrl, resolveArtifactCloudApiUrl } from '../../artifacts/artifact-cloud-config'
import { withSharingSession } from '../../roan/roan-sharing-session'
import { uploadVersion } from './skill-cloud-version-upload'
import { skillCloudRequest } from './skill-cloud-request'
import { SkillCloudRequestError } from './skill-cloud-request-error'

const ID_PATTERN = /^[A-Za-z0-9_-]{1,128}$/

function id(value: string): string {
  if (!ID_PATTERN.test(value)) {
    throw new Error('skill-cloud-id-invalid')
  }
  return encodeURIComponent(value)
}

async function requestGrant(
  apiUrl: string,
  options: Parameters<typeof skillCloudRequest>[0]
): Promise<SkillCloudDownloadGrant> {
  const grant = await skillCloudRequest<SkillCloudDownloadGrant>(options)
  assertSharingUrl(grant.grant.url, apiUrl)
  return grant
}

export class SkillCloudService {
  constructor(private readonly userDataPath: string) {}

  readonly session = executionGeneration

  async publish(
    request: SkillCloudPublishRequest
  ): Promise<SkillCloudOperation<SkillCloudPublishResult>> {
    const session = this.session()
    const version = await this.publishVersion(request)
    if (version.status !== 'ok') {
      return version
    }
    if (session !== this.session()) {
      throw new Error('skill-share-account-changed')
    }
    const share = await this.createShare(version.value.packageId, request)
    return share.status === 'ok'
      ? { status: 'ok', value: { version: version.value, share: share.value } }
      : share
  }

  publishVersion(
    request: SkillCloudPublishRequest
  ): Promise<SkillCloudOperation<SkillCloudVersion>> {
    return this.withAuth(request, (token, apiUrl, assertCurrent) =>
      uploadVersion(request, token, apiUrl, assertCurrent)
    )
  }

  createShare(
    packageId: string,
    request: SkillCloudOptions & {
      pinnedVersionId?: string
      idempotencyKey?: string
      signal?: AbortSignal
    }
  ): Promise<SkillCloudOperation<SkillCloudShare>> {
    return this.withAuth(request, async (token, apiUrl) => {
      const shared = await skillCloudRequest<{ share: SkillCloudShare }>({
        apiUrl,
        authToken: token,
        path: `/v1/skill-packages/${id(packageId)}/shares`,
        method: 'POST',
        body: {
          pinnedVersionId: request.pinnedVersionId
        },
        idempotencyKey: request.idempotencyKey ?? randomUUID(),
        signal: request.signal
      })
      assertSharingUrl(shared.share.url, apiUrl)
      return shared.share
    })
  }

  resolveShare(
    shareId: string,
    options: SkillCloudOptions
  ): Promise<SkillCloudOperation<{ id: string; version: SkillCloudVersion }>> {
    return this.withoutAuth(options, async (apiUrl) => {
      const result = await skillCloudRequest<{
        share: { id: string; version: SkillCloudVersion }
      }>({ apiUrl, path: `/v1/skill-shares/${id(shareId)}` })
      if (result.share.id !== shareId) {
        throw new Error('skill-cloud-share-mismatch')
      }
      return result.share
    })
  }

  createDownloadGrant(
    shareId: string,
    options: SkillCloudOptions & { versionId?: string; installTarget?: SkillCloudInstallTarget }
  ): Promise<SkillCloudOperation<SkillCloudDownloadGrant>> {
    return this.withoutAuth(options, (apiUrl) =>
      requestGrant(apiUrl, {
        apiUrl,
        path: `/v1/skill-shares/${id(shareId)}/download-grants`,
        method: 'POST',
        body: {
          ...(options.versionId ? { versionId: options.versionId } : {}),
          ...(options.installTarget ? { installTarget: options.installTarget } : {})
        }
      })
    )
  }

  createPackageVersionDownloadGrant(
    packageId: string,
    versionId: string,
    options: SkillCloudOptions & { installTarget?: SkillCloudInstallTarget }
  ): Promise<SkillCloudOperation<SkillCloudDownloadGrant>> {
    return this.withAuth(options, (token, apiUrl) =>
      requestGrant(apiUrl, {
        apiUrl,
        authToken: token,
        path: `/v1/skill-packages/${id(packageId)}/versions/${id(versionId)}/download-grants`,
        method: 'POST',
        body: options.installTarget ? { installTarget: options.installTarget } : {}
      })
    )
  }

  getPackage(
    packageId: string,
    options: SkillCloudOptions
  ): Promise<SkillCloudOperation<SkillCloudPackageDetails>> {
    return this.withAuth(options, async (token, apiUrl) => {
      const result = await skillCloudRequest<{ package: SkillCloudPackageDetails }>({
        apiUrl,
        authToken: token,
        path: `/v1/skill-packages/${id(packageId)}`
      })
      for (const share of result.package.management?.shares ?? []) {
        if (share.url) {
          assertSharingUrl(share.url, apiUrl)
        }
      }
      return result.package
    })
  }

  /** Id of the caller's live package with this name; null when the name is free. */
  findOwnedPackageId(name: string, options: SkillCloudOptions) {
    return this.withAuth(options, async (token, apiUrl) => {
      const found = await skillCloudRequest<{ package: { id: string } }>({
        apiUrl,
        authToken: token,
        path: `/v1/skill-packages/by-name/${encodeURIComponent(name)}`
      }).catch((error: unknown) => {
        // Why: any 404, so an API without this route still publishes the first share.
        if (error instanceof SkillCloudRequestError && error.statusCode === 404) {
          return null
        }
        throw error
      })
      return found?.package.id ?? null
    })
  }

  listOwnedShares(
    options: SkillCloudOptions
  ): Promise<SkillCloudOperation<SkillCloudOwnedShare[]>> {
    return this.withAuth(options, async (token, apiUrl) => {
      const result = await skillCloudRequest<{ shares: SkillCloudOwnedShare[] }>({
        apiUrl,
        authToken: token,
        path: '/v1/skill-shares'
      })
      for (const share of result.shares) {
        assertSharingUrl(share.url, apiUrl)
      }
      return result.shares
    })
  }

  revokeShare(shareId: string, options: SkillCloudOptions): Promise<SkillCloudOperation<void>> {
    return this.withAuth(options, (token, apiUrl) =>
      skillCloudRequest<void>({
        apiUrl,
        authToken: token,
        path: `/v1/skill-shares/${id(shareId)}`,
        method: 'DELETE'
      })
    )
  }

  deletePackage(packageId: string, options: SkillCloudOptions): Promise<SkillCloudOperation<void>> {
    return this.withAuth(options, (token, apiUrl) =>
      skillCloudRequest<void>({
        apiUrl,
        authToken: token,
        path: `/v1/skill-packages/${id(packageId)}`,
        method: 'DELETE'
      })
    )
  }

  private withAuth<T>(
    _options: SkillCloudOptions,
    operation: (token: string, apiUrl: string, assertCurrent: () => void) => Promise<T>
  ): Promise<SkillCloudOperation<T>> {
    return withSharingSession(this.userDataPath, ({ token, apiUrl, assertCurrent }) =>
      operation(token, apiUrl, assertCurrent)
    )
  }

  private async withoutAuth<T>(
    options: SkillCloudOptions,
    operation: (apiUrl: string) => Promise<T>
  ): Promise<SkillCloudOperation<T>> {
    const value = await operation(resolveArtifactCloudApiUrl(options.apiUrl))
    return { status: 'ok', value }
  }
}
