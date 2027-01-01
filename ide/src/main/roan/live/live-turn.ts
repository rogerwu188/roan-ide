import { MEMBER_QUOTA_EXHAUSTED } from '../../../shared/roan/member-quota.ts'
import { randomUUID } from 'node:crypto'
import { record, rpcId, type LiveSetup } from './live-protocol.ts'

// Regular errors refer to an acknowledged input. A quota refusal identifies the
// next unacknowledged input instead. Both must match the outstanding turn.
const compatibilityNotice =
  /^(?:已忽略以下参数|These options were ignored|다음 설정을 무시했습니다|Se omitieron estas opciones)/i

export function pendingTurn(setup: LiveSetup, seq: number, line: string) {
  const input: unknown = JSON.parse(line)
  if (!record(input)) {
    return
  }
  const session = setup.claude?.sessionId
  const uuid = typeof input.uuid === 'string' ? input.uuid : undefined
  const id = input.id
  if (!session && !rpcId(id)) {
    return
  }
  return {
    seq,
    userMessageUuid: session ? uuid : undefined,
    accepted(data: string) {
      const message: unknown = JSON.parse(data)
      if (!record(message)) {
        return false
      }
      return session
        ? ['assistant', 'stream_event', 'result', 'user'].includes(String(message.type))
        : message.id === id || message.method === 'turn/started'
    },
    reject(ack: number, reason: string, quota = false) {
      if (ack !== seq || !reason.trim() || compatibilityNotice.test(reason)) {
        return
      }
      return session
        ? {
            type: 'result',
            subtype: 'error_during_execution',
            session_id: session,
            uuid: randomUUID(),
            ...(uuid ? { user_message_uuid: uuid } : {}),
            is_error: true,
            ...(quota ? { roan_error_code: MEMBER_QUOTA_EXHAUSTED } : {}),
            errors: [reason],
            result: reason
          }
        : {
            id,
            error: {
              code: -32602,
              message: reason,
              ...(quota ? { data: MEMBER_QUOTA_EXHAUSTED } : {})
            }
          }
    }
  }
}

// Both transports share these input numbers across reconnects. A quota refusal
// consumes no number, so only unsubmitted frames behind it may be renumbered.
export class LiveInputs {
  readonly pending = new Map<number, string>()
  sent = 0
  buffered = 0
  socketThrough = 0

  acknowledge = (ack: unknown) => {
    if (typeof ack !== 'number' || !Number.isSafeInteger(ack) || ack < 0 || ack > this.sent) {
      throw new Error('Invalid live acknowledgement')
    }
    for (const [seq, line] of this.pending) {
      if (seq > ack) {
        break
      }
      this.buffered -= Buffer.byteLength(line)
      this.pending.delete(seq)
    }
  }

  refuse(seq: number) {
    const line = this.pending.get(seq)
    if (line === undefined) {
      return false
    }
    this.buffered -= Buffer.byteLength(line)
    for (let i = seq; i < this.sent; i++) {
      this.pending.set(i, this.pending.get(i + 1)!)
    }
    this.pending.delete(this.sent)
    this.sent--
    this.socketThrough = Math.min(this.socketThrough, seq - 1)
    return true
  }

  send(ws: WebSocket, frame: (seq: number, line: string) => string, awaiting?: number) {
    if (this.socketThrough >= this.sent) {
      return
    }
    for (const [seq, line] of this.pending) {
      if (seq > this.socketThrough) {
        ws.send(frame(seq, line))
        this.socketThrough = seq
      }
      // Keep later controls off the socket until admission settles the turn's number.
      if (seq === awaiting) {
        break
      }
    }
  }
}
