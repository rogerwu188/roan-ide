import { useId, useState } from 'react'
import { ChevronDown, RotateCw } from 'lucide-react'
import { useTranslate } from '@/i18n/use-translate'
import { DropdownMenuItem } from '@/components/ui/dropdown-menu'
import type { LimitedQuota, UnlimitedQuota } from '../../../../shared/roan/member-quota'
import { retryMemberQuota, type QuotaReading } from './member-quota'

export function quotaTone(quota: LimitedQuota | UnlimitedQuota) {
  if (quota.state === 'exhausted') {
    return 'text-destructive'
  }
  return quota.state === 'low' ? 'text-amber-700 dark:text-amber-400' : 'text-foreground'
}

export function MemberQuotaDetails({ quota }: { quota: LimitedQuota | UnlimitedQuota }) {
  const t = useTranslate()
  const unlimited = quota.state === 'unlimited'
  if (!unlimited && !quota.details) {
    return (
      <p className="text-xs text-muted-foreground">
        {t('roan.memberQuotaUnavailable', 'Usage details are currently unavailable.')}
      </p>
    )
  }
  const used = unlimited ? quota.used : quota.details?.used
  const vendors = unlimited ? quota.vendors : quota.details
  const row = (label: string, value: string, tone = 'text-foreground') => (
    <div className="flex items-baseline justify-between gap-2">
      <dt className="min-w-0 text-muted-foreground">{label}</dt>
      <dd className={`shrink-0 font-medium tabular-nums ${tone}`}>{value}</dd>
    </div>
  )
  return (
    <dl data-member-quota-details="" className="space-y-2 text-xs leading-4">
      {row(
        t('roan.memberQuotaLimit', 'Total quota (official pricing)'),
        unlimited ? t('roan.memberQuotaNoLimit', 'Unlimited') : `$${quota.details?.limit}`
      )}
      {used && row(t('roan.memberQuotaUsed', 'Used (official pricing)'), `$${used}`)}
      {!unlimited &&
        row(
          t('roan.memberQuotaBalance', 'Remaining quota (official pricing)'),
          `$${quota.remaining}`,
          quotaTone(quota)
        )}
      {vendors && (
        <div className="space-y-2 border-t pt-2">
          {row(t('roan.memberQuotaClaude', 'Claude (official pricing)'), `$${vendors.claude}`)}
          {row(t('roan.memberQuotaGpt', 'GPT (official pricing)'), `$${vendors.gpt}`)}
          {vendors.other &&
            row(t('roan.memberQuotaOther', 'Other (official pricing)'), `$${vendors.other}`)}
        </div>
      )}
    </dl>
  )
}

export function AccountQuotaItem({ quota, owner }: { quota: QuotaReading; owner: string }) {
  const t = useTranslate()
  const [open, setOpen] = useState(false)
  const id = useId()
  if (quota.state === 'disabled') {
    return null
  }
  if (quota.state === 'loading' || quota.state === 'failed') {
    const failed = quota.state === 'failed'
    return (
      <DropdownMenuItem
        data-member-quota-account=""
        disabled={!failed}
        className="h-auto gap-1.5 whitespace-normal text-muted-foreground"
        onSelect={(event) => {
          event.preventDefault()
          retryMemberQuota(owner)
        }}
      >
        <span className="min-w-0 flex-1">
          {failed
            ? t('roan.memberQuotaReadFailed', 'Can’t load quota right now')
            : t('roan.memberQuotaLoading', 'Loading quota')}
        </span>
        {failed && <RotateCw aria-label={t('roan.memberQuotaRetry', 'Click to retry')} />}
      </DropdownMenuItem>
    )
  }
  return (
    <>
      <DropdownMenuItem
        data-member-quota-account=""
        aria-expanded={open}
        aria-controls={open ? id : undefined}
        className="h-auto gap-1.5 whitespace-normal"
        onSelect={(event) => {
          event.preventDefault()
          setOpen((visible) => !visible)
        }}
      >
        <span className="min-w-0 flex-1">
          {t('roan.memberQuotaBalance', 'Remaining quota (official pricing)')}
        </span>
        <span className={`shrink-0 font-medium tabular-nums ${quotaTone(quota)}`}>
          {quota.state === 'unlimited'
            ? t('roan.memberQuotaNoLimit', 'Unlimited')
            : `$${quota.remaining}`}
        </span>
        <ChevronDown aria-hidden className={`size-3.5 ${open ? 'rotate-180' : ''}`} />
      </DropdownMenuItem>
      {open && (
        <div id={id} className="mx-1 my-1 rounded-md bg-muted/60 p-2.5">
          <MemberQuotaDetails quota={quota} />
        </div>
      )}
    </>
  )
}
