import { useEffect, useState } from 'react'
import { ExternalLink } from 'lucide-react'
import { toast } from 'sonner'
import { Button } from '@/components/ui/button'
import { useTranslate, type Translate } from '@/i18n/use-translate'
import { openAppHttpLink } from '@/lib/browser/navigation/app-http-link-open'
import { useRoanAuth, roanAuthIsConnected } from '@/components/roan/roan-auth-state'
import { schedulerOrigin } from '../../../../../../shared/roan/scheduler-url'
import type { RoanProjectOption } from '../../../../../../shared/roan/types'

export async function openCloudConsoleHome(t: Translate, _fallbackOrigin?: string): Promise<void> {
  const result = await window.api.roanProfiles
    .openCloudConsole({ section: 'home' })
    .catch(() => null)
  if (result?.status !== 'opened') {
    toast.error(t('settings.cloudConsole.openFailed', 'Couldn’t open the browser. Try again.'))
  }
}

export function RoanConsoleRow(): React.JSX.Element | null {
  const t = useTranslate()
  const { status } = useRoanAuth()
  const origin = status && roanAuthIsConnected(status) && schedulerOrigin(status.baseUrl)
  const [projects, setProjects] = useState<RoanProjectOption[]>([])
  useEffect(() => {
    if (!origin) return
    let closed = false
    void window.api.roan
      .listProjects()
      .then((result) => {
        if (!closed) setProjects(result.projects ?? [])
      })
      .catch(() => {})
    return () => {
      closed = true
    }
  }, [origin, status?.reviewOwner])
  if (!origin) return null
  const open = (hash: string) =>
    openAppHttpLink(origin + '/admin' + hash, { destination: 'system' })
  const destinations = [
    ['#connect', t('sitePages.account', 'Account and devices')],
    ['#settings', t('sitePages.org', 'Organization settings')],
    ['#members', t('sitePages.members', 'Members and permissions')],
    ['', t('sitePages.home', 'Console')],
    ['#usage', t('sitePages.usage', 'Usage')],
    ['#workbench', t('sitePages.pool', 'Compute resources')]
  ] as const

  return (
    <div className="space-y-4 border-t pt-4">
      <div className="grid gap-2 sm:grid-cols-2">
        {destinations.map(([hash, title]) => (
          <Button
            key={hash}
            variant="outline"
            className="justify-between"
            onClick={() => open(hash)}
          >
            {title}
            <ExternalLink className="size-3.5" />
          </Button>
        ))}
      </div>
      {projects.length > 0 && (
        <div className="space-y-1">
          <h3 className="text-sm font-medium">{t('sitePages.projects', 'Manage projects')}</h3>
          {projects.map(
            ({ name, display_name }) =>
              name && (
                <Button
                  key={name}
                  className="flex w-full justify-between"
                  variant="ghost"
                  onClick={() => open('#project=' + encodeURIComponent(name))}
                >
                  <span className="truncate">{display_name || name}</span>
                  <ExternalLink className="size-3.5" />
                </Button>
              )
          )}
        </div>
      )}
      <p className="text-xs text-muted-foreground">
        {t('sitePages.help', 'To delete your account, contact your site administrator.')}
      </p>
    </div>
  )
}
