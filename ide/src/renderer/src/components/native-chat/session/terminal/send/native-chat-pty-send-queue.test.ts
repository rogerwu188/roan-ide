import { expect, it, vi } from 'vitest'
import { enqueueNativeChatPtySend } from './native-chat-pty-send-queue'

it('rechecks a queued TUI turn after revocation and refuses an unavailable identity', async () => {
  const released = Promise.withResolvers<void>()
  const started = Promise.withResolvers<void>()
  let role = 'admin'
  const writes: string[] = []
  vi.stubGlobal('window', {
    api: {
      roan: {
        getAuthStatus: async () => {
          if (!role) {
            throw new Error('offline')
          }
          return { configured: true, localExecutionEnabled: true, me: { name: 'Test', role } }
        }
      }
    }
  })
  try {
    const first = enqueueNativeChatPtySend('tui', 1, ({ markSubmitted }) => {
      writes.push('first')
      started.resolve()
      void released.promise.then(() => markSubmitted())
    })
    await started.promise
    const next = () => enqueueNativeChatPtySend('tui', 0, () => writes.push('later'))
    const queued = next()
    role = 'member'
    released.resolve()
    expect(await first.outcome).toBe('submitted')
    expect(await queued.outcome).toBe('not-submitted')
    role = ''
    expect(await next().outcome).toBe('not-submitted')
    expect(writes).toEqual(['first'])
  } finally {
    released.resolve()
    vi.unstubAllGlobals()
  }
})
