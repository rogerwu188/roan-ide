// @vitest-environment happy-dom
import { expect, it } from 'vitest'
import { markKey, readMarks, groupOf, changeMark } from './dispositions'
it('restores per-owner completion until another turn and wakes expired reminders', () => {
  const key = markKey('test-a')
  changeMark(key, 'chat', { updated: 100, wake: null })
  changeMark(key, 'later', { updated: 100, wake: 200 })
  const saved = readMarks(key)
  expect(readMarks(markKey('test-b'))).toEqual({})
  expect(groupOf(saved.chat, 100, 200)).toBe('done')
  expect(groupOf(saved.chat, 101, 200)).toBe('chats')
  expect(groupOf(saved.later, 100, 199)).toBe('later')
  expect(groupOf(saved.later, 100, 200)).toBe('chats')
  localStorage.removeItem(key)
})
