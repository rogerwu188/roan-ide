import { createContext, useContext, useMemo } from 'react'
import { useTranslate } from '@/i18n/use-translate'
import type { StructuredPromptItem } from '../../../../../shared/agent-session/view/structured-agent-session-message-projection'
import { agentJournalItemSubagentId } from '../../../../../shared/agent-session/journal/agent-session-journal-producer'
import {
  isToolCallBlock,
  type NativeChatSubagentEntry
} from '../../../../../shared/native-chat/native-chat-types'
import type { NativeChatTranscriptProjection } from '../../../../../shared/native-chat/transcript/native-chat-transcript-projection'
import { subagentModelLabel } from '../../../../../shared/native-chat/transcript/subagents/native-chat-subagent-entry-detail'
import { sayNativeChatSubagentStateHeading } from './native-chat-subagent-group-words-text'

export const SubagentPrompts = createContext<readonly StructuredPromptItem[]>([])
export const SubagentRows = createContext<NativeChatTranscriptProjection['subagentRows']>(new Map())

export function NativeChatSubagentQuestions({
  agents,
  onOpen
}: {
  agents: readonly NativeChatSubagentEntry[]
  onOpen?: (id: string) => void
}): React.JSX.Element {
  const prompts = useContext(SubagentPrompts)
  const t = useTranslate()
  return (
    <>
      {prompts.map((prompt) => {
        const agent = agents.find((a) => a.id === agentJournalItemSubagentId(prompt))
        if (!agent) {
          return null
        }
        const body = prompt.body
        const text =
          body.kind === 'question'
            ? body.questions?.map((q) => q.question).join(' · ') || body.question
            : body.title
        return (
          <button
            type="button"
            key={prompt.itemId}
            disabled={!onOpen}
            onClick={() => onOpen?.(agent.id)}
            className="ml-5 block max-w-[calc(100%-1.25rem)] rounded-md bg-foreground/5 px-3 py-2 text-left text-sm whitespace-pre-wrap wrap-anywhere enabled:hover:bg-foreground/10"
          >
            <span className="block text-xs text-muted-foreground">
              {agent.label} · {t('components.native-chat.subagents.needsYou', 'Needs you')}
            </span>
            {text}
          </button>
        )
      })}
    </>
  )
}

export function NativeChatSubagentProgress({
  agent,
  elapsed
}: {
  agent: NativeChatSubagentEntry
  elapsed?: React.ReactNode
}): React.JSX.Element {
  const rows = useContext(SubagentRows).get(agent.id)
  const tools = useMemo(() => {
    const counts = new Map<string, number>()
    for (const row of rows ?? []) {
      for (const block of row.message.blocks) {
        if (isToolCallBlock(block)) {
          counts.set(block.name, (counts.get(block.name) ?? 0) + 1)
        }
      }
    }
    return [...counts].map(([name, count]) => (count > 1 ? `${name} ×${count}` : name))
  }, [rows])
  const current =
    agent.state === 'working'
      ? [agent.operation?.toolName, agent.operation?.input].filter(Boolean).join(' ') ||
        agent.lastMessage
      : ''
  return (
    <div className="mb-1 ml-5 flex min-w-0 flex-col gap-1 text-xs text-muted-foreground">
      <div className="flex flex-wrap items-center gap-x-2">
        <span>{sayNativeChatSubagentStateHeading(agent.state)}</span>
        {agent.model && <span>{subagentModelLabel(agent.model)}</span>}
        {elapsed}
        {tools.map((tool) => (
          <span className="rounded bg-foreground/5 px-1.5 py-0.5 wrap-anywhere" key={tool}>
            {tool}
          </span>
        ))}
      </div>
      {current && <span className="line-clamp-2 whitespace-pre-wrap wrap-anywhere">{current}</span>}
    </div>
  )
}
