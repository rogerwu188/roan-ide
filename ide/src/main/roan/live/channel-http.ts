import { record } from './live-protocol.ts'

// Both long polling and frame delivery must use the channel validated for this login.
export function channelHttp(
  url: URL,
  headers: { Authorization: string },
  signal: AbortSignal,
  acknowledge: (ack: unknown) => void,
  end: (reason: string) => void
) {
  function delay(attempt: number) {
    return new Promise<void>((resolve) => {
      const timer = setTimeout(done, Math.min(5000, 150 * 2 ** attempt))
      function done() {
        clearTimeout(timer)
        signal.removeEventListener('abort', done)
        resolve()
      }
      signal.addEventListener('abort', done, { once: true })
    })
  }

  async function http(input: { body: string } | { lastSeq: number }) {
    const target = new URL(url)
    const body = 'body' in input ? input.body : undefined
    if ('lastSeq' in input) {
      target.searchParams.set('last_seq', String(input.lastSeq))
      target.searchParams.set('wait', '20')
    }
    const response = await fetch(target, {
      method: body ? 'POST' : 'GET',
      headers: body ? { ...headers, 'Content-Type': 'application/json' } : headers,
      redirect: 'error',
      signal: AbortSignal.any([signal, AbortSignal.timeout(body ? 15000 : 25000)]),
      body
    })
    if (!response.ok && response.status !== 409) {
      if ([400, 401, 403, 404, 410, 422].includes(response.status)) {
        end(`Live request rejected (${response.status})`)
      }
      throw new Error('Live request failed')
    }
    const result: unknown = await response.json()
    if (!record(result)) {
      throw new Error('Invalid live response')
    }
    const value = response.status === 409 && record(result.detail) ? result.detail : result
    acknowledge(value.ack)
    return value
  }

  return { http, delay }
}
