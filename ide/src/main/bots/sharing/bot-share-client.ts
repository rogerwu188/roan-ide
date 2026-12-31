import { readFile } from 'node:fs/promises'
import { schedulerOrigin } from '../../../shared/roan/scheduler-url'
import type { BotAudience } from '../../../shared/bots/bot-share-status'
import { SKILL_PACKAGE_CONTENT_TYPE } from '../../../shared/skills/packages/skill-package-manifest'
import { createHash } from 'node:crypto'
import * as z from 'zod'
import type {
  SkillCloudOperation,
  SkillCloudOptions
} from '../../../shared/skills/sharing/skill-cloud-contract'
import {
  SKILL_CLOUD_UNCODED_ERROR,
  SkillCloudRequestError
} from '../../skills/cloud/skill-cloud-request-error'
import { BOT_SHARE_ERRORS } from '../../../shared/bots/bot-share-errors'
import { lazyZodSchema } from '../../../shared/schema/lazy-zod-schema'

const ID_PATTERN = /^[A-Za-z0-9_-]{1,128}$/
const Id = lazyZodSchema(() => z.string().regex(ID_PATTERN))

const BotCloudVersionSchema = z.object({
  packageId: Id,
  versionId: Id,
  /** The package name, `bot-<id>`. */
  name: z.string(),
  description: z.string(),
  /** The transport manifest's botDigest. */
  packageDigest: z.string(),
  archiveSha256: z.string(),
  compressedBytes: z
    .number()
    .int()
    .positive()
    .max(40 * 1024 * 1024),
  createdAt: z.string(),
  /** The transport manifest; `displayName` is the bot's own name. */
  manifest: z.looseObject({ displayName: z.string() })
})
export type BotCloudVersion = z.infer<typeof BotCloudVersionSchema>

/** A version as a link serves it: who published it (null when the account has no display name) and when. */
const BotSharedVersionSchema = BotCloudVersionSchema.extend({
  publisher: z.object({ displayName: z.string().nullable() }),
  publishedAt: z.string()
})
export type BotSharedVersion = z.infer<typeof BotSharedVersionSchema>

const Members = z.object({ members: z.array(z.object({ id: z.string(), name: z.string() })) })

const BotCloudShareSchema = z.object({
  id: Id,
  url: z.string(),
  project: z.string(),
  memberId: z.string().nullable().optional(),
  pinnedVersionId: Id
})
export type BotCloudShare = z.infer<typeof BotCloudShareSchema>

const BotCloudOwnedShareSchema = BotCloudShareSchema.extend({
  packageId: Id,
  name: z.string(),
  createdAt: z.string(),
  canonical: z.boolean(),
  pinnedVersionId: Id.optional()
})
export type BotCloudOwnedShare = z.infer<typeof BotCloudOwnedShareSchema>

/** A link that no longer serves the version asked about: the owner moved it. */
export type BotShareMoved = { moved: true }

/** Runs a signed-in call; tests pass their own token and address. */
export type BotCloudAuth = <T>(
  operation: (token: string, apiUrl: string) => Promise<T>
) => Promise<SkillCloudOperation<T>>

function id(value: string): string {
  if (!ID_PATTERN.test(value)) {
    throw new Error('bot-cloud-id-invalid')
  }
  return encodeURIComponent(value)
}

const isStatus = (error: unknown, status: number): boolean =>
  error instanceof SkillCloudRequestError && error.statusCode === status

const SIZE_REFUSALS = new Set([
  'skill_package_compressed_size_limit',
  'skill_package_expanded_size_limit',
  'skill_package_total_size_limit',
  'skill_package_storage_quota_exceeded'
])

/** The refusals the owner can act on, as share codes; anything else stays as the cloud sent it. */
export function botShareCloudRefusal(error: unknown): unknown {
  if (!(error instanceof SkillCloudRequestError)) {
    return error
  }
  // Every bot route names its 404s, so an unnamed one is a cloud without bot routes registered.
  if (
    error.code === 'skill_package_bot_sharing_disabled' ||
    (error.statusCode === 404 && error.code === SKILL_CLOUD_UNCODED_ERROR)
  ) {
    return new Error(BOT_SHARE_ERRORS.unavailable)
  }
  if (error.code === 'skill_package_bot_avatar_invalid') {
    return new Error(BOT_SHARE_ERRORS.avatarRefused)
  }
  return SIZE_REFUSALS.has(error.code) ? new Error(BOT_SHARE_ERRORS.tooLarge) : error
}

export class BotShareClient {
  constructor(
    private readonly options: {
      auth: BotCloudAuth
      apiUrl?: string
      fetcher?: typeof fetch
      current?: () => boolean
    }
  ) {}

  static forProfile(_userDataPath: string, _options: SkillCloudOptions = {}): BotShareClient {
    let scope: (() => boolean) | undefined
    return new BotShareClient({
      current: () => scope?.() === true,
      auth: async (operation) => {
        const { siteAccount } = await import('../../roan/site-account')
        const account = await siteAccount()
        if (!account || (scope && !scope())) return { status: 'reconnect-required' }
        scope ??= account.current
        try {
          const value = await operation(account.key, account.baseUrl)
          return account.current() ? { status: 'ok', value } : { status: 'reconnect-required' }
        } catch (error) {
          if (isStatus(error, 401)) return { status: 'reconnect-required' }
          throw error
        }
      }
    })
  }

  private async signed<T>(operation: (token: string, apiUrl: string) => Promise<T>): Promise<T> {
    const result = await this.options.auth(operation)
    if (result.status !== 'ok') throw new Error(BOT_SHARE_ERRORS.signIn)
    return result.value
  }

  private async request<T>(input: {
    apiUrl: string
    authToken: string
    path: string
    method?: string
    body?: unknown
    signal?: AbortSignal
    idempotencyKey?: string
    sha?: string
  }): Promise<T> {
    if (this.options.current && !this.options.current()) throw new Error(BOT_SHARE_ERRORS.reconnect)
    const { apiUrl, authToken, method, path, body, sha, idempotencyKey } = input
    const url = new URL(path, apiUrl)
    if (schedulerOrigin(apiUrl) !== url.origin || !url.pathname.startsWith('/v1/')) {
      throw new Error('bot-cloud-url-invalid')
    }
    const deadline = AbortSignal.timeout(60000)
    const response = await (this.options.fetcher ?? fetch)(url, {
      method: method ?? 'GET',
      redirect: 'error',
      signal: input.signal ? AbortSignal.any([deadline, input.signal]) : deadline,
      headers: {
        Authorization: 'Bearer ' + authToken,
        ...(idempotencyKey ? { 'Idempotency-Key': idempotencyKey } : {}),
        ...(sha
          ? { 'Content-Type': 'application/gzip', 'X-Archive-Sha256': sha }
          : body !== undefined
            ? { 'Content-Type': 'application/json' }
            : {})
      },
      body: sha ? (body as BodyInit) : JSON.stringify(body)
    })
    const data = await response.json().catch(() => null)
    if (!response.ok) {
      const code = data?.detail?.error_code ?? data?.error_code ?? data?.code
      throw botShareCloudRefusal(
        new SkillCloudRequestError(
          response.status,
          typeof code === 'string' ? code : SKILL_CLOUD_UNCODED_ERROR,
          'Bot request failed'
        )
      )
    }
    return data as T
  }

  async audience(name: string, selected?: string): Promise<BotAudience> {
    return this.signed(async (authToken, apiUrl) => {
      const get = (path: string) => this.request<unknown>({ authToken, apiUrl, path })
      const found = await get('/v1/bot-packages/by-name/' + id(name)).catch((error: unknown) => {
        if (isStatus(error, 404)) return null
        throw error
      })
      const existing = found
        ? z.object({ package: z.object({ project: z.string() }) }).parse(found).package.project
        : undefined
      const { projects } = z
        .object({
          projects: z.array(
            z.object({
              name: z.string(),
              display_name: z.string().nullable().optional()
            })
          )
        })
        .parse(await get('/v1/projects'))
      const project =
        existing ?? projects.find((row) => row.name === selected)?.name ?? projects[0]?.name ?? ''
      const { members } = project
        ? Members.parse(
            await get('/v1/bot-packages/members?project=' + encodeURIComponent(project))
          )
        : { members: [] }
      return { project, projects, members, locked: !!existing }
    })
  }

  /** The owner's bot package with this name; null when there is none. */
  findPackageId(name: string): Promise<SkillCloudOperation<string | null>> {
    return this.options.auth(async (token, apiUrl) => {
      const found = await this.request<{ package: { id: string } }>({
        apiUrl,
        authToken: token,
        path: `/v1/bot-packages/by-name/${encodeURIComponent(name)}`
      }).catch((error: unknown) => {
        if (isStatus(error, 404)) {
          return null
        }
        throw error
      })
      return found ? Id.parse(found.package.id) : null
    })
  }

  /** Uploads and finalizes one archive as a new version; a retry of the same archive gets the
   *  version it already made. */
  publishVersion(input: {
    packageId: string
    project: string
    archivePath: string
    archiveSha256: string
    compressedBytes: number
    signal?: AbortSignal
  }): Promise<SkillCloudOperation<BotCloudVersion>> {
    return this.options.auth(async (token, apiUrl) => {
      const bytes = await readFile(input.archivePath)
      if (
        !input.project ||
        bytes.length !== input.compressedBytes ||
        createHash('sha256').update(bytes).digest('hex') !== input.archiveSha256
      ) {
        throw new Error('bot-cloud-archive-mismatch')
      }
      const finalized = await this.request<{ version: unknown }>({
        apiUrl,
        authToken: token,
        path: '/v1/bot-packages?project=' + encodeURIComponent(input.project),
        method: 'POST',
        sha: input.archiveSha256,
        body: bytes,
        signal: input.signal
      })
      const version = BotCloudVersionSchema.parse(finalized.version)
      if (version.packageId !== input.packageId || version.archiveSha256 !== input.archiveSha256) {
        throw new Error('bot-cloud-published-version-mismatch')
      }
      return version
    })
  }

  /** The package's one link, created or moved to `pinnedVersionId` under the cloud's package lock. */
  canonicalShare(
    packageId: string,
    pinnedVersionId: string,
    idempotencyKey: string,
    memberId?: string
  ): Promise<SkillCloudOperation<BotCloudShare & { created: boolean }>> {
    return this.options.auth(async (token, apiUrl) => {
      const result = await this.request<{ share: unknown }>({
        apiUrl,
        authToken: token,
        path: `/v1/bot-packages/${id(packageId)}/shares`,
        method: 'POST',
        body: { pinnedVersionId, memberId },
        idempotencyKey
      })
      const share = BotCloudShareSchema.extend({ created: z.boolean() }).parse(result.share)
      if ((share.memberId ?? undefined) !== memberId) throw new Error('bot-recipient-mismatch')
      return checkedLink(share, apiUrl)
    })
  }

  /** Moves a link to a newer version, only from the version the owner last saw it on. Null when the
   *  link is stopped or gone; moved when it no longer serves `expectedVersionId`. */
  repointShare(
    shareId: string,
    body: { pinnedVersionId: string; expectedVersionId: string },
    idempotencyKey: string
  ): Promise<SkillCloudOperation<BotCloudShare | BotShareMoved | null>> {
    return this.options.auth(async (token, apiUrl) => {
      try {
        const result = await this.request<{ share: unknown }>({
          apiUrl,
          authToken: token,
          path: `/v1/bot-shares/${id(shareId)}`,
          method: 'PATCH',
          body,
          idempotencyKey
        })
        return checkedLink(BotCloudShareSchema.parse(result.share), apiUrl)
      } catch (error) {
        if (isStatus(error, 404)) {
          return null
        }
        if (isStatus(error, 409)) {
          return { moved: true as const }
        }
        throw error
      }
    })
  }

  /** False when the link was already stopped. */
  revokeShare(shareId: string): Promise<SkillCloudOperation<boolean>> {
    return this.options.auth(async (token, apiUrl) => {
      try {
        await this.request<void>({
          apiUrl,
          authToken: token,
          path: `/v1/bot-shares/${id(shareId)}`,
          method: 'DELETE'
        })
        return true
      } catch (error) {
        if (isStatus(error, 404)) {
          return false
        }
        throw error
      }
    })
  }

  listShares(
    includeRecipients = false
  ): Promise<SkillCloudOperation<(BotCloudOwnedShare & { memberName?: string })[]>> {
    return this.options.auth(async (token, apiUrl) => {
      const result = await this.request<{ shares: unknown }>({
        apiUrl,
        authToken: token,
        path: '/v1/bot-shares'
      })
      const shares = z
        .array(BotCloudOwnedShareSchema)
        .parse(result.shares)
        .map((share) => checkedLink(share, apiUrl))
      if (!includeRecipients) return shares
      const byProject = new Map<string, Map<string, string>>()
      for (const { memberId, project } of shares) {
        if (!memberId || byProject.has(project)) continue
        const members: BotAudience['members'] = await this.request<unknown>({
          authToken: token,
          apiUrl,
          path: '/v1/bot-packages/members?project=' + encodeURIComponent(project)
        })
          .then((response) => Members.parse(response).members)
          .catch(() => [])
        byProject.set(project, new Map(members.map((member) => [member.id, member.name] as const)))
      }
      return shares.map((share) =>
        share.memberId
          ? { ...share, memberName: byProject.get(share.project)?.get(share.memberId) }
          : share
      )
    })
  }

  async resolveShare(
    shareId: string,
    versionId?: string
  ): Promise<BotSharedVersion | BotShareMoved | null> {
    const query = versionId ? '?versionId=' + id(versionId) : ''
    return this.readLink(async (authToken, apiUrl) => {
      const result = await this.request<{ share: { version: unknown } }>({
        authToken,
        apiUrl,
        path: '/v1/bot-shares/' + id(shareId) + query
      })
      return BotSharedVersionSchema.parse(result.share.version)
    })
  }

  private async readLink<T>(
    operation: (token: string, apiUrl: string) => Promise<T>
  ): Promise<T | BotShareMoved | null> {
    try {
      return await this.signed(operation)
    } catch (error) {
      if (isStatus(error, 404)) return null
      if (isStatus(error, 409)) return { moved: true }
      throw error
    }
  }

  async downloadGrant(shareId: string, versionId: string) {
    return this.readLink(async (authToken, apiUrl) => {
      const result = await this.request<{
        grant: { url: string; expiresAt: string }
        version: unknown
      }>({
        authToken,
        apiUrl,
        path: '/v1/bot-shares/' + id(shareId) + '/download-grants',
        method: 'POST',
        body: { versionId }
      })
      const version = BotSharedVersionSchema.parse(result.version)
      const url = new URL(result.grant.url, apiUrl)
      if (
        version.versionId !== versionId ||
        url.origin !== apiUrl ||
        url.username ||
        url.password ||
        !/^\/v1\/bot-downloads\/[A-Za-z0-9_-]+$/.test(url.pathname)
      ) {
        throw new Error('skill-download-origin-rejected')
      }
      const fetcher: typeof fetch = async (target, init) => {
        if (String(target) !== url.href) throw new Error('skill-download-url-rejected')
        return this.signed(async (key, baseUrl) => {
          if (apiUrl !== baseUrl || key !== authToken) throw new Error(BOT_SHARE_ERRORS.reconnect)
          const response = await (this.options.fetcher ?? fetch)(url, {
            ...init,
            headers: { Authorization: 'Bearer ' + key },
            redirect: 'error'
          })
          if (response.headers.get('content-type')?.split(';')[0] !== 'application/gzip')
            return response
          const headers = new Headers(response.headers)
          headers.set('content-type', SKILL_PACKAGE_CONTENT_TYPE)
          return new Response(response.body, { status: response.status, headers })
        })
      }
      return { grant: { ...result.grant, url: url.href }, version, apiUrl, fetcher }
    })
  }
}

function checkedLink<T extends { url: string; id: string }>(share: T, apiUrl: string): T {
  const url = new URL(share.url, apiUrl)
  if (
    url.origin !== apiUrl ||
    url.username ||
    url.password ||
    url.search ||
    url.hash ||
    !['/v1/bots/share/' + share.id, '/bots/share/' + share.id].includes(url.pathname)
  ) {
    throw new Error('bot-cloud-url-invalid')
  }
  return { ...share, url: url.href }
}
