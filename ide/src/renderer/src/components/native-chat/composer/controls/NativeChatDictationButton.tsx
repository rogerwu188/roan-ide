import { Mic, Square } from 'lucide-react'
import { useRef } from 'react'
import { Button } from '@/components/ui/button'
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'
import { useTranslate } from '@/i18n/use-translate'
import { useOptionalShortcutLabel } from '@/lib/keyboard/useShortcutLabel'
import { useAppStoreKey } from '@/store/use-app-store-keys'
import {
  AUTO_HOLD_THRESHOLD_MS,
  dictationShortcutMode
} from '../../../../../../shared/speech/dictation/dictation-shortcut-mode'

/** The composer's mic: a tap toggles dictation, or in hold mode it records while pressed. */
export function NativeChatDictationButton({
  disabled,
  isDictating,
  isHoldMode,
  onToggle,
  onHoldStart,
  onHoldEnd,
  compact = false
}: {
  disabled: boolean
  isDictating: boolean
  isHoldMode: boolean
  onToggle: () => void
  onHoldStart: () => void
  onHoldEnd: () => void
  /** Compact 24px button for inline fields such as Needs-you "Other…" rows. */
  compact?: boolean
}): React.JSX.Element {
  const t = useTranslate()
  const shortcut = useOptionalShortcutLabel('voice.dictation')
  const auto = useAppStoreKey('settings', (s) => dictationShortcutMode(s?.voice) === 'auto')
  const press = useRef<{ id: number; time: number } | null>(null)
  const label = isDictating
    ? t('components.native-chat.composer.stopDictation', 'Stop dictation')
    : isHoldMode
      ? t('components.native-chat.composer.holdDictation', 'Hold to dictate')
      : t('components.native-chat.composer.startDictation', 'Start dictation')
  const release = (id: number, canceled = false): void => {
    const held = press.current
    if (held?.id !== id) {
      return
    }
    press.current = null
    if (isHoldMode || canceled || performance.now() - held.time >= AUTO_HOLD_THRESHOLD_MS) {
      onHoldEnd()
    }
  }
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Button
          type="button"
          variant={isDictating ? 'secondary' : compact ? 'ghost-muted' : 'ghost'}
          size={compact ? 'icon-xs' : 'icon-sm'}
          aria-label={label}
          disabled={disabled}
          onClick={(event) => {
            if (!isHoldMode && (!auto || event.detail === 0)) {
              onToggle()
            }
          }}
          onPointerDown={(event) => {
            if (disabled || event.button !== 0 || !event.isPrimary) {
              return
            }
            // Keep the selection in the editor, including on the second tap.
            event.preventDefault()
            if (!isHoldMode && !auto) {
              return
            }
            if (!isDictating) {
              press.current = { id: event.pointerId, time: performance.now() }
              event.currentTarget.setPointerCapture(event.pointerId)
            }
            if (isHoldMode) {
              onHoldStart()
            } else {
              onToggle()
            }
          }}
          onPointerUp={(event) => release(event.pointerId)}
          onPointerCancel={(event) => release(event.pointerId, true)}
          onLostPointerCapture={(event) => release(event.pointerId, true)}
          className={compact ? 'pointer-coarse:size-8' : 'pointer-coarse:size-11'}
        >
          {isDictating ? (
            <Square className={compact ? 'size-3 fill-current' : 'size-3.5 fill-current'} />
          ) : (
            <Mic className={compact ? 'size-3.5' : 'size-4'} />
          )}
        </Button>
      </TooltipTrigger>
      <TooltipContent side="top" sideOffset={4}>
        {label}
        {shortcut ? ` · ${shortcut}` : ''}
      </TooltipContent>
    </Tooltip>
  )
}
