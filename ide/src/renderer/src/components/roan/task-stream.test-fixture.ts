import type { RoanApi, RoanTaskEvent, RoanTaskStreamUpdate } from '../../../../shared/roan/types'

export const stdout = (id: number, item: object, type = 'item.completed') => ({
  id,
  kind: 'stdout',
  ts: new Date(Date.now() - (20 - id) * 1000).toISOString(),
  payload: { type, item }
})
export const live = (text: string, message_id = 'm2') => ({
  kind: 'live',
  payload: { message_id, text }
})

export function taskStream(
  api: Partial<RoanApi>,
  events: RoanTaskEvent[],
  recent: RoanTaskEvent[] = []
) {
  const stream: { send: (update: RoanTaskStreamUpdate) => void } = {
    send() {
      throw new Error('No task subscribed')
    }
  }
  api.watchTaskEvents = (_, receive) => {
    stream.send = receive
    receive({ type: 'snapshot', events })
    return () => {}
  }
  api.getTaskEvents = async () => ({ ok: true, events: recent })
  return stream
}
