import { randomUUID } from 'node:crypto'
import { record, rpcId, type LiveSetup } from './live-protocol.ts'

// v1 has no rejection id. An err can settle the sole outstanding turn only after
// its input was acknowledged, before evidence of execution, and never for a warning.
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
    reject(ack: number, reason: string) {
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
            errors: [reason],
            result: reason
          }
        : { id, error: { code: -32602, message: reason } }
    }
  }
}
