import { describe, expect, it } from 'vitest'
import type { RoanTaskDetail } from './types'
import { readWorkspaceResult } from './workspace-result'

const delivered = {
  state: 'delivered',
  attachment_id: 'a_1',
  base: 'b',
  head: 'h',
  size: 3,
  sha256: 'AB',
  download_path: '/v1/tasks/t_1/outputs/a_1/download'
}
const read = (status: string, workspace?: unknown) =>
  readWorkspaceResult({ id: 't_1', status, workspace } as RoanTaskDetail)

describe('readWorkspaceResult', () => {
  it('reads the code of a task that ended in any way, but not of a running one', () => {
    for (const status of ['succeeded', 'failed', 'cancelled']) {
      expect(read(status, delivered)?.state).toBe('delivered')
    }
    expect(read('running', delivered)).toBe(undefined)
    expect(read('succeeded')).toBe(undefined)
  })

  it('keeps waiting while an ended task has no state', () => {
    expect(read('cancelled', { state: null })).toEqual({ state: 'pending' })
    expect(read('failed', { state: 'failed', error: '断电' })).toEqual({
      state: 'failed',
      error: '断电'
    })
  })
})
