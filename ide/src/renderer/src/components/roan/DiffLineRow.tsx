import { useTranslate } from '@/i18n/use-translate'
import type React from 'react'
import { Button } from '@/components/ui/button'
import { Textarea } from '@/components/ui/textarea'
import type { RoanDiffLine, RoanLineComment } from '../../../../shared/roan/types'

export function DiffLineRow({
  disabled,
  file,
  line,
  comments,
  draft,
  onStartDraft,
  onDraftChange,
  onDraftSave,
  onDraftCancel,
  onRemoveComment
}: {
  disabled: boolean
  file: string
  line: RoanDiffLine
  comments: RoanLineComment[] | undefined
  draft: { file: string; side: 'new' | 'old'; line: number; text: string } | null
  onStartDraft: (side: 'new' | 'old', line: number) => void
  onDraftChange: (text: string) => void
  onDraftSave: () => void
  onDraftCancel: () => void
  onRemoveComment: (id: string) => void
}): React.JSX.Element {
  const t = useTranslate()

  const side: 'new' | 'old' = line.type === 'del' ? 'old' : 'new'
  const lineNo = (side === 'old' ? line.oldLine : line.newLine) ?? 0
  const bg =
    line.type === 'add' ? 'bg-status-success/10' : line.type === 'del' ? 'bg-destructive/10' : ''
  const prefix = line.type === 'add' ? '+' : line.type === 'del' ? '-' : ' '
  return (
    <div className="group">
      <div className={`flex items-start ${bg}`}>
        <span className="w-10 shrink-0 select-none px-1 text-right text-muted-foreground/60">
          {line.oldLine ?? ''}
        </span>
        <span className="w-10 shrink-0 select-none px-1 text-right text-muted-foreground/60">
          {line.newLine ?? ''}
        </span>
        <span className="w-4 shrink-0 select-none text-muted-foreground">{prefix}</span>
        <span className="min-w-0 flex-1 whitespace-pre-wrap break-all text-foreground">
          {line.text}
        </span>
        {lineNo > 0 ? (
          <button
            type="button"
            disabled={disabled}
            className="mr-2 shrink-0 rounded px-1 text-[10px] text-muted-foreground opacity-0 hover:bg-accent group-hover:opacity-100"
            title={t('roan.addCommentAt', 'Add comment at {{value0}}:{{value1}}', {
              value0: file,
              value1: lineNo
            })}
            onClick={() => onStartDraft(side, lineNo)}
          >
            {t('roan.comment', '＋ Comment')}
          </button>
        ) : null}
      </div>
      {comments?.map((c) => (
        <div
          key={c.id}
          className="mx-2 my-1 rounded-md border border-primary/30 bg-primary/5 px-2 py-1 font-sans text-[11px] text-foreground"
        >
          <span className="mr-1 font-semibold text-primary">{t('roan.comment234', 'Comment')}</span>
          <span className="break-all">{c.text}</span>
          <button
            type="button"
            disabled={disabled}
            className="ml-2 text-[10px] text-muted-foreground hover:text-destructive"
            onClick={() => onRemoveComment(c.id)}
          >
            {t('roan.delete', 'Delete')}
          </button>
        </div>
      ))}
      {draft ? (
        <div className="mx-2 my-1 space-y-1 rounded-md border border-border bg-background p-2 font-sans">
          <Textarea
            disabled={disabled}
            autoFocus
            rows={2}
            placeholder={t('roan.reviewCommentFor', 'Review comment for {{value0}}:{{value1}}', {
              value0: file,
              value1: draft.line
            })}
            value={draft.text}
            onChange={(e) => onDraftChange(e.target.value)}
          />
          <div className="flex justify-end gap-1">
            <Button
              type="button"
              size="xs"
              variant="ghost"
              disabled={disabled}
              onClick={onDraftCancel}
            >
              {t('roan.cancel', 'Cancel')}
            </Button>
            <Button
              type="button"
              size="xs"
              disabled={disabled || !draft.text.trim()}
              onClick={onDraftSave}
            >
              {t('roan.saveComment', 'Save comment')}
            </Button>
          </div>
        </div>
      ) : null}
    </div>
  )
}
