import { record } from './live-protocol.ts'

type Message = Record<string, unknown>
type Pending = { line: string; retryable: boolean }

// Retain the exact wire input, including resolved attachments. A new lease owns new sequence numbers.
export class ClaudeLiveReplay {
  private init?: string
  private pending: Pending[] = []
  model?: string
  answered = false
  private reopening = false

  input(data: Message, line: string) {
    if (data.type === 'user') {
      this.pending.push({ line, retryable: true })
    } else if (data.type === 'control_request' && record(data.request)) {
      if (data.request.subtype === 'initialize') {
        this.init = line
      } else if (data.request.subtype === 'set_model') {
        this.model = typeof data.request.model === 'string' ? data.request.model : 'default'
      } else if (data.request.subtype === 'interrupt') {
        this.cancel()
      }
    }
  }

  cancel() {
    this.reopening = false
    for (const turn of this.pending) {
      turn.retryable = false
    }
  }

  output(message: Message) {
    const turn = this.pending[0]
    if (!turn) {
      return
    }
    if (message.type === 'result' && message.parent_tool_use_id == null) {
      this.pending.shift()
      if (!message.is_error) {
        this.answered = true
      }
      return
    }
    const event = record(message.event) ? message.event : undefined
    const block =
      event?.type === 'content_block_start' && record(event.content_block)
        ? event.content_block
        : undefined
    const call =
      record(message.request) &&
      record(message.request.message) &&
      message.request.message.method === 'tools/call'
    if (
      message.type === 'assistant' ||
      call ||
      (message.type === 'stream_event' &&
        event &&
        (event.type === 'content_block_delta' || (block && (block.type !== 'text' || block.text))))
    ) {
      turn.retryable = false
      this.answered = true
    }
  }

  retry() {
    const turn = this.pending[0]
    if (this.reopening || !turn?.retryable || !this.init) {
      return
    }
    turn.retryable = false
    this.reopening = true
    return { model: this.model }
  }

  resume() {
    if (!this.init || !this.reopening) {
      return
    }
    this.reopening = false
    this.answered = false
    return { initialize: this.init, turns: this.pending.map(({ line }) => line) }
  }
}
