import { useRef, useSyncExternalStore } from 'react'
import { Button } from '@/components/ui/button'
import type { ChatDraft } from './project-chat'
import { useTranslate } from '@/i18n/use-translate'
import { Textarea } from '@/components/ui/textarea'
import { TooltipProvider } from '@/components/ui/tooltip'
import { RoanComposerTools } from './RoanComposerTools'

export function RoanTaskPrompt({
  draft,
  prompt,
  setPrompt,
  busy,
  canAttach,
  currentDraft
}: {
  draft: ChatDraft
  prompt: string
  setPrompt: (value: string) => void
  busy: boolean
  canAttach: boolean
  currentDraft: () => boolean
}): React.JSX.Element {
  const t = useTranslate()
  const promptRef = useRef<HTMLTextAreaElement>(null)
  const files = useSyncExternalStore(draft.subscribe, draft.snapshot)
  const pending = files.items.some((item) => !item.id)
  return (
    <div className="space-y-2">
      <label className="text-xs font-medium" htmlFor="roan-task-prompt">
        {t('roan.taskDescription', 'Task description')}
      </label>
      <div className="rounded-xl border border-input bg-background p-2 shadow-xs focus-within:border-ring focus-within:ring-[3px] focus-within:ring-ring/50">
        <Textarea
          ref={promptRef}
          data-dictation-input=""
          id="roan-task-prompt"
          autoFocus
          rows={5}
          className="resize-none border-0 px-1 py-0 shadow-none focus-visible:ring-0 dark:bg-transparent"
          placeholder={t(
            'roan.describeTheTaskEGFixTheSign',
            'Describe the task, e.g. fix the sign-in layout in Safari and add tests'
          )}
          value={prompt}
          onChange={(e) => setPrompt(e.target.value)}
        />
        {files.items.map((item, index) => (
          <div key={index} className="flex items-center gap-2 text-xs">
            <span className="min-w-0 flex-1 truncate">{item.name}</span>
            {!item.id &&
              t(
                'components.native-chat.composer.waitingForUpload',
                'Waiting for upload to finish…'
              )}
            <Button
              type="button"
              variant="ghost"
              size="xs"
              disabled={busy || Boolean(files.busy)}
              onClick={() => {
                if (currentDraft()) {
                  void draft.remove(window.api.roan, item)
                }
              }}
            >
              {t('components.native-chat.composer.removeAttachment', 'Remove attachment')}
            </Button>
          </div>
        ))}
        {files.error && (
          <div role="alert" className="text-xs text-destructive">
            {files.error}
          </div>
        )}
        <div className="mt-1 flex items-center gap-2">
          <TooltipProvider>
            <RoanComposerTools
              key={JSON.stringify([draft.scope.expectedOwner, draft.scope.project])}
              input={promptRef}
              draft={draft}
              current={currentDraft}
              canAttach={canAttach}
              disabled={busy || Boolean(files.busy)}
            />
          </TooltipProvider>
          <span role="status" className="text-xs text-muted-foreground">
            {files.busy}
          </span>
          {pending && !files.busy && (
            <Button
              type="button"
              variant="outline"
              size="xs"
              disabled={!canAttach}
              onClick={() => void draft.upload(window.api.roan, [], currentDraft)}
            >
              {t('components.native-chat.composer.retryUpload', 'Retry upload')}
            </Button>
          )}
        </div>
      </div>
    </div>
  )
}
