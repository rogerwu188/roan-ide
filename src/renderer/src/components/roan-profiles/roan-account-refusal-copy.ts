// @protected-copy scope=file
import type { Translate } from '@/i18n/use-translate'
import { HOST_COPY } from '../../../../shared/host-copy/host-copy'

/** An ROAN IDE account organization-policy refusal in the UI language; null for any other code or a
 *  refusal missing its policy error, so the caller shows the host's English. */
export function roanAccountRefusalText(
  code: string,
  t: Translate,
  params?: Record<string, string>
): string | null {
  switch (code) {
    case 'roanAccountOrgPolicyInvalid':
      return typeof params?.error === 'string'
        ? t('hostCopy.roanAccountOrgPolicyInvalid', HOST_COPY.roanAccountOrgPolicyInvalid, {
            error: params.error
          })
        : null
    case 'roanAccountOrgNotApproved':
      return t('hostCopy.roanAccountOrgNotApproved', HOST_COPY.roanAccountOrgNotApproved)
    default:
      return null
  }
}
