import { describe, expect, it } from 'vitest'
import { isRemoteSignInFailure } from './base-ref-failure-message'

describe('isRemoteSignInFailure', () => {
  it.each([
    "fatal: could not read Username for 'https://github.com': terminal prompts disabled",
    'git@github.com: Permission denied (publickey).\nfatal: Could not read from remote repository.',
    'remote: Repository not found.'
  ])('counts a refused remote: %s', (message) => {
    expect(isRemoteSignInFailure(message)).toBe(true)
  })

  it.each([
    'ssh: Could not resolve hostname github.com: Temporary failure in name resolution\nfatal: Could not read from remote repository.',
    'ssh: connect to host github.com port 22: Connection timed out\nfatal: Could not read from remote repository.',
    "fatal: destination path 'app' already exists and is not an empty directory."
  ])('leaves other failures alone: %s', (message) => {
    expect(isRemoteSignInFailure(message)).toBe(false)
  })
})
