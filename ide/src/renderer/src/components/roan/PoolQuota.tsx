import type { NativeChatMessage } from '../../../../shared/native-chat/native-chat-types'
import { createContext } from 'react'
import { useTranslate } from '@/i18n/use-translate'
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover'
import { MemberQuotaDetails, quotaTone } from './MemberQuotaDetails'
import { useMemberQuota } from './member-quota'

export function isQuotaFailure(block: NativeChatMessage['blocks'][number]) {
  return block.type === 'text' && block.failure?.memberQuota === true
}

export const QuotaResendContext = createContext(false)

export function QuotaNotice({ message, inset }: { message: string; inset?: boolean }) {
  const t = useTranslate()
  return (
    <div
      role="alert"
      className={`min-w-0 rounded-xl border border-destructive p-4 text-sm [overflow-wrap:anywhere] ${inset ? 'mx-4 mb-3 shrink-0' : 'w-full'}`}
    >
      <div className="font-semibold text-destructive">
        {t('roan.memberQuotaRefused', 'Quota used up. This message was not sent.')}
      </div>
      <div className="mt-1 whitespace-pre-wrap text-muted-foreground">{message}</div>
    </div>
  )
}

export function PoolQuota({
  owner,
  working,
  quotaOnly = false,
  label
}: {
  owner: string
  working: boolean
  quotaOnly?: boolean
  label?: React.ReactNode
}) {
  const t = useTranslate()
  const quota = useMemberQuota(owner, working)
  if (!quota) {
    return quotaOnly ? null : label
  }
  const text = t('roan.memberQuotaRemaining', '${{amount}} left (official pricing)', {
    amount: quota.remaining
  })
  const row = (
    <>
      {label}
      <Popover>
        <PopoverTrigger asChild>
          <button
            type="button"
            data-member-quota=""
            className={`min-w-0 cursor-pointer rounded-sm px-0.5 text-left text-xs leading-5 font-medium whitespace-normal tabular-nums hover:bg-accent focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none ${quotaTone(quota)}`}
          >
            {text}
          </button>
        </PopoverTrigger>
        <PopoverContent
          side="top"
          align="start"
          sideOffset={8}
          collisionPadding={8}
          aria-label={text}
          className="w-72 max-w-[calc(100vw-1rem)] p-3.5"
        >
          <MemberQuotaDetails quota={quota} />
        </PopoverContent>
      </Popover>
    </>
  )
  return quotaOnly ? (
    <div className="mt-1 flex min-h-5.5 shrink-0 items-center gap-1.5 px-3 text-2xs">{row}</div>
  ) : (
    row
  )
}
