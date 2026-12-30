// Share URL parsing between main terminal side-effect PR facts and renderer link pickers (terminal-side-effect-authority.md, slice 3).
const GH_ITEM_PATH_RE = /^\/([^/]+)\/([^/]+)\/(issues|pull)\/(\d+)(?:\/.*)?$/i

export type RepoSlug = {
  owner: string
  repo: string
  host?: string
}

export type GitHubIssueOrPRLink = {
  slug: RepoSlug
  number: number
  type: 'issue' | 'pr'
}

export function buildGitHubRepoUrl(slug: RepoSlug | null | undefined): string | null {
  if (!slug?.owner || !slug.repo) {
    return null
  }
  // Preserve GHES identity instead of defaulting Enterprise links to github.com.
  const host = slug.host ?? 'github.com'
  return `https://${host}/${encodeURIComponent(slug.owner)}/${encodeURIComponent(slug.repo)}`
}

function matchGitHubItemPath(url: URL): RegExpExecArray | null {
  return GH_ITEM_PATH_RE.exec(url.pathname.replace(/\/+$/, ''))
}

function parseGitHubItemNumber(value: string): number | null {
  const parsed = Number.parseInt(value, 10)
  return parsed > 0 ? parsed : null
}

/** Parse bare/# issue or PR numbers and full GitHub URLs. */
export function parseGitHubIssueOrPRNumber(input: string): number | null {
  const trimmed = input.trim()
  if (!trimmed) {
    return null
  }

  const numeric = trimmed.startsWith('#') ? trimmed.slice(1) : trimmed
  if (/^\d+$/.test(numeric)) {
    return parseGitHubItemNumber(numeric)
  }

  let url: URL
  try {
    url = new URL(trimmed)
  } catch {
    return null
  }

  if (url.protocol !== 'https:' && url.protocol !== 'http:') {
    return null
  }

  const match = matchGitHubItemPath(url)
  if (!match) {
    return null
  }

  return parseGitHubItemNumber(match[4])
}

/** Parse owner/repo/number from GitHub-shaped issue/PR URLs; return null for other inputs. */
export function parseGitHubIssueOrPRLink(input: string): GitHubIssueOrPRLink | null {
  const trimmed = input.trim()
  if (!trimmed) {
    return null
  }

  let url: URL
  try {
    url = new URL(trimmed)
  } catch {
    return null
  }

  if (url.protocol !== 'https:' && url.protocol !== 'http:') {
    return null
  }

  const match = matchGitHubItemPath(url)
  if (!match) {
    return null
  }
  const number = parseGitHubItemNumber(match[4])
  if (number === null) {
    return null
  }

  return {
    // URL identity must preserve GHES server and non-default port; hostname would redirect API calls to 443.
    slug: { owner: match[1], repo: match[2], host: url.host },
    type: match[3].toLowerCase() === 'pull' ? 'pr' : 'issue',
    number
  }
}

export type GitHubRepoAddress = {
  slug: RepoSlug
  /** The address without any account name or token that was pasted with it. */
  cloneUrl: string
  hadCredentials: boolean
}

const REPO_PATH_RE = /^\/?([a-z\d](?:[a-z\d-]*[a-z\d])?)\/([\w.-]+?)(?:\.git)?\/?$/i
const SCP_ADDRESS_RE = /^git@github\.com:(\S+)$/i
// github.com pages that look like owner/repo but are not repositories.
const RESERVED_OWNERS = new Set([
  'about',
  'account',
  'apps',
  'collections',
  'customer-stories',
  'enterprise',
  'explore',
  'features',
  'login',
  'marketplace',
  'notifications',
  'organizations',
  'orgs',
  'search',
  'security',
  'sessions',
  'settings',
  'sponsors',
  'stars',
  'topics',
  'trending',
  'users'
])

function parseRepoPath(path: string): RepoSlug | null {
  const match = REPO_PATH_RE.exec(path)
  if (!match || /^\.{1,2}$/.test(match[2]) || RESERVED_OWNERS.has(match[1].toLowerCase())) {
    return null
  }
  return { owner: match[1], repo: match[2] }
}

/** Parse text that is only a github.com repository address; issue, pull request and file links return null. */
export function parseGitHubRepoUrl(input: string): GitHubRepoAddress | null {
  const trimmed = input.trim()
  if (!trimmed || /\s/.test(trimmed)) {
    return null
  }
  const scpPath = SCP_ADDRESS_RE.exec(trimmed)?.[1]
  if (scpPath) {
    const slug = parseRepoPath(scpPath)
    return slug && { slug, cloneUrl: sshCloneUrl(slug), hadCredentials: false }
  }

  let url: URL
  try {
    url = new URL(trimmed)
  } catch {
    return null
  }
  const host = url.hostname.toLowerCase()
  const isWeb = url.protocol === 'https:' || url.protocol === 'http:'
  if (host !== 'github.com' && !(isWeb && host === 'www.github.com')) {
    return null
  }
  const slug = parseRepoPath(url.pathname)
  if (!slug) {
    return null
  }
  if (isWeb) {
    return {
      slug,
      cloneUrl: `https://github.com/${slug.owner}/${slug.repo}`,
      hadCredentials: Boolean(url.username || url.password)
    }
  }
  if (url.protocol !== 'ssh:') {
    return null
  }
  return {
    slug,
    cloneUrl: sshCloneUrl(slug),
    hadCredentials: Boolean(url.password) || url.username !== 'git'
  }
}

function sshCloneUrl(slug: RepoSlug): string {
  return `git@github.com:${slug.owner}/${slug.repo}.git`
}
