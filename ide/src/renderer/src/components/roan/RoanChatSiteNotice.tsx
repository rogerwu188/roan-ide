import { useTranslate } from '@/i18n/use-translate'
import { otherSiteText } from './chat-site'
import { MessagesSquare } from 'lucide-react'

export function RoanChatSiteNotice({ site }: { site: string }) {
  const t = useTranslate()
  return (
    <div
      role="status"
      className="flex h-full w-full flex-col items-center justify-center gap-3 p-6 text-center text-sm text-muted-foreground"
    >
      <MessagesSquare className="size-6" aria-hidden="true" />
      {otherSiteText(site, t)}
    </div>
  )
}
