import { useId, useState } from 'react'
import { ChevronDown } from 'lucide-react'
import { useTranslate } from '@/i18n/use-translate'
import { DropdownMenuItem } from '@/components/ui/dropdown-menu'
import type { MemberQuota } from '../../../../shared/roan/member-quota'

export function quotaTone(quota: MemberQuota) {
  if (quota.state === 'exhausted') {
    return 'text-destructive'
  }
  return quota.state === 'low' ? 'text-amber-700 dark:text-amber-400' : 'text-foreground'
}

export function MemberQuotaDetails({ quota }: { quota: MemberQuota }) {
  const t = useTranslate()
  const { details } = quota
  if (!details) {
    return (
      <p className="text-xs text-muted-foreground">
        {t('roan.memberQuotaUnavailable', 'Usage details are currently unavailable.')}
      </p>
    )
  }
  const row = (label: string, amount: string, tone = 'text-foreground') => (
    <div className="flex items-baseline justify-between gap-2">
      <dt className="min-w-0 text-muted-foreground">{label}</dt>
      <dd className={`shrink-0 font-medium tabular-nums ${tone}`}>${amount}</dd>
    </div>
  )
  return (
    <dl data-member-quota-details="" className="space-y-2 text-xs leading-4">
      {row(t('roan.memberQuotaLimit', 'Total quota (official pricing)'), details.limit)}
      {row(t('roan.memberQuotaUsed', 'Used (official pricing)'), details.used)}
      {row(
        t('roan.memberQuotaBalance', 'Remaining quota (official pricing)'),
        quota.remaining,
        quotaTone(quota)
      )}
      <div className="space-y-2 border-t pt-2">
        {row(t('roan.memberQuotaClaude', 'Claude (official pricing)'), details.claude)}
        {row(t('roan.memberQuotaGpt', 'GPT (official pricing)'), details.gpt)}
        {details.other &&
          row(t('roan.memberQuotaOther', 'Other (official pricing)'), details.other)}
      </div>
    </dl>
  )
}

export function AccountQuotaItem({ quota }: { quota: MemberQuota }) {
  const t = useTranslate()
  const [open, setOpen] = useState(false)
  const id = useId()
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
          ${quota.remaining}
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
