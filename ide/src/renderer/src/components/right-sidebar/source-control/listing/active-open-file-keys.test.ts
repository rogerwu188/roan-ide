import { describe, expect, it } from 'vitest'
import { buildActiveOpenFileSignature, buildActiveOpenRowKeys } from './active-open-file-keys'

describe('active row for a decomposed (NFD) open file', () => {
  it('selects the composed (NFC) Git row on a host that reads both as one file', () => {
    const rowKey = `unstaged::${'café.txt'.normalize('NFC')}`
    const signature = `edit::${'café.txt'.normalize('NFD')}`

    expect([...buildActiveOpenRowKeys(signature, new Set([rowKey]), () => true)]).toEqual([rowKey])
  })
})

it('highlights the same path only for the open revision of a commit', () => {
  const keys = (oid: string) =>
    buildActiveOpenRowKeys(
      buildActiveOpenFileSignature('commit', 'src/main.ts', undefined, null, 'abc', oid),
      new Set(['branch::src/main.ts']),
      () => false
    )
  expect([...keys('abc')]).toEqual(['branch::src/main.ts'])
  expect([...keys('def')]).toEqual([])
  expect(
    buildActiveOpenFileSignature('commit', 'src/main.ts', undefined, null, undefined, 'abc')
  ).toBeNull()
  expect(buildActiveOpenFileSignature('unstaged', 'src/main.ts', undefined, null, 'abc')).toBeNull()
})
