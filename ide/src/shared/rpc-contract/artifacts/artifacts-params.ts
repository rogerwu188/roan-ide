import { z } from 'zod'
import { lazyZodSchema } from '../../schema/lazy-zod-schema'
import {
  ARTIFACT_MAX_CONTENT_BYTES,
  ARTIFACT_MAX_REQUEST_BYTES,
  artifactContentByteLength,
  artifactWriteRequestByteLength
} from '../../artifacts/artifacts'

export const CloudOptions = {
  apiUrl: z.string().max(2_048).optional(),
  authToken: z.string().max(16_384).optional()
}

export const ListOptions = lazyZodSchema(() =>
  z.object({
    ...CloudOptions,
    cursor: z.string().min(1).max(2_048).optional()
  })
)

export const SourceRequest = lazyZodSchema(() =>
  z.object({
    sourceKey: z.string().min(1).max(32_768),
    ...CloudOptions
  })
)

export const WriteRequest = lazyZodSchema(() =>
  z
    .object({
      sourceKey: z.string().min(1).max(32_768),
      content: z
        .string()
        .min(1)
        .max(ARTIFACT_MAX_CONTENT_BYTES)
        .refine((content) => artifactContentByteLength(content) <= ARTIFACT_MAX_CONTENT_BYTES, {
          message: 'Artifact content exceeds the 10 MiB limit.'
        }),
      contentType: z.enum(['text/html', 'text/markdown']),
      fileName: z
        .string()
        .min(1)
        .max(255)
        .refine(
          (name) =>
            name !== '.' &&
            name !== '..' &&
            !/[\\/]/.test(name) &&
            artifactContentByteLength(name) <= 255
        ),
      title: z.string().max(512).optional(),
      ...CloudOptions
    })
    .refine((request) => artifactWriteRequestByteLength(request) <= ARTIFACT_MAX_REQUEST_BYTES, {
      message: 'Artifact request exceeds the supported size.'
    })
)

export const ArtifactsDeleteParams = lazyZodSchema(() =>
  z.object({ id: z.string().min(1), ...CloudOptions })
)

const artifactId = z.string().regex(/^[a-zA-Z0-9_-]{1,128}$/)
export const ReadArtifactParams = lazyZodSchema(() => z.object({ id: artifactId }))
export const PatchArtifactParams = lazyZodSchema(() =>
  z
    .object({
      id: artifactId,
      title: z.string().trim().min(1).max(512).optional(),
      public: z.boolean().optional()
    })
    .refine((input) => input.title !== undefined || input.public !== undefined)
)
