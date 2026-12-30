import { spawnSync } from 'node:child_process'
import { expect, it } from 'vitest'

it('keeps the unowned domain out of IDE sources, including locales and fixtures', () => {
  const domain = ['roan', 'ai'].join('.')
  const result = spawnSync(
    'git',
    ['grep', '--untracked', '--threads=2', '-IilwF', domain, '--', '.'],
    {
      cwd: new URL('../../../../', import.meta.url),
      encoding: 'utf8',
      // Keep ASCII word boundaries even when a translation appends a Korean particle.
      env: { ...process.env, LC_ALL: 'C' }
    }
  )
  if (result.error) throw result.error
  // git grep exits with 1 only when there are no matches.
  expect(result.status, result.stderr || result.stdout).toBe(1)
})
