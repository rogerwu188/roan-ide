// @vitest-environment happy-dom

import { act, cleanup, render } from '@testing-library/react'
import type { ReactNode } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import type { RoanTransferProgress } from '../../../../shared/roan/types'
import { RoanTransferStatus } from './RoanTransferStatus'

const shown = vi.hoisted(() => ({ node: undefined as unknown }))
vi.mock('sonner', () => ({
  toast: {
    loading: (node: unknown) => (shown.node = node),
    dismiss: () => (shown.node = undefined)
  }
}))

let send: (event: RoanTransferProgress) => void
const MiB = 1024 * 1024

beforeEach(() => {
  vi.useFakeTimers()
  vi.stubGlobal('api', {
    roan: {
      onTransferProgress: (listener: typeof send) => {
        send = listener
        return () => undefined
      }
    }
  })
  render(<RoanTransferStatus owner="alice" />)
})
afterEach(() => {
  cleanup()
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

function report(event: Partial<RoanTransferProgress>) {
  act(() => {
    send({
      id: 'a',
      owner: 'alice',
      upload: true,
      bytes: 0,
      total: 50 * MiB,
      speed: 0,
      offline: false,
      finished: false,
      ...event
    })
    vi.advanceTimersByTime(150)
  })
  return percent()
}

function percent() {
  const html = shown.node ? renderToStaticMarkup(<>{shown.node as ReactNode}</>) : ''
  return /(\d+)%</.exec(html)?.[1]
}

it('holds an upload at 99% until it is confirmed, then shows 100% briefly', () => {
  expect(report({ bytes: 40 * MiB })).toBe('80')
  expect(report({ bytes: 40 * MiB, offline: true })).toBe('80')
  expect(report({ bytes: 49.9 * MiB })).toBe('99')
  expect(report({ bytes: 50 * MiB })).toBe('99')
  expect(report({ bytes: 50 * MiB, confirmed: true, finished: true })).toBe('100')
  act(() => vi.advanceTimersByTime(1000))
  expect(percent()).toBeUndefined()
})

it('does not show 100% for a failed upload or while another file is uploading', () => {
  report({ bytes: 50 * MiB })
  expect(report({ bytes: 50 * MiB, finished: true })).toBeUndefined()
  report({ bytes: 50 * MiB })
  report({ id: 'b', bytes: 5 * MiB })
  expect(report({ bytes: 50 * MiB, confirmed: true, finished: true })).toBe('10')
})

it('still completes a download once every byte has arrived', () => {
  expect(report({ upload: false, bytes: 50 * MiB })).toBe('100')
})
