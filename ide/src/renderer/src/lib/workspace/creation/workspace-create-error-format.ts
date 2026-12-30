import { translate } from '@/i18n/i18n'
import { readIpcErrorDetail } from '@/runtime/errors/ipc-error'
import {
  REMOTE_SIGN_IN_FAILED_TEXT,
  REPO_HAS_NO_COMMITS_TEXT
} from '../../../../../shared/git/refs/base-ref-failure-message'

export type MissingBaseKind = 'missing-base' | 'no-commits'

export type WorkspaceCreateErrorDisplay = {
  title: string
  message: string
  help?: string
  kind?: MissingBaseKind
}

export type WorkspaceCreateErrorContext = {
  projectName?: string
  /** Some of the project's branches, as shown to the user. */
  branches?: readonly string[]
}

const MISSING_BASE_REF_ANCHOR = 'could not resolve a default base ref'
const BASE_REF_LOOKUP_FAILED_ANCHOR = 'could not look up the default base branch'

export function formatWorkspaceCreateError(
  error: unknown,
  context: WorkspaceCreateErrorContext = {}
): WorkspaceCreateErrorDisplay {
  const message =
    readIpcErrorDetail(error) ??
    translate('components.toastFallbacks.worktreeCreateFailed', 'Failed to create worktree.')

  const normalizedMessage = message.toLowerCase()
  if (normalizedMessage.includes(BASE_REF_LOOKUP_FAILED_ANCHOR)) {
    return {
      title: translate(
        'components.toastFallbacks.baseBranchLookupFailedTitle',
        'Could not look up the base branch'
      ),
      message: translate(
        'components.toastFallbacks.baseBranchLookupFailedMessage',
        "Git failed or timed out while looking up this repo's default base branch."
      ),
      help: translate(
        'components.toastFallbacks.baseBranchLookupFailedHelp',
        'Try again, or select a base branch in Create From.'
      )
    }
  }
  if (normalizedMessage.includes(MISSING_BASE_REF_ANCHOR)) {
    return message.includes(REPO_HAS_NO_COMMITS_TEXT)
      ? noCommitsDisplay(context)
      : missingBaseDisplay(context)
  }
  if (message.includes(REMOTE_SIGN_IN_FAILED_TEXT)) {
    return remoteSignInFailureDisplay()
  }

  return {
    title: message,
    message
  }
}

function noCommitsDisplay({
  projectName
}: WorkspaceCreateErrorContext): WorkspaceCreateErrorDisplay {
  return {
    kind: 'no-commits',
    title: translate('components.missingBase.noCommitsTitle', 'This project is still empty'),
    message: projectName
      ? translate(
          'components.missingBase.noCommitsInProject',
          'Project "{{project}}" has no commits yet, so there is nothing to start from.',
          { project: projectName }
        )
      : translate(
          'components.missingBase.noCommits',
          'This project has no commits yet, so there is nothing to start from.'
        ),
    help: translate(
      'components.missingBase.noCommitsHelp',
      'Create an initial commit first, then try again. You can also use another project.'
    )
  }
}

function missingBaseDisplay({
  projectName,
  branches = []
}: WorkspaceCreateErrorContext): WorkspaceCreateErrorDisplay {
  const reason = projectName
    ? translate(
        'components.missingBase.inProject',
        'ROAN IDE could not tell which branch of project "{{project}}" to start from.',
        { project: projectName }
      )
    : translate(
        'auto.lib.workspace.create.error.format.37cf0bc991',
        'ROAN IDE could not resolve a usable base ref for this workspace.'
      )
  const listed = branches.length
    ? translate('components.missingBase.branches', 'Its branches: {{branches}}.', {
        branches: branches.join(', ')
      })
    : null
  return {
    kind: 'missing-base',
    title: translate('auto.lib.workspace.create.error.format.64555d0014', 'No base branch found'),
    message: listed ? `${reason} ${listed}` : reason,
    help: translate(
      'components.missingBase.help',
      'Choose a branch to start from, or use another project.'
    )
  }
}

/** A clone or fetch the remote refused: say it is about permission, and how to sign in. */
export function remoteSignInFailureDisplay(): Required<Omit<WorkspaceCreateErrorDisplay, 'kind'>> {
  return {
    title: translate('components.remoteSignIn.title', 'No permission to open this repository'),
    message: translate(
      'components.remoteSignIn.message',
      'The repository is private or does not exist, or this computer is not signed in to an account that can open it.'
    ),
    help: translate(
      'components.remoteSignIn.help',
      'Check the address and ask the repository owner to give your account access. Then sign in on the computer that holds the project: open a terminal, run "gh auth login", follow the steps, and try again. If you use an SSH address, add your SSH key to your GitHub account.'
    )
  }
}

/** The creation panels show only a title and one line under it. */
export function getWorkspaceCreateErrorPanelHelp(
  error: WorkspaceCreateErrorDisplay
): string | undefined {
  return error.help ? `${error.message} ${error.help}` : undefined
}

export function getWorkspaceCreateErrorToastMessage(error: WorkspaceCreateErrorDisplay): string {
  return error.help ? error.title : error.message
}
