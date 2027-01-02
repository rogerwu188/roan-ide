import type { GitCommandRunner } from '../../../shared/git/remotes/git-effective-upstream'
import type { GitPushTargetResolution } from '../../../shared/git/remotes/git-push-target-resolution'
import { getGitCurrentBranchName } from '../../../shared/git/refs/git-current-branch'
import type { GitPushLease } from '../../../shared/worktree/types'

/** Pin only the branch the user reviewed. A fork can have a different upstream. */
export async function forcePushLeaseArgs(
  resolution: Exclude<GitPushTargetResolution, { kind: 'rejected' }>,
  options: { forceWithLease?: boolean; pushLease?: GitPushLease },
  runGit: GitCommandRunner
): Promise<string[]> {
  let forceWithLeaseArg = options.forceWithLease
    ? resolution.kind === 'first-publish' && resolution.requireAbsentRemoteBranch
      ? `--force-with-lease=refs/heads/${resolution.requireAbsentRemoteBranch}:`
      : '--force-with-lease'
    : null
  const lease = options.pushLease
  if (forceWithLeaseArg === '--force-with-lease' && lease && resolution.kind === 'target') {
    const branch =
      resolution.refspec.split(':')[1]?.replace(/^refs\/heads\//, '') ||
      (await getGitCurrentBranchName(runGit))
    const destination = `${resolution.remote}/${branch}`
    if (
      branch &&
      (lease.upstreamName === destination || lease.upstreamName === `remotes/${destination}`)
    ) {
      if (!/^(?:[a-f0-9]{40}|[a-f0-9]{64})$/i.test(lease.upstreamOid)) {
        throw new Error('Invalid remote commit id')
      }
      forceWithLeaseArg = `--force-with-lease=refs/heads/${branch}:${lease.upstreamOid}`
    }
  }
  if (!forceWithLeaseArg) {
    return []
  }
  return forceWithLeaseArg === '--force-with-lease'
    ? [forceWithLeaseArg, '--force-if-includes']
    : [forceWithLeaseArg]
}
