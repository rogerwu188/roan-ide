import { expect, it } from 'vitest'
import { PhoneOperations } from './phone-operations'

it('delivers overlapping frames once and acknowledges only accepted operations', async () => {
  const queue = new PhoneOperations('desktop')
  const data = {
    sessionId: 'desktop',
    type: 'remote.message',
    id: 'one',
    text: '/hello',
    expiresAt: new Date(Date.now() + 35000).toISOString()
  }
  const delivered: unknown[] = []
  const receive = (fields: object) =>
    queue.receive({ dir: 'ctl', data: { ...data, ...fields } }, async (op) => {
      delivered.push(op)
      return op.type === 'remote.message'
    })
  await Promise.all([receive({}), receive({})])
  queue.confirmed(['one'])
  await receive({})
  await receive({ id: 'two', type: 'remote.approval', requestId: 'gone', decision: 'deny' })
  await receive({ id: 'three', type: 'remote.approval', requestId: 'a', decision: 'allow_always' })
  await receive({ id: 'four', expiresAt: 'invalid' })
  await receive({ id: 'five', sessionId: 'previous' })
  await receive({ id: 'six', type: 'agentSession.send' })
  await receive({ id: 'seven', expiresAt: '2001-01-01T00:00:00Z' })
  expect(delivered).toEqual([
    { type: 'remote.message', text: '/hello' },
    { type: 'remote.approval', requestId: 'gone', decision: 'deny' }
  ])
  expect(queue.acknowledgements()).toEqual(['one'])
})

it('accepts a one-time decision and retries only a failed handoff', async () => {
  const queue = new PhoneOperations('chat')
  const frame = {
    dir: 'ctl',
    data: {
      type: 'remote.approval',
      id: 'pending',
      sessionId: 'chat',
      requestId: 'approval',
      decision: 'allow',
      expiresAt: new Date(Date.now() + 20000).toISOString()
    }
  }
  let count = 0
  const deliver = async () => ++count > 1
  await queue.receive(frame, deliver)
  expect(queue.acknowledgements()).toEqual([])
  await queue.receive(frame, deliver)
  await queue.receive(frame, deliver)
  expect(queue.acknowledgements()).toEqual(['pending'])
  expect(count).toEqual(2)
})
