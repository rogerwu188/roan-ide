// This private pipe is the only process boundary that receives the desktop credential.
import { createInterface } from 'node:readline'
import { randomUUID } from 'node:crypto'
import { liveChannel } from './live-channel.ts'
import { applyLiveCatalog, record, type LiveSetup, type Wire } from './live-protocol.ts'
import { codexWire } from './codex-wire.ts'
import { ClaudeLiveReplay } from './claude-live-replay.ts'
import { claudeWire } from './claude-wire.ts'
import { installFetchDispatcher } from '../../network/fetch-dispatcher.ts'

installFetchDispatcher()

const input = createInterface({ input: process.stdin, crlfDelay: Infinity })
let channel: ReturnType<typeof liveChannel> | undefined
let setup: LiveSetup | undefined
let closed = false
let replay: ClaudeLiveReplay | undefined
let reopening: NodeJS.Timeout | undefined
let wire: Wire | undefined
let waiting: string | undefined
let queued = false
let cancellation: Promise<boolean> | undefined

function progress(state: string, reason?: string) {
  queued = state === 'queued'
  const prefix = setup?.progressToken
  if (!prefix) {
    return
  }
  if (state === 'queued' || state === 'starting' || state === 'moved') {
    waiting ??= randomUUID()
    const line = reason?.slice(0, 512).replace(/[\r\n]+/g, ' ') ?? ''
    process.stderr.write(`${prefix}${waiting}:${line}\n`)
  } else if (waiting && (state === 'ready' || state === 'idle' || state === 'ended')) {
    waiting = undefined
    process.stderr.write(`${prefix}:\n`)
  }
}

function output(value: Record<string, unknown>) {
  process.stdout.write(`${JSON.stringify(value)}\n`)
}

function respond(message: Record<string, unknown>) {
  channel?.enqueue(JSON.stringify(message), false)
}

async function release(setup: LiveSetup) {
  const response = await fetch(new URL(`/v1/live/${encodeURIComponent(setup.id)}`, setup.baseUrl), {
    method: 'DELETE',
    redirect: 'error',
    headers: { Authorization: `Bearer ${setup.key}` },
    signal: AbortSignal.timeout(2500)
  })
  if (!response.ok) {
    return false
  }
  const body: unknown = await response.json()
  return record(body) && body.id === setup.id && body.state === 'ended'
}

function stop(reason?: string, ended = false): void {
  if (closed) {
    return
  }
  closed = true
  clearTimeout(reopening)
  channel?.close()
  input.close()
  process.stdin.pause()
  if (reason) {
    process.stderr.write(`${reason}\n`)
    if (!ended) {
      process.exitCode = 1
    }
  }
  if (setup && !ended && !cancellation) {
    void release(setup).catch(() => {})
  }
}

function connect(config: LiveSetup) {
  channel = liveChannel(config, {
    output(data) {
      const message: unknown = JSON.parse(data)
      if (!record(message)) {
        throw new Error('Invalid worker output')
      }
      if (replay) {
        const confirmed = replay.answered
        replay.output(message)
        if (!confirmed && replay.answered) {
          process.stderr.write(`${config.progressToken}confirmed\n`)
        }
      }
      const value = wire?.output(message)
      if (value) {
        output(value)
      }
    },
    startTurn: (uuid) => wire?.startTurn?.(uuid),
    diagnostic: (data) => process.stderr.write(`${data}\n`),
    state(state, reason, caughtUp) {
      progress(state, reason)
      if (state === 'idle' || state === 'moved') {
        wire?.reset(state, caughtUp)
      }
    },
    end(reason, ended) {
      // Only the site's explicit ended frame maps to an unexpected clean exit.
      const retry = !closed && ended && replay?.retry()
      if (!retry) {
        stop(reason, ended)
        return
      }
      channel?.close()
      channel = undefined
      wire?.reset('moved')
      progress('starting')
      reopening = setTimeout(() => stop(reason, true), 75_000)
      process.stderr.write(
        `${config.progressToken}reopen:${encodeURIComponent(retry.model ?? '')}\n`
      )
    }
  })
}

async function accept(line: string) {
  if (!line.trim() || closed) {
    return
  }
  if (!setup) {
    const config: LiveSetup = JSON.parse(line)
    if (!config.key || !/^[\w-]+$/.test(config.id)) {
      throw new Error('Invalid live session')
    }
    setup = config
    wire = config.claude
      ? claudeWire(config.claude, config.worktree, output, respond, config.prompts)
      : codexWire(
          config.codex?.instructions ?? '',
          config.worktree,
          output,
          respond,
          config.prompts,
          config.attachmentRoot,
          config.codex?.catalog
        )
    replay = config.claude && config.progressToken ? new ClaudeLiveReplay() : undefined
    connect(config)
    return
  }
  // The provider cannot handle an interrupt before ready. Never cancel a later turn
  // if a click crossed ready or another worker move on the way to this pipe.
  if (setup.progressToken && line.startsWith(setup.progressToken)) {
    const prefix = `${setup.progressToken}reopen:`
    if (reopening && line.startsWith(prefix)) {
      clearTimeout(reopening)
      reopening = undefined
      const next: Pick<LiveSetup, 'id' | 'channel'> | null = JSON.parse(line.slice(prefix.length))
      const resend = replay?.resume()
      if (!next || !resend) {
        if (next) {
          void release({ ...setup, ...next }).catch(() => {})
        }
        stop(undefined, true)
        return
      }
      setup = { ...setup, ...next }
      connect(setup)
      channel?.enqueue(resend.initialize, false)
      for (const turn of resend.turns) {
        channel?.enqueue(turn, true)
      }
      return
    }
    if (applyLiveCatalog(setup, line)) {
      return
    }
    if (waiting && line === setup.progressToken + waiting) {
      if (queued && setup.codex) {
        // End the lease immediately. Keep the local pipe open for Codex Stop's
        // reconciliation only after this site's acknowledgement of this session.
        channel?.close()
        cancellation ??= release(setup).catch(() => false)
        if (await cancellation) {
          // Bound the wait by the same grace period as the desktop Stop.
          setTimeout(() => stop(), 5000).unref()
          return
        }
        cancellation = undefined // Retry the release during normal shutdown.
      }
      stop()
    }
    return
  }
  const message: unknown = JSON.parse(line)
  if (!record(message)) {
    throw new Error('Invalid live message')
  }
  if (
    message.type === 'control_request' &&
    record(message.request) &&
    message.request.subtype === 'interrupt'
  ) {
    replay?.cancel()
  }
  const data = await wire?.input(message)
  if (data && !closed) {
    const encoded = JSON.stringify(data)
    replay?.input(data, encoded)
    channel?.enqueue(encoded, data.type === 'user' || data.method === 'turn/start')
  }
}

// Resolve desktop attachments serially so a later control cannot jump ahead of its turn.
let reading = Promise.resolve()
input.on('line', (line) => {
  reading = reading.then(() => accept(line)).catch(() => stop('Invalid live channel input'))
})
input.once('close', () => stop())
process.once('SIGTERM', () => stop())
process.once('SIGINT', () => stop())
