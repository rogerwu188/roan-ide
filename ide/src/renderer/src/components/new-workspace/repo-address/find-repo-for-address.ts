import { githubRepoIdentityKey } from '../../../../../shared/github/repositories/repository-identity-key'
import type { RepoSlug } from '../../../../../shared/github/repositories/links'
import { getRepoExecutionHostId } from '../../../../../shared/execution-host/execution-host'
import { isFolderRepo } from '../../../../../shared/repository/repo-kind'
import { buildTaskSourceContextFromRepo } from '../../../../../shared/work-items/task-source-context'
import type { RepoOption } from '../name-field/smart-workspace-name-field-model'
import { getRepoSlugCached, sameSlug } from '../source-search/smart-workspace-repo-slug'

// An unreachable host must not hold the notice back.
const LOOKUP_TIMEOUT_MS = 3_000

function hasKnownRemote(repo: RepoOption, slug: RepoSlug): boolean {
  const key = repo.gitRemoteIdentity?.canonicalKey?.trim().toLowerCase()
  return key === `github.com/${githubRepoIdentityKey(slug)}`
}

/** The listed project cloned from this address: the selected one first, then one on the same host. */
export async function findRepoForAddress(
  repos: readonly RepoOption[],
  selectedRepo: RepoOption | null | undefined,
  slug: RepoSlug,
  cache: Map<string, RepoSlug>
): Promise<RepoOption | null> {
  const selectedHostId = selectedRepo ? getRepoExecutionHostId(selectedRepo) : null
  const rank = (repo: RepoOption): number =>
    repo.id === selectedRepo?.id ? 0 : getRepoExecutionHostId(repo) === selectedHostId ? 1 : 2
  const candidates = repos
    .filter((repo) => !isFolderRepo(repo))
    .sort((left, right) => rank(left) - rank(right))
  // The saved identity prefers `upstream`, so a fork still needs its own remote looked up.
  const lookUp = async (repo: RepoOption): Promise<boolean> => {
    if (hasKnownRemote(repo, slug)) {
      return true
    }
    const context = buildTaskSourceContextFromRepo({
      provider: 'github',
      projectId: repo.id,
      repo
    })
    const found = await getRepoSlugCached(repo, context, cache)
    return found !== null && sameSlug(found, slug)
  }
  const giveUp = new Promise<false>((resolve) => {
    window.setTimeout(() => resolve(false), LOOKUP_TIMEOUT_MS)
  })
  const matches = await Promise.all(candidates.map((repo) => Promise.race([lookUp(repo), giveUp])))
  return candidates.find((_, index) => matches[index]) ?? null
}
