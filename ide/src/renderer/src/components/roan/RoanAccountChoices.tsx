import { confirmSiteSwitch } from './RoanSiteSwitchPrompt'
import React, { useState } from 'react'
import { toast } from 'sonner'
import { useTranslate } from '@/i18n/use-translate'
import { Button } from '@/components/ui/button'
import { DropdownMenuItem } from '@/components/ui/dropdown-menu'
import { roanSiteLabel, useRoanAuth } from './roan-auth-state'

export function RoanAccountChoices({
  inline = false
}: {
  inline?: boolean
}): React.JSX.Element | null {
  const { status } = useRoanAuth()
  const t = useTranslate()
  const [busy, setBusy] = useState(false)
  const accounts = status?.accounts?.filter((account) => account.owner !== status.reviewOwner)
  if (!accounts?.length) {
    return null
  }

  async function select(owner: string): Promise<void> {
    if (!(await confirmSiteSwitch())) return
    setBusy(true)
    const result = await window.api.roan.switchAccount(owner).catch(() => ({ ok: false }))
    setBusy(false)
    if (!result.ok) {
      toast.error(
        t('roan.siteSwitchFailed', 'Unable to switch. Check your connection or sign in again.')
      )
    }
  }

  return (
    <>
      <div className="px-1.5 py-1 text-xs text-muted-foreground">
        {t('roan.switchSite', 'Switch site or account')}
      </div>
      {accounts.map((account) => {
        const content = (
          <span className="flex min-w-0 flex-col text-left">
            <span className="truncate">{roanSiteLabel(account, t)}</span>
            <span className="truncate text-xs text-muted-foreground">{account.email}</span>
          </span>
        )
        return inline ? (
          <Button
            type="button"
            variant="outline"
            className="h-auto w-full justify-start"
            key={account.owner}
            disabled={busy}
            onClick={() => void select(account.owner)}
          >
            {content}
          </Button>
        ) : (
          <DropdownMenuItem
            key={account.owner}
            disabled={busy}
            data-testid="roan-account-switch-server"
            onSelect={() => void select(account.owner)}
          >
            {content}
          </DropdownMenuItem>
        )
      })}
    </>
  )
}
