import type { GhAccountBinding } from '../../../../../shared/github/accounts/account-binding'
import { toast } from 'sonner'
import { readIpcErrorDetail } from '@/runtime/errors/ipc-error'
import type { GitHubPRReviewEvent } from '../../../../../shared/github/pull-requests/pr-review-submission'
import type { GitHubRepositoryIdentity as GitHubOwnerRepo } from '../../../../../shared/github/repositories/repository-identity'
import type { GitHubWorkItem } from '../../../../../shared/github/work-items/work-item-types'
import type { TaskSourceContext } from '../../../../../shared/work-items/task-source-context'
import { translate } from '@/i18n/i18n'
import { codeHostErrorText } from '@/lib/source-control/remote/code-host-error-copy'

function submittedMessage(event: GitHubPRReviewEvent): string {
  if (event === 'APPROVE') {
    return translate('auto.components.PullRequestPage.reviewApproved', 'Pull request approved')
  }
  if (event === 'REQUEST_CHANGES') {
    return translate('auto.components.PullRequestPage.reviewChangesRequested', 'Changes requested')
  }
  return translate('auto.components.PullRequestPage.reviewCommented', 'Review submitted')
}

/** Resolves true once GitHub accepted the review, so the composer can clear its draft. */
export async function submitPullRequestReview(args: {
  item: GitHubWorkItem
  event: GitHubPRReviewEvent
  body: string
  commitId: string | null
  repoPath: string | null
  repoId: string | null
  sourceContext?: TaskSourceContext | null
  prRepo: GitHubOwnerRepo | null
  expectedGhAccount?: GhAccountBinding | null
  setReviewPending: (value: boolean) => void
  onMutated: () => void
}): Promise<boolean> {
  if (!window.api.gh.submitPRReview) {
    return false
  }
  args.setReviewPending(true)
  try {
    const result = await window.api.gh.submitPRReview({
      repoPath: args.repoPath ?? '',
      repoId: args.repoId ?? undefined,
      sourceContext: args.sourceContext,
      prNumber: args.item.number,
      prRepo: args.prRepo,
      reviewEvent: args.event,
      body: args.body,
      commitId: args.commitId,
      expectedGhAccount: args.expectedGhAccount
    })
    if (!result.ok) {
      toast.error(codeHostErrorText(result))
      return false
    }
    toast.success(submittedMessage(args.event))
    return true
  } catch (err) {
    toast.error(
      readIpcErrorDetail(err) ??
        translate('auto.components.PullRequestPage.reviewFailed', 'Failed to submit review')
    )
    return false
  } finally {
    args.setReviewPending(false)
    // Why: a timeout doesn't prove GitHub rejected the review; reread so the page shows what landed.
    args.onMutated()
  }
}
