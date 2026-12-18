import { Copy } from 'lucide-react'
import { toast } from 'sonner'
import { DropdownMenuItem } from '@/components/ui/dropdown-menu'
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'
import { useTranslate } from '@/i18n/use-translate'

export type CopyRoanIdMenuItemCopy = {
  label: string
  tooltip: string
  copied: string
  failed: string
}

// Module level: React Compiler can't lower try/catch/finally inside a component.
async function copyRoanId(
  resolveRoanSessionId: () => Promise<string | null>,
  copy: CopyRoanIdMenuItemCopy,
  onSettled: (() => void) | undefined
): Promise<void> {
  try {
    const roanSessionId = await resolveRoanSessionId()
    if (roanSessionId) {
      await window.api.ui.writeClipboardText(roanSessionId)
      toast.success(copy.copied)
    } else {
      toast.error(copy.failed)
    }
  } catch {
    toast.error(copy.failed)
  } finally {
    onSettled?.()
  }
}

/** Copies an ROAN IDE id the host resolves at click, `roan_session_id:<id>`; null resolves as a failure. */
export function CopyRoanIdMenuItem({
  resolveRoanSessionId,
  copy,
  onSettled
}: {
  resolveRoanSessionId: () => Promise<string | null>
  copy: CopyRoanIdMenuItemCopy
  onSettled?: () => void
}): React.JSX.Element {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <DropdownMenuItem onSelect={() => void copyRoanId(resolveRoanSessionId, copy, onSettled)}>
          <Copy />
          {copy.label}
        </DropdownMenuItem>
      </TooltipTrigger>
      <TooltipContent side="right" sideOffset={8} className="max-w-[220px]">
        {copy.tooltip}
      </TooltipContent>
    </Tooltip>
  )
}

/** Copies the chat's ROAN IDE session ID from the host: `roan_session_id:<root>`, which `/clear` keeps. */
export function NativeChatCopyRoanSessionIdMenuItem({
  resolveRoanSessionId
}: {
  resolveRoanSessionId: () => Promise<string | null>
}): React.JSX.Element {
  const t = useTranslate()
  return (
    <CopyRoanIdMenuItem
      resolveRoanSessionId={resolveRoanSessionId}
      copy={{
        label: t('components.native-chat.contextMenu.copyRoanSessionId', 'Copy ROAN IDE Session ID'),
        tooltip: t(
          'components.native-chat.contextMenu.roanSessionIdTooltip',
          "ROAN IDE's ID for this chat, separate from the agent CLI's own session ID. Agents use it to refer to each other through ROAN IDE."
        ),
        copied: t(
          'components.native-chat.contextMenu.roanSessionIdCopied',
          'ROAN IDE session ID copied'
        ),
        failed: t(
          'components.native-chat.contextMenu.roanSessionIdCopyFailed',
          'Unable to copy ROAN IDE session ID'
        )
      }}
    />
  )
}
