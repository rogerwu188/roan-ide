import { useState } from 'react'
import {
  CircleOff,
  Check,
  ChevronsUpDown,
  CornerDownLeft,
  MessageSquare,
  CircleDot
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import {
  Command,
  CommandList,
  CommandInput,
  CommandEmpty,
  CommandItem
} from '@/components/ui/command'
import { Popover, PopoverTrigger, PopoverContent } from '@/components/ui/popover'
import { useTranslate } from '@/i18n/use-translate'
import { botResultsPlace } from '../../../../../shared/automation-bot-target'
import type { AutomationBotTarget } from '../../../../../shared/automations/automation-definition'
import { linearDestination } from './result-destination'

type Destination = AutomationBotTarget['resultsTo']

export function AutomationResultsPicker({
  target: { resultsTo },
  label,
  chatLabel,
  threadReady,
  linear,
  onPick
}: {
  target: AutomationBotTarget
  label: string
  chatLabel: string
  threadReady: boolean
  linear: boolean
  onPick: (next: Destination) => void
}): React.JSX.Element {
  const t = useTranslate()
  const [open, setOpen] = useState(false)
  const [issueOnly, setIssueOnly] = useState(false)
  const [search, setSearch] = useState('')
  const thread = t('automations.botTarget.resultsToThread', "The event's thread")
  const nowhere = t('automations.botTarget.resultsToNone', 'Nowhere')
  const issue = t('automations.botTarget.resultsToLinear', 'A Linear issue')
  const title =
    typeof resultsTo === 'object'
      ? botResultsPlace(resultsTo) || issue
      : { thread, chat: chatLabel, none: nowhere }[resultsTo]
  const query = search.trim()
  const matches = (name: string) => !issueOnly && name.toLowerCase().includes(query.toLowerCase())
  const typed = linear ? linearDestination(query, resultsTo) : null
  function pick(next: Destination): void {
    onPick(next)
    setOpen(false)
  }
  return (
    <Popover
      open={open}
      onOpenChange={(next) => {
        setSearch('')
        setIssueOnly(false)
        setOpen(next)
      }}
    >
      <PopoverTrigger asChild>
        <Button
          type="button"
          variant="outline"
          aria-label={label}
          className="w-full justify-between font-normal"
        >
          <span className="truncate">{title}</span>
          <ChevronsUpDown className="size-3.5 text-muted-foreground" />
        </Button>
      </PopoverTrigger>
      <PopoverContent
        align="start"
        className="w-[var(--radix-popover-trigger-width)] p-0"
        onEscapeKeyDown={(event) => {
          if (issueOnly) {
            event.preventDefault()
            setIssueOnly(false)
            setSearch('')
          }
        }}
      >
        <Command shouldFilter={false}>
          <CommandInput
            value={search}
            onValueChange={setSearch}
            onKeyDown={(event) => {
              if (event.key === 'Backspace' && !search) {
                setIssueOnly(false)
              }
            }}
            placeholder={
              issueOnly
                ? t(
                    'automations.botTarget.linearIssuePlaceholder',
                    'Issue key (e.g. ENG-123) or a Linear link'
                  )
                : t('automationHistory.search', 'Search destinations')
            }
          />
          <CommandList>
            <CommandEmpty>
              {issueOnly
                ? t('automations.botTarget.linearIssueInvalid', 'Enter a Linear issue key.')
                : t('automationHistory.noMatch', 'No matches')}
            </CommandEmpty>
            {typed && (
              <CommandItem value="issue" onSelect={() => pick(typed)}>
                <CircleDot />
                {botResultsPlace(typed)}
              </CommandItem>
            )}
            {matches(chatLabel) && (
              <CommandItem value="chat" onSelect={() => pick('chat')}>
                <MessageSquare />
                {chatLabel}
                {resultsTo === 'chat' && <Check className="ml-auto" />}
              </CommandItem>
            )}
            {threadReady && matches(thread) && (
              <CommandItem value="thread" onSelect={() => pick('thread')}>
                <CornerDownLeft />
                {thread}
                {resultsTo === 'thread' && <Check className="ml-auto" />}
              </CommandItem>
            )}
            {linear && matches(issue) && (
              <CommandItem
                value="linear"
                onSelect={() => {
                  setIssueOnly(true)
                  setSearch('')
                }}
              >
                <CircleDot />
                {issue}
                {typeof resultsTo === 'object' && 'linearIssue' in resultsTo && (
                  <Check className="ml-auto" />
                )}
              </CommandItem>
            )}
            {matches(nowhere) && (
              <CommandItem value="none" onSelect={() => pick('none')}>
                <CircleOff />
                {nowhere}
                {resultsTo === 'none' && <Check className="ml-auto" />}
              </CommandItem>
            )}
          </CommandList>
        </Command>
      </PopoverContent>
    </Popover>
  )
}
