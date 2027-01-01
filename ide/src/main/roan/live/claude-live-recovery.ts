import type { LiveAccess, LiveStart, StartedLive } from './live-source'
import type { LiveSetup } from './live-protocol'

// The desktop owns the credential, account checks and durable mapping, including on retry.
export function claudeLiveRecovery(
  access: LiveAccess,
  launch: LiveStart,
  initial: StartedLive,
  signal: AbortSignal
) {
  let current = initial
  let resume = launch.resume
  let confirmed: Promise<boolean> | undefined
  return {
    capture(line: string, prefix: string, write: (line: string) => void) {
      if (line === `${prefix}confirmed`) {
        this.confirm()
        return true
      }
      const request = `${prefix}reopen:`
      if (!line.startsWith(request)) {
        return false
      }
      const model = decodeURIComponent(line.slice(request.length))
      void this.reopen(model || undefined).then(
        (next) => write(`${request}${JSON.stringify(next)}\n`),
        () => write(`${request}null\n`)
      )
      return true
    },
    confirm() {
      resume = launch.sessionId
      confirmed ??= (current.confirmClaude?.() ?? Promise.resolve()).then(
        () => true,
        () => false
      )
    },
    async reopen(model?: string): Promise<Pick<LiveSetup, 'id' | 'channel'>> {
      if (confirmed && !(await confirmed)) {
        throw new Error('Claude history unavailable')
      }
      signal.throwIfAborted()
      await access.check()
      signal.throwIfAborted()
      const next = await access.start({ ...launch, resume, model: model ?? launch.model })
      if (signal.aborted || next.id === current.id) {
        await access.release(next.id)
        throw new Error('Claude session unavailable')
      }
      current = next
      confirmed = undefined
      return { id: next.id, channel: next.channel }
    }
  }
}
