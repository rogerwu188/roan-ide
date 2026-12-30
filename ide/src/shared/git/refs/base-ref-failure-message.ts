import { isGitAccessFailure } from '../remotes/git-access-failure'

// The renderer finds these phrases in the IPC error text, which is all it receives.
export const REPO_HAS_NO_COMMITS_TEXT = 'This repo has no commits yet.'
export const REMOTE_SIGN_IN_FAILED_TEXT = 'Git could not sign in to the remote.'

// ssh ends network failures with "Could not read from remote repository" too.
const NETWORK_FAILURE_PATTERN =
  /Could not resolve host|Temporary failure in name resolution|Network is unreachable|No route to host|Connection (?:timed out|refused|reset|closed)|Operation timed out/i

/** True when a fetch or clone failed because Git was refused, not because the network was down. */
export function isRemoteSignInFailure(message: string): boolean {
  return !NETWORK_FAILURE_PATTERN.test(message) && isGitAccessFailure(message)
}

export function baseRefRefreshFailureMessage(
  baseBranch: string,
  remote: string,
  accessDenied: boolean | undefined
): string {
  const advice = accessDenied ? REMOTE_SIGN_IN_FAILED_TEXT : 'Check your network and try again.'
  return `Could not refresh base ref "${baseBranch}" from "${remote}". ${advice}`
}
