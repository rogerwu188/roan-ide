import { useEffect } from 'react'
import { toast } from 'sonner'
import { useTranslate } from '@/i18n/use-translate'
import { isMainWindow } from '@/lib/workspace/ownership/window-ownership-identity'
import { markKey, useMarks, readMarks, changeMark } from './dispositions'

export function ConversationReminders({ owner }: { owner?: string }): null {
  const t = useTranslate()
  const key = markKey(owner)
  const marks = useMarks(key)
  const next = Math.min(...Object.values(marks).map((m) => m.wake ?? Infinity))
  useEffect(() => {
    if (!Number.isFinite(next) || !isMainWindow()) {
      return
    }
    let timer: number
    function arm() {
      window.clearTimeout(timer)
      const delay = next - Date.now()
      if (delay > 0) {
        timer = window.setTimeout(arm, Math.min(delay, 2147483647))
        return
      }
      for (const [id, m] of Object.entries(readMarks(key))) {
        if (m.wake === null || m.wake > Date.now()) {
          continue
        }
        changeMark(key, id)
        toast(t('activityChats.wake', 'You have a conversation to revisit.'), {
          action: {
            label: t('activityChats.chats', 'Conversations'),
            onClick: () =>
              window.dispatchEvent(new CustomEvent('roan:show-conversations', { detail: id }))
          }
        })
      }
    }
    arm()
    window.addEventListener('focus', arm)
    return () => {
      window.clearTimeout(timer)
      window.removeEventListener('focus', arm)
    }
  }, [key, next, t])
  return null
}
