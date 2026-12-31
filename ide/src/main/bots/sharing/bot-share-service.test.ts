import { botShareForRecipient, botShareStatusOf } from '../../../shared/bots/bot-share-status'
import { botLinkId } from '../../../shared/bots/bot-site-link'
import { createHash } from 'node:crypto'
import { mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import {
  BOT_PACKAGE_MANIFEST_PATH,
  BOT_PACKAGE_NEWER_ERROR
} from '../../../shared/bots/bot-package'
import { BOT_SHARE_ERRORS } from '../../../shared/bots/bot-share-errors'

import {
  SKILL_CLOUD_UNCODED_ERROR,
  SkillCloudRequestError
} from '../../skills/cloud/skill-cloud-request-error'
import { writeSkillTarGzip } from '../../skills/package-archive/skill-package-tar'
import { makeTestBot } from '../bot.test-fixture'
import { useBotToolCredentialsRoot } from '../bot-tool-credentials'
import { BotShareCandidates } from './bot-package-export'
import { BOT_TRANSPORT_MANIFEST_PATH, botPackageDigest } from './bot-package-transport'
import { botShareCloudRefusal, BotShareClient } from './bot-share-client'
import { classifyBotShareReviewFailure } from './bot-share-receive'
import { BotShareService } from './bot-share-service'
import { readBotShareable } from './bot-share-sources'

let root: string

beforeEach(async () => {
  root = await mkdtemp(join(tmpdir(), 'roan-bot-share-service-test-'))
  useBotToolCredentialsRoot(join(root, 'credentials'))
})

afterEach(async () => {
  useBotToolCredentialsRoot(null)
  await rm(root, { recursive: true, force: true })
})

// STA-16989: an older pick that finished late replaced the newer pick's preview, which then expired.
it("never lets an older build's preview replace the newer one's", async () => {
  const bot = makeTestBot({ id: '3f2b6c1e-8d4a-4b7e-9c1f-5a6d7e8f9a0b', name: 'Release notes' })
  const home = join(root, 'home')
  await mkdir(home, { recursive: true })
  await writeFile(join(home, 'SOUL.md'), '# Release notes\n')
  const shareable = await readBotShareable({ bot, home, automations: [] })
  let finishOlder: () => void = () => {}
  const olderRead = new Promise<void>((resolve) => {
    finishOlder = resolve
  })
  let reads = 0
  const candidates = new BotShareCandidates(join(root, 'candidates'))
  const service = new BotShareService({
    // Local-only builds never ask the cloud for the package id.
    client: new BotShareClient({
      auth: async () => {
        throw new Error('not signed in')
      }
    }),
    candidates,
    readShareable: async () => {
      reads += 1
      if (reads === 1) {
        await olderRead
      }
      return shareable
    }
  })
  try {
    const older = service.prepare(bot, {}, { localOnly: true })
    const newer = await service.prepare(bot, {}, { localOnly: true })

    finishOlder()

    await expect(older).rejects.toThrow(BOT_SHARE_ERRORS.prepareAgain)
    expect(candidates.get(newer.candidate.candidateId)).not.toBeNull()
  } finally {
    await candidates.dispose()
  }
})

it('classifies receive failures by category while leaving unknown, existing, and sharer errors alone', () => {
  for (const error of [
    new SkillCloudRequestError(408, SKILL_CLOUD_UNCODED_ERROR, 'Request timeout'),
    new SkillCloudRequestError(425, SKILL_CLOUD_UNCODED_ERROR, 'Too early'),
    new SkillCloudRequestError(429, 'skill_rate_limit_exceeded', 'Too many requests'),
    new SkillCloudRequestError(503, 'skill_download_disabled', 'Downloads disabled'),
    new SkillCloudRequestError(502, SKILL_CLOUD_UNCODED_ERROR, 'The skill Cloud request failed.'),
    new Error('skill-download-transport-failed'),
    Object.assign(new Error('skill-download-transport-failed'), { statusCode: 408 }),
    Object.assign(new Error('skill-download-transport-failed'), { statusCode: 425 }),
    Object.assign(new Error('skill-download-transport-failed'), { statusCode: 429 }),
    Object.assign(new Error('skill-download-transport-failed'), { statusCode: 503 }),
    new Error('skill-cloud-request-timeout'),
    new TypeError('fetch failed'),
    new Error('net::ERR_PROXY_CONNECTION_FAILED'),
    new Error('net::ERR_CERT_AUTHORITY_INVALID'),
    new Error('Proxy settings are invalid'),
    Object.assign(new TypeError('fetch failed'), {
      cause: Object.assign(new Error('self-signed'), { code: 'DEPTH_ZERO_SELF_SIGNED_CERT' })
    })
  ]) {
    const mapped = classifyBotShareReviewFailure(error)
    expect(mapped instanceof Error ? mapped.message : '').toBe(BOT_SHARE_ERRORS.unreachable)
  }

  const newer = new Error(BOT_PACKAGE_NEWER_ERROR)
  expect(classifyBotShareReviewFailure(newer)).toBe(newer)

  for (const cause of [
    Object.assign(new Error('skill-download-transport-failed'), { statusCode: 403 }),
    Object.assign(new Error('skill-download-transport-failed'), { statusCode: 400 }),
    ...[
      'skill-download-size-mismatch',
      'skill-download-size-limit',
      'skill-download-archive-digest-mismatch',
      'skill-download-content-type-invalid',
      'skill-download-origin-rejected',
      'skill-download-url-rejected',
      'skill-download-grant-expired',
      'bot-package-invalid',
      'bot-package-digest-mismatch',
      'bot-package-identity-mismatch',
      'bot-package-transport-invalid',
      'bot-package-soul-invalid',
      'bot-package-undeclared-part',
      'skill-package-tar-truncated',
      'skill-package-file-digest-mismatch'
    ].map((code) => new Error(code))
  ]) {
    const mapped = classifyBotShareReviewFailure(cause)
    expect(mapped instanceof Error ? mapped.message : '').toBe(BOT_SHARE_ERRORS.packageInvalid)
  }

  // Unknown, local disk, and existing share codes stay untouched.
  for (const error of [
    new SkillCloudRequestError(400, 'skill_share_request_invalid', 'Bad request'),
    new Error('skill-download-write-failed'),
    new Error('skill-package-extraction-write-failed'),
    Object.assign(new Error('disk full'), { code: 'ENOSPC' }),
    new Error('unexpected failure'),
    new Error(BOT_SHARE_ERRORS.unavailable)
  ]) {
    expect(classifyBotShareReviewFailure(error)).toBe(error)
  }

  // Sharer-side cloud refusal mapping stays unchanged for 429/5xx/fetch errors.
  const rateLimited = new SkillCloudRequestError(429, 'skill_rate_limit_exceeded', 'Slow down')
  const serverError = new SkillCloudRequestError(503, 'skill_download_disabled', 'Unavailable')
  const fetchError = new TypeError('fetch failed')
  expect(botShareCloudRefusal(rateLimited)).toBe(rateLimited)
  expect(botShareCloudRefusal(serverError)).toBe(serverError)
  expect(botShareCloudRefusal(fetchError)).toBe(fetchError)
  const disabled = botShareCloudRefusal(
    new SkillCloudRequestError(503, 'skill_package_bot_sharing_disabled', 'Disabled')
  )
  expect(disabled instanceof Error ? disabled.message : '').toBe(BOT_SHARE_ERRORS.unavailable)
})

function reviewService(fetcher: typeof fetch, downloadRoot: string): BotShareService {
  const candidates = new BotShareCandidates(join(root, 'candidates'))
  return new BotShareService({
    client: new BotShareClient({
      fetcher,
      auth: async (operation) => ({
        status: 'ok',
        value: await operation('fixture', 'https://site.example')
      })
    }),
    candidates,
    readShareable: async () => {
      throw new Error('unused')
    },
    download: {
      temporaryRoot: downloadRoot,
      allowedOrigins: ['https://site.example'],
      requireHttps: true,
      fetcher
    }
  })
}

async function newerSchemaArchive(): Promise<{
  bytes: Buffer
  archiveSha256: string
  compressedBytes: number
  botDigest: string
}> {
  const soul = Buffer.from('# Secret Soul Text Should Never Appear In Logs\n', 'utf8')
  const manifest = Buffer.from(JSON.stringify({ schemaVersion: 2, name: 'Future Bot' }), 'utf8')
  const sha = (buf: Buffer): string => createHash('sha256').update(buf).digest('hex')
  const files = [
    {
      path: 'SOUL.md',
      size: soul.length,
      executable: false,
      classification: 'text' as const,
      sha256: sha(soul),
      identitySha256: sha(soul),
      role: 'soul'
    },
    {
      path: BOT_PACKAGE_MANIFEST_PATH,
      size: manifest.length,
      executable: false,
      classification: 'text' as const,
      sha256: sha(manifest),
      identitySha256: sha(manifest),
      role: 'manifest'
    }
  ]
  const botDigest = botPackageDigest(files)
  const transport = Buffer.from(
    JSON.stringify({
      schemaVersion: 1,
      kind: 'bot',
      packageId: 'pkg_future_1',
      versionId: 'ver_future_1',
      name: 'bot-future',
      displayName: 'Future Bot',
      description: 'Made by a newer ROAN IDE',
      createdAt: '2026-12-01T00:00:00Z',
      files,
      botDigest
    }),
    'utf8'
  )
  const archivePath = join(root, 'future.tar.gz')
  const written = await writeSkillTarGzip(archivePath, [
    {
      path: BOT_TRANSPORT_MANIFEST_PATH,
      size: transport.length,
      executable: false,
      bytes: transport
    },
    { path: 'SOUL.md', size: soul.length, executable: false, bytes: soul },
    { path: BOT_PACKAGE_MANIFEST_PATH, size: manifest.length, executable: false, bytes: manifest }
  ])
  return {
    bytes: await readFile(archivePath),
    archiveSha256: written.archiveSha256,
    compressedBytes: written.compressedBytes,
    botDigest
  }
}

it('logs only step and sanitized status or code on review failure without URLs, tokens or contents', async () => {
  const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
  const secretToken = 'secret-grant-token-98765'
  const secretUrl = `https://site.example/v1/bot-downloads/${secretToken}`
  const downloadRoot = join(root, 'downloads')
  try {
    // 1. resolve failure (HTTP 503 with sensitive text in body)
    const resolveFail = reviewService(
      async () =>
        new Response(
          JSON.stringify({
            code: 'skill_download_disabled',
            message: `Blocked ${secretUrl} Bearer ${secretToken}`
          }),
          { status: 503, headers: { 'content-type': 'application/json' } }
        ),
      downloadRoot
    )
    await expect(resolveFail.review('share_fake_1')).rejects.toThrow(BOT_SHARE_ERRORS.unreachable)
    expect(warn).toHaveBeenCalledTimes(1)
    const resolveLog = String(warn.mock.calls[0]?.[0] ?? '')
    expect(resolveLog).toContain('step=resolve')
    expect(resolveLog).toContain('status=503')
    expect(resolveLog).toContain('code=skill_download_disabled')
    expect(resolveLog).not.toContain('https://')
    expect(resolveLog).not.toContain(secretToken)
    expect(resolveLog).not.toContain('share_fake_1')

    // 2. download failure (wrong content type from signed URL)
    warn.mockClear()
    const archive = await newerSchemaArchive()
    const version = {
      packageId: 'pkg_future_1',
      versionId: 'ver_future_1',
      name: 'bot-future',
      description: 'Made by a newer ROAN IDE',
      packageDigest: archive.botDigest,
      archiveSha256: archive.archiveSha256,
      compressedBytes: archive.compressedBytes,
      createdAt: '2026-12-01T00:00:00Z',
      manifest: { displayName: 'Future Bot' },
      publisher: { displayName: 'Alex' },
      publishedAt: '2026-12-01T00:00:00Z'
    }
    const grant = { url: secretUrl, expiresAt: '2099-01-01T00:00:00.000Z' }
    const downloadFail = reviewService(async (input) => {
      const url = String(input)
      if (url.endsWith('/v1/bot-shares/share_fake_2')) {
        return Response.json({ share: { version } })
      }
      if (url.endsWith('/download-grants')) {
        return Response.json({ grant, version })
      }
      return new Response('<html>oops</html>', {
        status: 200,
        headers: { 'content-type': 'text/html' }
      })
    }, downloadRoot)
    await expect(downloadFail.review('share_fake_2')).rejects.toThrow(
      BOT_SHARE_ERRORS.packageInvalid
    )
    expect(warn).toHaveBeenCalledTimes(1)
    const downloadLog = String(warn.mock.calls[0]?.[0] ?? '')
    expect(downloadLog).toContain('step=download')
    expect(downloadLog).toContain('code=skill-download-content-type-invalid')
    expect(downloadLog).not.toContain('https://')
    expect(downloadLog).not.toContain(secretToken)

    // 2b. download failure (storage HTTP 403 on invalid/expired signed grant -> packageInvalid, 503 -> unreachable)
    warn.mockClear()
    const download403 = reviewService(async (input) => {
      const url = String(input)
      if (url.endsWith('/v1/bot-shares/share_fake_403')) {
        return Response.json({ share: { version } })
      }
      if (url.endsWith('/download-grants')) {
        return Response.json({ grant, version })
      }
      return new Response('<Error><Code>ExpiredToken</Code></Error>', { status: 403 })
    }, downloadRoot)
    await expect(download403.review('share_fake_403')).rejects.toThrow(
      BOT_SHARE_ERRORS.packageInvalid
    )
    expect(warn).toHaveBeenCalledTimes(1)
    const download403Log = String(warn.mock.calls[0]?.[0] ?? '')
    expect(download403Log).toContain('step=download')
    expect(download403Log).toContain('status=403')
    expect(download403Log).toContain('code=skill-download-transport-failed')
    expect(download403Log).not.toContain('https://')
    expect(download403Log).not.toContain(secretToken)

    warn.mockClear()
    const download503 = reviewService(async (input) => {
      const url = String(input)
      if (url.endsWith('/v1/bot-shares/share_fake_503')) {
        return Response.json({ share: { version } })
      }
      if (url.endsWith('/download-grants')) {
        return Response.json({ grant, version })
      }
      return new Response('unavailable', { status: 503 })
    }, downloadRoot)
    await expect(download503.review('share_fake_503')).rejects.toThrow(BOT_SHARE_ERRORS.unreachable)
    expect(warn).toHaveBeenCalledTimes(1)
    const download503Log = String(warn.mock.calls[0]?.[0] ?? '')
    expect(download503Log).toContain('step=download')
    expect(download503Log).toContain('status=503')
    expect(download503Log).not.toContain('https://')
    expect(download503Log).not.toContain(secretToken)

    // 3. unpack failure (newer schema archive)
    warn.mockClear()
    const unpackFail = reviewService(async (input) => {
      const url = String(input)
      if (url.endsWith('/v1/bot-shares/share_fake_3')) {
        return Response.json({ share: { version } })
      }
      if (url.endsWith('/download-grants')) {
        return Response.json({ grant, version })
      }
      return new Response(new Uint8Array(archive.bytes), {
        status: 200,
        headers: {
          'content-type': 'application/gzip',
          'content-length': String(archive.compressedBytes)
        }
      })
    }, downloadRoot)
    await expect(unpackFail.review('share_fake_3')).rejects.toThrow(BOT_PACKAGE_NEWER_ERROR)
    expect(warn).toHaveBeenCalledTimes(1)
    const unpackLog = String(warn.mock.calls[0]?.[0] ?? '')
    expect(unpackLog).toContain('step=unpack')
    expect(unpackLog).toContain(`code=${BOT_PACKAGE_NEWER_ERROR}`)
    expect(unpackLog).not.toContain('https://')
    expect(unpackLog).not.toContain(secretToken)
    expect(unpackLog).not.toContain('Secret Soul Text')

    // 4. arbitrary error message containing URL and token is scrubbed to code=unknown
    warn.mockClear()
    const unknownFail = reviewService(async () => {
      throw new Error(`Unexpected error contacting ${secretUrl} token=${secretToken}`)
    }, downloadRoot)
    await expect(unknownFail.review('share_fake_4')).rejects.toThrow('Unexpected error')
    expect(warn).toHaveBeenCalledTimes(1)
    const unknownLog = String(warn.mock.calls[0]?.[0] ?? '')
    expect(unknownLog).toContain('step=resolve')
    expect(unknownLog).toContain('code=unknown')
    expect(unknownLog).not.toContain('https://')
    expect(unknownLog).not.toContain(secretToken)
  } finally {
    warn.mockRestore()
  }
})

it('rejects a download grant for a different origin before sending any credentials there', async () => {
  const calls: string[] = []
  const client = new BotShareClient({
    auth: async (operation) => ({
      status: 'ok',
      value: await operation('fixture', 'https://site.example')
    }),
    fetcher: async (input) => {
      calls.push(String(input))
      return Response.json({
        grant: { url: 'https://unrelated.example/v1/bot-downloads/key' },
        version: {
          packageId: 'pack',
          versionId: 'version',
          name: 'bot',
          description: '',
          packageDigest: 'abc',
          archiveSha256: 'abc',
          compressedBytes: 1,
          createdAt: '',
          manifest: { displayName: 'Example' },
          publisher: { displayName: 'Alice' },
          publishedAt: ''
        }
      })
    }
  })
  await expect(client.downloadGrant('share', 'version')).rejects.toThrow(
    'skill-download-origin-rejected'
  )
  expect(calls).toEqual(['https://site.example/v1/bot-shares/share/download-grants'])
})

it('keeps package bytes and a member-only link scoped to the selected site and project', async () => {
  const site = 'http://127.0.0.1:9876'
  const archivePath = join(root, 'bot.gz')
  const data = Buffer.from('sample package')
  await writeFile(archivePath, data)
  const archiveSha256 = createHash('sha256').update(data).digest('hex')
  const share = {
    id: 'link',
    url: site + '/v1/bots/share/link',
    pinnedVersionId: 'v1',
    project: 'a b',
    memberId: 'person',
    created: true
  }
  const client = new BotShareClient({
    auth: async (operation) => ({ status: 'ok', value: await operation('fixture', site) }),
    fetcher: async (input, init) => {
      const url = new URL(String(input))
      expect(url.origin).toBe(site)
      expect(init?.redirect).toBe('error')
      expect(new Headers(init?.headers).get('Authorization')).toBe('Bearer fixture')
      if (url.pathname === '/v1/bot-packages') {
        expect(url.searchParams.get('project')).toBe('a b')
        expect(init?.body).toEqual(data)
        expect(new Headers(init?.headers).get('X-Archive-Sha256')).toBe(archiveSha256)
        return Response.json({
          version: {
            packageId: 'pack',
            versionId: 'v1',
            name: 'bot',
            description: '',
            packageDigest: 'hash',
            compressedBytes: data.length,
            archiveSha256,
            createdAt: '',
            manifest: { displayName: 'Demo' }
          }
        })
      }
      expect(url.pathname).toBe('/v1/bot-packages/pack/shares')
      expect(JSON.parse(String(init?.body))).toEqual({ pinnedVersionId: 'v1', memberId: 'person' })
      return Response.json({ share })
    }
  })
  await expect(
    client.publishVersion({
      project: 'a b',
      packageId: 'pack',
      archivePath,
      archiveSha256,
      compressedBytes: data.length
    })
  ).resolves.toMatchObject({ status: 'ok' })
  await expect(client.canonicalShare('pack', 'v1', 'nonce', 'person')).resolves.toEqual({
    status: 'ok',
    value: share
  })
})

it('checks the active site for pasted URLs, updates a pinned version and revokes the link', async () => {
  const site = 'https://team.example'
  const share = {
    id: 'sample',
    project: 'demo',
    url: site + '/v1/bots/share/sample',
    pinnedVersionId: 'v2'
  }
  expect(botLinkId(share.url, site)).toBe('sample')
  expect(botLinkId('roan://bots/share/sample', site)).toBe('sample')
  expect(botLinkId(share.url, 'https://elsewhere.example')).toBeNull()
  expect(botLinkId(share.url + '?token=invalid', site)).toBeNull()
  const calls: string[] = []
  const client = new BotShareClient({
    auth: async (operation) => ({ status: 'ok', value: await operation('sample-token', site) }),
    fetcher: async (input, init) => {
      expect(String(input)).toBe(site + '/v1/bot-shares/sample')
      expect(init?.redirect).toBe('error')
      calls.push(init?.method ?? '')
      if (init?.method === 'PATCH') {
        expect(JSON.parse(String(init.body))).toEqual({
          expectedVersionId: 'v1',
          pinnedVersionId: 'v2'
        })
        expect(new Headers(init.headers).get('Idempotency-Key')).toBe('change')
        return Response.json({ share })
      }
      if (init?.method === 'DELETE') return new Response(null, { status: 204 })
      return Response.json({ code: 'not_found' }, { status: 404 })
    }
  })
  await expect(
    client.repointShare('sample', { expectedVersionId: 'v1', pinnedVersionId: 'v2' }, 'change')
  ).resolves.toEqual({ status: 'ok', value: share })
  await expect(client.revokeShare('sample')).resolves.toEqual({ status: 'ok', value: true })
  await expect(client.resolveShare('sample')).resolves.toBeNull()
  expect(calls).toEqual(['PATCH', 'DELETE', 'GET'])
})

it('finds member links after reopening, without treating them as a project link', async () => {
  const site = 'https://site.example'
  const own = {
    name: 'bot-demo',
    packageId: 'pk',
    pinnedVersionId: 'version',
    createdAt: '2026-01-01',
    canonical: true,
    project: 'example'
  }
  const member = { ...own, id: 'one', memberId: 'a', url: site + '/v1/bots/share/one' }
  const second = { ...own, id: 'two', memberId: 'b', url: site + '/v1/bots/share/two' }
  const project = { ...own, id: 'all', url: site + '/v1/bots/share/all' }
  const fetcher = vi.fn(async (url: Parameters<typeof fetch>[0]) =>
    String(url) === site + '/v1/bot-shares'
      ? Response.json({ shares: [member, second, project] })
      : Response.json({
          members: [
            { id: 'a', name: 'Alex' },
            { id: 'b', name: 'Sam' }
          ]
        })
  )
  const client = new BotShareClient({
    auth: async (fn) => ({ status: 'ok', value: await fn('test', site) }),
    fetcher
  })
  const result = await client.listShares(true)
  expect(fetcher).toHaveBeenCalledTimes(2)
  if (result.status !== 'ok') throw new Error('Expected links')
  const shares = result.value
  expect(botShareForRecipient([member], 'demo')).toEqual(member)
  expect(botShareForRecipient([member], 'demo', '')).toBeUndefined()
  expect(botShareForRecipient(shares, 'demo', 'b')?.memberName).toBe('Sam')
  expect(botShareStatusOf(shares, 'demo')).toMatchObject({ shared: true, shareId: 'all' })
})
