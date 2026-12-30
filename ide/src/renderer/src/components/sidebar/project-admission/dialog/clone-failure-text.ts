import { remoteSignInFailureDisplay } from '@/lib/workspace/creation/workspace-create-error-format'
import { isRemoteSignInFailure } from '../../../../../../shared/git/refs/base-ref-failure-message'
import { stripCredentialsFromMessage } from '../../../../../../shared/git/remotes/git-remote-error'

/** What the clone window says when cloning fails. */
export function cloneFailureText(message: string): string {
  const detail = stripCredentialsFromMessage(message)
  if (!isRemoteSignInFailure(detail)) {
    return detail
  }
  const { title, message: reason, help } = remoteSignInFailureDisplay()
  return `${title}\n${reason}\n${help}\n\n${detail}`
}
