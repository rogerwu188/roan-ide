import { expect, it, vi } from 'vitest'
import { claudeWire } from './claude-wire'
import { liveChannel } from './live-channel'
import { pendingTurn } from './live-turn'

const setup = {
  id: 'sample',
  baseUrl: 'https://fiction.example.invalid',
  key: 'example',
  claude: {
    sessionId: 'session',
    instructions: '',
    catalog: { adapter: 'claude_code' as const, models: [] }
  }
}

it('completes a rejected Claude message once, without waiting for idle or replaying the input', () => {
  const wire = claudeWire(
    setup.claude,
    undefined,
    () => {},
    () => {}
  )
  const sent: { seq: number; data: string }[] = []
  const results: unknown[] = []
  const notices: string[] = []
  let receive: (frame: unknown) => void
  class Socket {
    static OPEN = 1
    readyState = 1
    onmessage?: (event: { data: string }) => void
    constructor() {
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
  const channel = liveChannel(setup, {
    output: (line) => results.push(wire.output(JSON.parse(line))),
    diagnostic: (text) => notices.push(text),
    startTurn: wire.startTurn!,
    state: () => {},
    end: (reason) => {
      throw new Error(reason)
    }
  })
  try {
    receive!({ seq: 1, ack: 0, dir: 'ctl', data: { state: 'ready' } })
    for (const uuid of ['one', 'two']) {
      channel.enqueue(
        JSON.stringify({ type: 'user', uuid, message: { role: 'user', content: uuid } }),
        true
      )
    }
    receive!({ seq: 0, ack: 1, dir: 'ctl', data: {} })
    receive!({ seq: 2, ack: 1, dir: 'err', data: '已忽略以下参数 cwd' })
    expect(notices).toEqual(['已忽略以下参数 cwd'])
    expect(sent).toHaveLength(1)
    const denial = { seq: 3, ack: 1, dir: 'err', data: 'Please correct the message' }
    receive!(denial)
    receive!(denial)
    expect(results).toEqual([
      expect.objectContaining({
        type: 'result',
        is_error: true,
        user_message_uuid: 'one',
        session_id: 'session',
        errors: ['Please correct the message']
      })
    ])
    expect(sent.map((item) => [item.seq, JSON.parse(item.data).uuid])).toEqual([
      [1, 'one'],
      [2, 'two']
    ])
    receive!({ seq: 4, ack: 2, dir: 'out', data: JSON.stringify({ type: 'assistant' }) })
    receive!({ seq: 5, ack: 2, dir: 'err', data: 'worker diagnostic' })
    expect(results).toHaveLength(2)
    expect(notices.at(-1)).toBe('worker diagnostic')
    receive!({ seq: 6, ack: 2, dir: 'out', data: JSON.stringify({ type: 'result', uuid: 'end' }) })
    expect(results.at(-1)).toEqual({ type: 'result', uuid: 'end', user_message_uuid: 'two' })
  } finally {
    channel.close()
    vi.unstubAllGlobals()
  }
})

it('correlates a Codex refusal to the original RPC even after a separate acknowledgement', () => {
  const turn = pendingTurn({ ...setup, claude: undefined }, 5, '{"id":0,"method":"turn/start"}')!
  expect(turn.reject(4, 'earlier diagnostic')).toBeUndefined()
  expect(turn.reject(5, 'These options were ignored · cwd')).toBeUndefined()
  expect(turn.reject(5, 'model unavailable')).toEqual({
    id: 0,
    error: { code: -32602, message: 'model unavailable' }
  })
  expect(turn.accepted('{"id":0,"result":{"turn":{"id":"t"}}}')).toBe(true)
})
