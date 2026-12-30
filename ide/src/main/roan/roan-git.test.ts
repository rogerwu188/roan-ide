import { describe, expect, it } from 'vitest'
import { parseRepoFromRemote, parseUnifiedDiff } from './roan-git'

describe('parseUnifiedDiff', () => {
  it('splits a unified diff into files, hunks and numbered lines', () => {
    const diff = [
      'diff --git a/src/login/layout.ts b/src/login/layout.ts',
      'index 1111111..2222222 100644',
      '--- a/src/login/layout.ts',
      '+++ b/src/login/layout.ts',
      '@@ -1,4 +1,5 @@',
      ' export interface LoginLayout {',
      '-  gap: number',
      '+  gap: number',
      '+  columns: 1 | 2',
      ' }',
      'diff --git a/src/login/layout.test.ts b/src/login/layout.test.ts',
      'new file mode 100644',
      '--- /dev/null',
      '+++ b/src/login/layout.test.ts',
      '@@ -0,0 +1,2 @@',
      "+import { describe } from 'vitest'",
      '+describe(\'x\', () => {})',
      'diff --git a/logo.png b/logo.png',
      'Binary files a/logo.png and b/logo.png differ'
    ].join('\n')

    const files = parseUnifiedDiff(diff)

    expect(files.map((f) => [f.path, f.status, f.additions, f.deletions])).toEqual([
      ['src/login/layout.ts', 'modified', 2, 1],
      ['src/login/layout.test.ts', 'added', 2, 0],
      ['logo.png', 'modified', 0, 0]
    ])
    expect(files[0]!.hunks[0]!.lines).toEqual([
      { type: 'context', oldLine: 1, newLine: 1, text: 'export interface LoginLayout {' },
      { type: 'del', oldLine: 2, newLine: null, text: '  gap: number' },
      { type: 'add', oldLine: null, newLine: 2, text: '  gap: number' },
      { type: 'add', oldLine: null, newLine: 3, text: '  columns: 1 | 2' },
      { type: 'context', oldLine: 3, newLine: 4, text: '}' }
    ])
    expect(files[1]!.hunks[0]!.lines[1]).toEqual({
      type: 'add',
      oldLine: null,
      newLine: 2,
      text: "describe('x', () => {})"
    })
    expect(files[2]!.binary).toBe(true)
  })

  it('returns no files for empty input', () => {
    expect(parseUnifiedDiff('')).toEqual([])
  })
})

describe('parseRepoFromRemote', () => {
  it.each([
    ['https://github.com/example/roan-ide-demo.git', 'example/roan-ide-demo'],
    ['git@github.com:example/roan-ide-demo.git', 'example/roan-ide-demo'],
    ['ssh://git@github.com/example/roan-ide-demo.git', 'example/roan-ide-demo'],
    ['https://github.com/example/roan-ide-demo/', 'example/roan-ide-demo']
  ])('parses %s to owner/name', (url, expected) => {
    expect(parseRepoFromRemote(url)).toBe(expected)
  })

  it('returns the raw url when it is not a standard remote', () => {
    expect(parseRepoFromRemote('/tmp/roan-demo/origin.git')).toBe('/tmp/roan-demo/origin.git')
    expect(parseRepoFromRemote('')).toBeUndefined()
    expect(parseRepoFromRemote(undefined)).toBeUndefined()
  })
})
