import { useSyncExternalStore } from 'react'
import { useTranslate } from '@/i18n/use-translate'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle
} from '@/components/ui/dialog'
import { hasRunningTaskChat } from './pool-chat-state'
import { hasRunningLiveChat } from './chat-site'
import { getRoanAuthState } from './roan-auth-state'

const listeners = new Set<() => void>()
let pending: ((confirmed: boolean) => void) | undefined

function subscribe(listener: () => void) {
  listeners.add(listener)
  return () => {
    listeners.delete(listener)
  }
}

function finish(confirmed: boolean) {
  const resolve = pending
  pending = undefined
  resolve?.(confirmed)
  for (const listener of listeners) listener()
}

export async function confirmSiteSwitch() {
  const owner = getRoanAuthState().status?.reviewOwner
  if (!owner || (!hasRunningLiveChat(owner) && !hasRunningTaskChat(owner))) return true
  if (pending) return false
  const result = await new Promise<boolean>((resolve) => {
    pending = resolve
    for (const listener of listeners) listener()
  })
  return result && getRoanAuthState().status?.reviewOwner === owner
}

export function RoanSiteSwitchPrompt() {
  const open = useSyncExternalStore(subscribe, () => !!pending)
  const t = useTranslate()
  if (!open) return null
  return (
    <Dialog
      open
      onOpenChange={(next) => {
        if (!next) finish(false)
      }}
    >
      <DialogContent showCloseButton={false} className="z-[100] max-w-md">
        <DialogHeader>
          <DialogTitle>
            {t('roan.chatSwitchTitle', 'Switch sites while a chat is running?')}
          </DialogTitle>
          <DialogDescription>
            {t(
              'roan.chatSwitchBody',
              'Switching may interrupt the current reply. Your history will be saved. Switch back to continue.'
            )}
          </DialogDescription>
        </DialogHeader>
        <DialogFooter>
          <Button variant="outline" onClick={() => finish(false)}>
            {t('roan.chatStay', 'Stay here')}
          </Button>
          <Button onClick={() => finish(true)}>
            {t('roan.chatSwitchConfirm', 'Switch anyway')}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
