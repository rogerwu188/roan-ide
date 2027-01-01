import { execFileSync } from 'node:child_process'

// Public skills use the default branch. A source ZIP has a version but no Git metadata.
export function resolveBuildSourceCommit() {
  const options = { encoding: 'utf8', stdio: 'pipe' }
  try {
    // An archive unpacked inside another checkout must not inherit that project's HEAD.
    execFileSync('git', ['ls-files', '--error-unmatch', 'ROAN_VERSION'], options)
    const commit = execFileSync('git', ['rev-parse', 'HEAD'], options).trim()
    if (/^[0-9a-f]{40}$/.test(commit)) return commit
  } catch {
    // Git is optional for archive builds.
  }
  return 'source-0.1.39'
}
