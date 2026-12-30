import { memo, useId, useState } from 'react'
import { ChevronDown, Paperclip, X } from 'lucide-react'
import { useTranslate } from '@/i18n/use-translate'
import { Button } from '@/components/ui/button'
import type { PoolHistoryMessage } from './pool-workspace'
import { poolHistoryLabels, type ChatDraft } from './project-chat'

function fitsPreview(messages: readonly PoolHistoryMessage[]): boolean {
  if (messages.length > 4) {
    return false
  }
  const text = messages.map((message) => message.text).join('\n')
  return text.length <= 400 && text.split('\n').length <= 6
}

export const PoolHistoryAttachment = memo(function PoolHistoryAttachment({
  messages,
  draft,
  disabled
}: {
  messages: readonly PoolHistoryMessage[]
  draft: ChatDraft
  disabled: boolean
}) {
  const t = useTranslate()
  const labels = poolHistoryLabels(t)
  const id = useId()
  const [expanded, setExpanded] = useState(() => fitsPreview(messages))
  return (
    <div className="mx-1 mt-2 rounded-lg border bg-muted/30 text-xs">
      <div className="flex items-center gap-1 pr-1">
        <button
          type="button"
          aria-expanded={expanded}
          aria-controls={id}
          className="flex min-w-0 flex-1 items-center gap-2 rounded-md px-2 py-1.5 text-left font-medium hover:bg-accent focus-visible:ring-2 focus-visible:ring-ring"
          onClick={() => setExpanded(!expanded)}
        >
          <Paperclip aria-hidden className="size-3.5 shrink-0 text-muted-foreground" />
          <span className="flex-1">
            {messages.length === 1
              ? t('roan.poolHistoryOne', '1 message attached')
              : t('roan.poolHistoryCount', '{{total}} messages attached', {
                  total: messages.length
                })}
          </span>
          <ChevronDown aria-hidden className={expanded ? 'size-3.5 rotate-180' : 'size-3.5'} />
        </button>
        <Button
          type="button"
          variant="ghost"
          size="icon-xs"
          disabled={disabled}
          aria-label={t('roan.removePoolHistory', 'Remove conversation history')}
          onClick={() => draft.removeHistory()}
        >
          <X aria-hidden />
        </Button>
      </div>
      <div id={id} hidden={!expanded} className="max-h-40 space-y-1 overflow-auto border-t p-2">
        {expanded &&
          messages.map(({ role, text }, index) => (
            <p key={index} className="whitespace-pre-wrap leading-relaxed [overflow-wrap:anywhere]">
              <strong className="font-semibold">{labels[role]}</strong>
              {text}
            </p>
          ))}
      </div>
    </div>
  )
})
