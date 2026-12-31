import { useEffect, useState } from 'react'
import { toast } from 'sonner'
import { Button } from '@/components/ui/button'
import { useTranslate } from '@/i18n/use-translate'
import { openAppHttpLink } from '@/lib/browser/navigation/app-http-link-open'
import { roanAuthIsConnected, useRoanAuth } from '../roan/roan-auth-state'
import { roanUi } from '../roan/roan-ui-state'
import { schedulerOrigin } from '../../../../shared/roan/scheduler-url'

type Chat = { id: string; title: string; live?: boolean }

export function PhoneConversation() {
  const { status } = useRoanAuth()
  const t = useTranslate()
  const baseUrl = status && schedulerOrigin(status.baseUrl)
  const owner = status?.reviewOwner
  if (!baseUrl || !owner || !roanAuthIsConnected(status)) {
    return (
      <Button onClick={() => roanUi.openLogin()}>
        {t('phoneChat.signIn', 'Sign in to ROAN OS')}
      </Button>
    )
  }
  return <ConversationList key={owner} baseUrl={baseUrl} owner={owner} />
}

function ConversationList({ baseUrl, owner }: { baseUrl: string; owner: string }) {
  const t = useTranslate()
  const [tasks, setTasks] = useState<Chat[]>([])
  const [live, setLive] = useState<Chat[]>([])
  const [selected, setSelected] = useState('')
  const [qr, setQr] = useState<{ url: string; src: string }>()
  useEffect(() => {
    let closed = false
    void window.api.roan
      .listTasks({ limit: 50 })
      .then(({ tasks }) => {
        if (!closed) setTasks((tasks ?? []).map(({ id, title }) => ({ id, title: title || id })))
      })
      .catch(() => {})
    const refresh = async () => {
      const rows = await window.api.mobile.phoneChats(owner).catch(() => [])
      if (!closed) setLive(rows.map((row) => ({ ...row, live: true })))
    }
    void refresh()
    const timer = setInterval(refresh, 10000)
    return () => {
      closed = true
      clearInterval(timer)
    }
  }, [owner])
  const chats = [...live, ...tasks.filter((task) => !live.some((row) => row.id === task.id))]
  const id = chats.find((chat) => chat.id === selected)?.id ?? chats[0]?.id
  const url = id ? baseUrl + '/admin#feed/' + encodeURIComponent(id) : ''
  useEffect(() => {
    if (!url) return
    let closed = false
    void import('qrcode/lib/browser')
      .then(({ default: code }) => code.toDataURL(url, { margin: 4, width: 232 }))
      .then((src) => {
        if (!closed) setQr({ url, src })
      })
      .catch(() => {})
    return () => {
      closed = true
    }
  }, [url])
  return (
    <div className="space-y-4">
      <h2 className="text-lg font-semibold">{t('phoneChat.title', 'Continue on your phone')}</h2>
      {url ? (
        <>
          <p className="text-sm text-muted-foreground">
            {t(
              'phoneChat.guide',
              'Scan the code and sign in with the same account. Keep this computer online to send messages and answer requests in a live chat.'
            )}
          </p>
          <select
            value={id}
            onChange={(event) => setSelected(event.target.value)}
            className="w-full rounded-md border bg-background p-2 text-sm"
            aria-label={t('phoneChat.choose', 'Conversation')}
          >
            {chats.map((row) => (
              <option key={row.id} value={row.id}>
                {row.live ? t('phoneChat.live', 'Live chat') : t('phoneChat.view', 'View task')} ·{' '}
                {row.title}
              </option>
            ))}
          </select>
          {qr?.url === url && (
            <img
              className="mx-auto rounded-lg"
              src={qr.src}
              alt={t('phoneChat.open', 'Open conversation')}
            />
          )}
          <div className="break-all text-xs text-muted-foreground select-text">{url}</div>
          <div className="flex flex-wrap gap-2">
            <Button
              onClick={() =>
                void navigator.clipboard
                  .writeText(url)
                  .then(() => toast.success(t('phoneChat.copied', 'Link copied')))
              }
            >
              {t('phoneChat.copy', 'Copy link')}
            </Button>
            <Button variant="outline" onClick={(event) => openAppHttpLink(url, { event })}>
              {t('phoneChat.open', 'Open conversation')}
            </Button>
          </div>
        </>
      ) : (
        <p className="text-sm text-muted-foreground">
          {t('phoneChat.empty', 'Start a conversation on this computer first.')}
        </p>
      )}
    </div>
  )
}
