import { REPO_HAS_NO_COMMITS_TEXT } from '../../../../shared/git/refs/base-ref-failure-message'
import { gitExecFileAsync } from '../../command-runner/git-exec-file'
import { withRepositoryGitCause } from '../../repository-git-cause'
import {
  DEFAULT_BASE_REF_PROBE_TIMEOUT_MS,
  gitExecOptions,
  type LocalGitExecOptions
} from './repo-default-base-ref'

/** Adds the no-commits reason when the repo is empty; a failed probe keeps the plain message. */
export async function withNoCommitsReason(
  message: string,
  repoPath: string,
  options: LocalGitExecOptions = {}
): Promise<string> {
  try {
    const { stdout } = await withRepositoryGitCause(
      repoPath,
      options,
      { family: 'refs', reason: 'base-refresh', cache: 'uncached' },
      () =>
        gitExecFileAsync(['rev-list', '-n', '1', '--all'], {
          ...gitExecOptions(repoPath, options),
          timeout: DEFAULT_BASE_REF_PROBE_TIMEOUT_MS
        })
    )
    return stdout.trim() ? message : `${message} ${REPO_HAS_NO_COMMITS_TEXT}`
  } catch {
    return message
  }
}
