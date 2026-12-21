import { randomUUID } from 'node:crypto'
import { parse as parseToml } from 'smol-toml'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { claudePoolEnv, codexPoolLaunch } from './roan-pool-launch'
import { measurePoolLatency, waitForPoolText } from './roan-pool'
import { loadRoanKey } from './roan-keychain'
import { readRoanSettings } from './roan-settings'

vi.mock('electron', () => ({}))
vi.mock('./roan-keychain', () => ({ loadRoanKey: vi.fn() }))
vi.mock(import('./roan-settings'), async (importOriginal) => ({
  ...(await importOriginal()),
  readRoanSettings: vi.fn()
}))

describe('pool credential boundary', () => {
  afterEach(() => {
    vi.unstubAllGlobals()
    vi.resetAllMocks()
  })

  it('requires an explicit pool choice before latency testing can read credentials', async () => {
    vi.mocked(readRoanSettings).mockReturnValue({
      baseUrl: 'https://pool.example.invalid',
      localExecutionEnabled: false,
      autoUpdateEnabled: false,
      pluginMarketplaceEnabled: false,
      roanPoolCodexEnabled: false
    })
    expect((await measurePoolLatency('claude')).ok).toBe(false)
    expect((await measurePoolLatency('codex')).ok).toBe(false)
    expect(loadRoanKey).not.toHaveBeenCalled()
  })

  it('distinguishes rejected credentials from denied access without echoing sensitive errors', async () => {
    const key = randomUUID()
    vi.mocked(readRoanSettings).mockReturnValue({
      baseUrl: 'https://pool.example.invalid',
      roanPoolClaudeEnabled: true,
      roanPoolCodexEnabled: true,
      localExecutionEnabled: false,
      autoUpdateEnabled: false,
      pluginMarketplaceEnabled: false
    })
    vi.mocked(loadRoanKey).mockResolvedValue({ key, source: 'keychain' })
    const request = vi
      .fn()
      .mockResolvedValueOnce(new Response(key, { status: 401 }))
      .mockResolvedValueOnce(new Response(key, { status: 403 }))
      .mockRejectedValueOnce(new Error(key))
    vi.stubGlobal('fetch', request)
    const unauthorized = await measurePoolLatency('claude')
    const denied = await measurePoolLatency('codex')
    const networkFailure = await measurePoolLatency('codex')
    vi.mocked(loadRoanKey).mockRejectedValueOnce(new Error(key))
    const storageFailure = await measurePoolLatency('claude')
    for (const failure of [unauthorized, denied, networkFailure, storageFailure]) {
      expect(failure.ok).toBe(false)
      expect(JSON.stringify(failure).includes(key)).toBe(false)
    }
    expect(unauthorized).not.toEqual(denied)
    expect(request.mock.calls.length).toBe(3)
  })

  it('keeps the credential out of Codex arguments and overrides conflicting Claude credentials', () => {
    const account = { key: randomUUID(), baseUrl: 'https://pool.example.invalid', project: 'alpha' }
    const launch = {
      args: ['app-server'],
      env: { anthropic_api_key: randomUUID(), ANTHROPIC_CUSTOM_HEADERS: randomUUID() },
      envToDelete: ['ANTHROPIC_AUTH_TOKEN']
    }
    const codex = codexPoolLaunch(launch, account)
    expect(codex.args.join(' ').includes(account.key)).toBe(false)
    const config = parseToml(codex.args.filter((arg) => arg.includes('=')).join('\n'))
    expect(config).toMatchObject({
      model_provider: 'roan',
      model: 'auto',
      model_providers: {
        roan: {
          base_url: 'https://pool.example.invalid/v1/openai',
          env_key: 'ROAN_POOL_API_KEY',
          wire_api: 'responses',
          http_headers: { 'X-Roan-Project': 'alpha' }
        }
      }
    })
    expect(codex.env.ROAN_POOL_API_KEY === account.key).toBe(true)
    const claude = claudePoolEnv(launch, account)
    expect(claude.env.ANTHROPIC_AUTH_TOKEN === account.key).toBe(true)
    expect(claude.envToDelete).not.toContain('ANTHROPIC_AUTH_TOKEN')
    expect(claude.env.ANTHROPIC_BASE_URL).toBe('https://pool.example.invalid/v1/anthropic')
    expect(claude.env.ANTHROPIC_CUSTOM_HEADERS).toBe('X-Roan-Project: alpha')
    expect(claude.env.anthropic_api_key).toBeUndefined()
    expect(JSON.stringify(launch).includes(account.key)).toBe(false)
  })
})

function frames(...events: unknown[]) {
  const bytes = new TextEncoder().encode(
    `: keep-alive\n\n${events.map((event) => `data: ${JSON.stringify(event)}\r\n\r\n`).join('')}`
  )
  return new ReadableStream<Uint8Array>({
    start(controller) {
      for (const byte of bytes) {
        controller.enqueue(Uint8Array.of(byte))
      }
      controller.close()
    }
  })
}

describe('scheduler streaming responses', () => {
  it('skips non-text Claude frames and reads a split UTF-8 delta', async () => {
    const start = { type: 'message_start' }
    const tool = {
      type: 'content_block_delta',
      delta: { type: 'input_json_delta', text: 'ignore' }
    }
    const delta = { type: 'content_block_delta', delta: { type: 'text_delta', text: '好' } }
    expect(await waitForPoolText(frames(start, tool), 'claude')).toBe(false)
    expect(await waitForPoolText(frames(start, tool, delta), 'claude')).toBe(true)
  })

  it('ignores empty or failed responses before a Codex output text delta', async () => {
    const empty = { type: 'response.output_text.delta', delta: ' ' }
    const delta = { ...empty, delta: '好' }
    expect(await waitForPoolText(frames(empty, { type: 'response.failed' }), 'codex')).toBe(false)
    expect(await waitForPoolText(frames(empty, delta), 'codex')).toBe(true)
  })
})
