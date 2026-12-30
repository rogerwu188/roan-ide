import { beforeAll, describe, expect, it } from 'vitest'
import { setRendererUiLanguage } from '@/i18n/i18n'
import {
  baseRefRefreshFailureMessage,
  REPO_HAS_NO_COMMITS_TEXT
} from '../../../../../shared/git/refs/base-ref-failure-message'
import { formatWorkspaceCreateError } from './workspace-create-error-format'

describe('formatWorkspaceCreateError', () => {
  beforeAll(() => setRendererUiLanguage('en'))

  it("drops Electron's wrapper from a rejected worktrees:create error", () => {
    const error = new Error(
      `Error invoking remote method 'worktrees:create': Error: Branch "feat" was not found locally. Select its remote branch again, or turn off Reuse branch.`
    )

    expect(formatWorkspaceCreateError(error).message).toBe(
      'Branch "feat" was not found locally. Select its remote branch again, or turn off Reuse branch.'
    )
  })

  const missingBase = 'Could not resolve a default base ref for this repo.'

  it('names the project and its branches when it cannot pick a branch', () => {
    const display = formatWorkspaceCreateError(new Error(missingBase), {
      projectName: 'billing',
      branches: ['develop', 'origin/release']
    })

    expect(display.kind).toBe('missing-base')
    expect(display.message).toContain('"billing"')
    expect(display.message).toContain('develop, origin/release')
    expect(display.help).not.toContain('commit')
  })

  it('asks for an initial commit only when the repo has none', () => {
    const display = formatWorkspaceCreateError(
      new Error(`${missingBase} ${REPO_HAS_NO_COMMITS_TEXT}`),
      { projectName: 'billing' }
    )

    expect(display.kind).toBe('no-commits')
    expect(display.help).toContain('initial commit')
  })

  it('says a refused fetch is about permission and how to sign in', () => {
    const refused = formatWorkspaceCreateError(
      new Error(baseRefRefreshFailureMessage('origin/dev', 'origin', true))
    )
    const offline = formatWorkspaceCreateError(
      new Error(baseRefRefreshFailureMessage('origin/dev', 'origin', false))
    )

    expect(refused.title).toContain('permission')
    expect(refused.help).toContain('gh auth login')
    expect(offline.help).toBeUndefined()
  })
})
