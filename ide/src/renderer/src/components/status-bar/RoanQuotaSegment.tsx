import { useTranslate } from '@/i18n/use-translate'
import { QuotaPopover } from '@/components/roan/PoolQuota'
import { retryMemberQuota, useMemberQuota } from '@/components/roan/member-quota'
import { roanAuthIsConnected, useRoanAuth } from '@/components/roan/roan-auth-state'
import { STATUS_BAR_CONTEXT_MENU_EXEMPT_PROPS } from './composition/status-bar-context-menu-policy'

/** The signed-in member's own allowance, on every page. It never shrinks out of the bar. */
export function RoanQuotaSegment(): React.JSX.Element | null {
  const t = useTranslate()
  const { status } = useRoanAuth()
  const owner = roanAuthIsConnected(status) ? status?.reviewOwner : undefined
  const quota = useMemberQuota(owner)
  if (!owner || !quota || quota.state === 'disabled') {
    return null
  }
  if (quota.state === 'loading') {
    return (
      <span data-testid="roan-quota" className="shrink-0 px-1 text-muted-foreground">
        {t('roan.memberQuotaLoading', 'Loading quota')}
      </span>
    )
  }
  if (quota.state === 'failed') {
    return (
      <button
        type="button"
        data-testid="roan-quota"
        title={t('roan.memberQuotaRetry', 'Click to retry')}
        className="h-5 shrink-0 cursor-pointer rounded px-1 text-muted-foreground transition-colors hover:bg-accent hover:text-foreground"
        onClick={() => retryMemberQuota(owner)}
      >
        {t('roan.memberQuotaReadFailed', 'Can’t load quota right now')}
      </button>
    )
  }
  const text =
    quota.state === 'unlimited'
      ? t('roan.memberQuotaUnlimited', 'Unlimited quota')
      : t('roan.memberQuotaLeft', 'Quota left ${{amount}}', { amount: quota.remaining })
  return (
    <QuotaPopover
      key={owner}
      text={text}
      quota={quota}
      data-testid="roan-quota-details"
      className="h-5 shrink-0 px-1"
      {...STATUS_BAR_CONTEXT_MENU_EXEMPT_PROPS}
    >
      {quota.state === 'unlimited' ? (
        text
      ) : (
        <>
          <span className="@max-[44rem]/status-bar:hidden">{text}</span>
          <span className="hidden @max-[44rem]/status-bar:inline">${quota.remaining}</span>
        </>
      )}
    </QuotaPopover>
  )
}
