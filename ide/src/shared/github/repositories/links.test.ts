import { describe, expect, it } from 'vitest'
import { parseGitHubRepoUrl } from './links'

const slug = { owner: 'acme', repo: 'billing.app' }

describe('parseGitHubRepoUrl', () => {
  it.each([
    'https://github.com/acme/billing.app',
    '  https://github.com/acme/billing.app/  ',
    'https://github.com/acme/billing.app.git',
    'https://github.com/acme/billing.app.git/',
    'http://www.github.com/acme/billing.app',
    'https://GitHub.com/acme/billing.app?tab=readme-ov-file#readme'
  ])('reads the web address %s', (input) => {
    expect(parseGitHubRepoUrl(input)).toEqual({
      slug,
      cloneUrl: 'https://github.com/acme/billing.app',
      hadCredentials: false
    })
  })

  it.each([
    'git@github.com:acme/billing.app.git',
    'git@github.com:acme/billing.app',
    'ssh://git@github.com/acme/billing.app.git'
  ])('reads the ssh address %s', (input) => {
    expect(parseGitHubRepoUrl(input)).toEqual({
      slug,
      cloneUrl: 'git@github.com:acme/billing.app.git',
      hadCredentials: false
    })
  })

  it.each([
    'https://someone:not-a-real-token@github.com/acme/billing.app.git',
    'https://not-a-real-token@github.com/acme/billing.app'
  ])('drops the account and token from a pasted address', (input) => {
    expect(parseGitHubRepoUrl(input)).toEqual({
      slug,
      cloneUrl: 'https://github.com/acme/billing.app',
      hadCredentials: true
    })
  })

  it.each([
    '',
    'fix the login page',
    'https://github.com/acme',
    'https://github.com/acme/billing.app/issues/12',
    'https://github.com/acme/billing.app/pull/12',
    'https://github.com/acme/billing.app/blob/main/README.md',
    'https://github.com/acme/billing.app fix the login page',
    'https://github.com/settings/profile',
    'https://github.com/orgs/acme',
    'https://example.com/acme/billing.app',
    'https://github.com.example.com/acme/billing.app',
    'git@example.com:acme/billing.app.git'
  ])('leaves %s as task text', (input) => {
    expect(parseGitHubRepoUrl(input)).toBeNull()
  })
})
