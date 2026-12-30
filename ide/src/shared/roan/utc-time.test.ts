import { expect, it } from 'vitest'
import { formatRoanTime, parseRoanTimestamp, utcDay } from './utc-time'

it('changes the task day at UTC midnight, even across a year boundary', () => {
  const midnight = Date.UTC(2027, 0, 1)
  const today = utcDay(midnight)
  const yesterday = utcDay(midnight - 1)
  expect(yesterday).toBe(today - 1)
  expect(formatRoanTime(midnight - 1, yesterday, 'list')).toBe('23:59')
  expect(formatRoanTime(midnight - 1, today, 'list')).toBe('12-31 23:59')
  expect(formatRoanTime(midnight, today, 'list')).toBe('00:00')
  expect(formatRoanTime('2026-01-01T00:00:00Z', today)).toBe('01-01 00:00 UTC')
})

it('shows the same scheduler instant for UTC, offset and unzoned timestamps', () => {
  const today = utcDay(Date.UTC(2026, 11, 25, 23))
  for (const value of [
    '2026-12-25T01:09:42.123456Z',
    '2026-12-25T09:09:42.123+08:00',
    '2026-12-24T17:09:42.123-0800',
    '2026-12-25T01:09:42.123',
    '2026-12-25 01:09:42.123'
  ]) {
    expect(parseRoanTimestamp(value)).toBe(Date.UTC(2026, 11, 25, 1, 9, 42, 123))
    expect(formatRoanTime(value, today, 'list')).toBe('01:09')
    expect(formatRoanTime(value, today)).toBe('01:09 UTC')
    expect(formatRoanTime(value, today + 1)).toBe('12-25 01:09 UTC')
  }
})

it('keeps missing and malformed server values free of invented times or zone suffixes', () => {
  const today = utcDay(Date.UTC(2026, 11, 25))
  expect(formatRoanTime(null, today)).toBe('')
  expect(formatRoanTime('unknown', today)).toBe('unknown')
  expect(formatRoanTime(Number.NaN, today)).toBe('')
})
