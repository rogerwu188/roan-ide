import { afterEach, expect, it, vi } from 'vitest'
import { readWholeAgentSessionFailureFact } from '../../../shared/agent-session/failures/agent-session-failure'
import { agentSessionFailureWords } from '../../../shared/agent-session/failures/agent-session-failure-words'
import { agentSessionStartRetry } from '../../native-chat/agent-session-wire/startup/structured-agent-session-start-failure'
import { liveChannel } from './live-channel'
import { parseLiveFrame } from './live-protocol'
import { checkLiveQuota, liveQuotaFailure } from './live-quota'
import { retryLiveStartup, temporarilyUnavailable } from './live-startup-retry'

const errorMsg = '额度已用完。总额度 $50.00（官方计价），请联系管理员增加额度。'
const errorCode = 'MEMBER_QUOTA_EXHAUSTED'
afterEach(() => vi.unstubAllGlobals())

it('keeps a 402 final through provider cleanup and journal serialization', async () => {
  let attempts = 0
  const response = await retryLiveStartup(
    new AbortController().signal,
    async () => {
      attempts++
      return { status: 402, errorCode, errorMsg }
    },
    temporarilyUnavailable
  )
  expect(attempts).toBe(1)
  expect(() => checkLiveQuota({ ...response, status: 503 })).not.toThrow()
  expect(() => checkLiveQuota({ ...response, errorCode: 'OTHER' })).not.toThrow()
  let failure
  try {
    checkLiveQuota(response)
  } catch (cause) {
    const wrapped = new Error('cleanup', { cause })
    expect(agentSessionStartRetry(wrapped)).toBe('never')
    failure = liveQuotaFailure(wrapped)
  }
  expect(readWholeAgentSessionFailureFact(JSON.parse(JSON.stringify(failure)))).toMatchObject({
    memberQuota: true,
    neverReachedAgent: true,
    startFinal: true,
    detail: { text: errorMsg }
  })
  expect(agentSessionFailureWords(failure!, { surface: 'rejection' }).reason).toBe(errorMsg)
})

it.each(['claude', 'codex'])(
  'rejects just one %s HTTP turn, then accepts a manual resend on the same channel',
  async (agent) => {
    vi.stubGlobal(
      'WebSocket',
      class {
        constructor() {
          throw new Error('HTTP only')
        }
      }
    )
    const requests: number[] = []
    let ready = false
    let toppedUp = false
    vi.stubGlobal('fetch', async (_: URL, init: RequestInit) => {
      if (init.method === 'GET') {
        if (!ready) {
          ready = true
          return Response.json({
            ack: 0,
            frames: [{ seq: 1, ack: 0, dir: 'ctl', data: { state: 'ready' } }]
          })
        }
        return new Promise((_, reject) =>
          init.signal?.addEventListener('abort', () => reject(init.signal?.reason))
        )
      }
      const { seq } = JSON.parse(String(init.body))
      if (seq) {
        requests.push(seq)
        if (!toppedUp) {
          const detail = { error_code: errorCode, error_msg: errorMsg }
          return Response.json(agent === 'claude' ? detail : { detail }, { status: 402 })
        }
      }
      return Response.json({ ack: seq })
    })
    const results: unknown[] = []
    const ends: unknown[] = []
    const claude = agent === 'claude'
    const channel = liveChannel(
      {
        id: 'test',
        key: 'fixture-key',
        baseUrl: 'https://mirror.invalid',
        ...(claude
          ? {
              claude: {
                sessionId: 'chat',
                instructions: '',
                catalog: { adapter: 'claude_code', models: [] }
              }
            }
          : { codex: { instructions: '' } })
      },
      {
        output: (line) => results.push(JSON.parse(line)),
        diagnostic: () => {},
        startTurn: () => {},
        state: () => {},
        end: (reason) => ends.push(reason)
      }
    )
    try {
      const input = claude ? { type: 'user', uuid: 'u1' } : { method: 'turn/start', id: 7 }
      channel.enqueue(JSON.stringify(input), true)
      await vi.waitFor(() => expect(results).toHaveLength(1))
      expect(results[0]).toMatchObject(
        claude
          ? {
              type: 'result',
              user_message_uuid: 'u1',
              roan_error_code: errorCode,
              result: errorMsg
            }
          : { id: 7, error: { message: errorMsg, data: errorCode } }
      )
      expect(requests).toEqual([1])
      toppedUp = true
      channel.enqueue(JSON.stringify(input), true)
      await vi.waitFor(() => expect(requests).toEqual([1, 1]))
      expect(ends).toEqual([])
    } finally {
      channel.close()
    }
  }
)

it.each(['claude', 'codex'])(
  'handles the site’s unacknowledged %s quota error without disconnecting or advancing either cursor',
  (agent) => {
    const sent: { seq: number; ack: number; data: string }[] = []
    let receive: (frame: unknown) => void
    let language: string | undefined
    class Socket {
      static OPEN = 1
      readyState = 1
      onmessage?: (event: { data: string }) => void
      constructor(_: URL, init: { headers: Record<string, string> }) {
        language = init.headers['X-AR-Lang']
        receive = (frame) => this.onmessage?.({ data: JSON.stringify(frame) })
      }
      send(line: string) {
        const frame = JSON.parse(line)
        if (frame.seq) {
          sent.push(frame)
        }
      }
      close() {}
    }
    vi.stubGlobal('WebSocket', Socket)
    const results: unknown[] = []
    const end = vi.fn()
    const diagnostic = vi.fn()
    const claude = agent === 'claude'
    const channel = liveChannel(
      {
        id: 'chat',
        key: 'fixture-token',
        baseUrl: 'https://mirror.invalid',
        language: 'zh',
        ...(claude
          ? {
              claude: {
                sessionId: 'session',
                instructions: '',
                catalog: { adapter: 'claude_code', models: [] }
              }
            }
          : { codex: { instructions: '' } })
      },
      {
        startTurn: () => {},
        output: (line) => results.push(JSON.parse(line)),
        diagnostic,
        end,
        state: () => {}
      }
    )
    try {
      expect(language).toBe('zh')
      receive!({ seq: 1, ack: 0, dir: 'ctl', data: { state: 'ready' } })
      channel.enqueue('{"setup":true}', false)
      const line = JSON.stringify(
        claude ? { type: 'user', uuid: 'original' } : { method: 'turn/start', id: 7 }
      )
      channel.enqueue(line, true)
      const refusal = {
        seq: 0,
        ack: 1,
        dir: 'err',
        status: 402,
        error_code: errorCode,
        error_msg: errorMsg,
        data: errorMsg
      }
      expect(() => parseLiveFrame({ ...refusal, status: 403 })).toThrow()
      expect(() => parseLiveFrame({ ...refusal, error_code: 'OTHER' })).toThrow()
      receive!(refusal)
      receive!(refusal)
      expect(results).toEqual([
        expect.objectContaining(
          claude
            ? {
                type: 'result',
                roan_error_code: errorCode,
                result: errorMsg,
                user_message_uuid: 'original'
              }
            : { id: 7, error: { code: -32602, data: errorCode, message: errorMsg } }
        )
      ])
      expect(sent.map((f) => f.seq)).toEqual([1, 2])
      channel.enqueue(line, true)
      expect(sent.map((f) => f.seq)).toEqual([1, 2, 2])
      expect(sent[2]).toMatchObject({ ack: 1, data: line })
      channel.enqueue('{"control":true}', false)
      expect(sent).toHaveLength(3)
      receive!({ seq: 0, ack: 2, dir: 'ctl', data: {} })
      expect(sent[3]).toMatchObject({ seq: 3, data: '{"control":true}' })
      receive!({
        seq: 2,
        ack: 2,
        dir: 'out',
        data: JSON.stringify(claude ? { type: 'assistant' } : { id: 7, result: {} })
      })
      expect(results).toHaveLength(2)
      expect(end).not.toHaveBeenCalled()
      expect(diagnostic).not.toHaveBeenCalled()
    } finally {
      channel.close()
    }
  }
)
