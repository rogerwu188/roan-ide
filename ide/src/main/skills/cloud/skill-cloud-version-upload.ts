import { createHash } from 'node:crypto'
import { uploadSkillPackageToSignedPolicy } from './skill-cloud-direct-upload'
import { startSkillPhaseOperation } from '../observability/skill-operation-observability'
import { skillCloudRequest } from './skill-cloud-request'
import { SkillCloudRequestError } from './skill-cloud-request-error'
import type {
  SkillCloudPublishRequest,
  SkillCloudPackageDetails,
  SkillCloudVersion
} from '../../../shared/skills/sharing/skill-cloud-contract'
function publishUploadIdempotencyKey(request: SkillCloudPublishRequest): string {
  return (
    request.idempotencyKey ??
    createHash('sha256').update(`${request.packageId}\0${request.archiveSha256}`).digest('hex')
  )
}

export async function uploadVersion(
  request: SkillCloudPublishRequest,
  token: string,
  apiUrl: string,
  assertCurrent: () => void
): Promise<SkillCloudVersion> {
  const validId = /^[A-Za-z0-9_-]{1,128}$/
  if (!validId.test(request.packageId)) {
    throw new Error('skill-cloud-id-invalid')
  }
  let upload: {
    upload: {
      id: string
      policy: { url: string; fields: Record<string, string>; expiresAt: string }
    }
  }
  try {
    upload = await skillCloudRequest<typeof upload>({
      apiUrl,
      authToken: token,
      path: '/v1/skill-packages/uploads',
      method: 'POST',
      body: {
        expectedArchiveSha256: request.archiveSha256,
        expectedCompressedBytes: request.compressedBytes
      },
      idempotencyKey: publishUploadIdempotencyKey(request),
      signal: request.signal
    })
  } catch (error) {
    assertCurrent()
    if (error instanceof SkillCloudRequestError && error.statusCode === 401) {
      throw error
    }
    const existing = await skillCloudRequest<{ package: SkillCloudPackageDetails }>({
      apiUrl,
      authToken: token,
      path: `/v1/skill-packages/${encodeURIComponent(request.packageId)}`,
      signal: request.signal
    }).catch(() => null)
    const published = existing?.package.versions.find(
      (version) =>
        version.archiveSha256 === request.archiveSha256 &&
        version.compressedBytes === request.compressedBytes
    )
    if (published) {
      return published
    }
    throw error
  }
  assertCurrent()
  if (!validId.test(upload.upload.id)) {
    throw new Error('skill-cloud-id-invalid')
  }
  const uploadOperation = startSkillPhaseOperation({
    phase: 'upload',
    compressedBytes: request.compressedBytes
  })
  try {
    await uploadSkillPackageToSignedPolicy({
      apiUrl,
      policy: upload.upload.policy,
      archivePath: request.archivePath,
      expectedBytes: request.compressedBytes,
      signal: request.signal,
      onProgress: (bytesSent) =>
        request.onProgress?.({
          phase: 'uploading',
          bytesSent,
          totalBytes: request.compressedBytes
        })
    })
    uploadOperation.complete({
      status: 'complete',
      compressedBytes: request.compressedBytes
    })
  } catch (error) {
    uploadOperation.fail(error)
    throw error
  }
  request.onProgress?.({
    phase: 'finalizing',
    bytesSent: request.compressedBytes,
    totalBytes: request.compressedBytes
  })
  const finalizationOperation = startSkillPhaseOperation({
    phase: 'finalization',
    compressedBytes: request.compressedBytes
  })
  let finalized: { version: SkillCloudVersion }
  try {
    assertCurrent()
    finalized = await skillCloudRequest<{ version: SkillCloudVersion }>({
      apiUrl,
      authToken: token,
      path: `/v1/skill-packages/uploads/${encodeURIComponent(upload.upload.id)}/finalize`,
      method: 'POST',
      body: { releaseNotes: request.releaseNotes },
      idempotencyKey: upload.upload.id,
      signal: request.signal
    })
    if (
      finalized.version.packageId !== request.packageId ||
      finalized.version.archiveSha256 !== request.archiveSha256 ||
      finalized.version.compressedBytes !== request.compressedBytes
    ) {
      throw new Error('skill-cloud-published-package-mismatch')
    }
    finalizationOperation.complete({ status: 'complete' })
  } catch (error) {
    finalizationOperation.fail(error)
    throw error
  }
  return finalized.version
}
