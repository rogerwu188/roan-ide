import { useTranslate } from '@/i18n/use-translate'
import { openPoolFromAccount } from '../../host-access/native-pool-action'
import { UsersRound } from 'lucide-react'
import { isWebClientLocation } from '@/app-shell/platform/web-client-location'
import { Button } from '@/components/ui/button'
import { DropdownMenuItem } from '@/components/ui/dropdown-menu'
import { appStoreActions } from '@/store/actions'
import { useAppStoreKey } from '@/store/use-app-store-keys'
import { wslHostDistroForTarget } from '@/runtime/provider-accounts/ownership/wsl-host-account-owner'
import type { RuntimeClientTarget } from '../../../../../../shared/remote-runtime/host-catalog/runtime-client-target'

export function NativeChatAccountChoice({
  provider,
  draftScope,
  target,
  close,
  menu = false
}: {
  provider: string
  draftScope?: string
  target: RuntimeClientTarget
  close: () => void
  menu?: boolean
}) {
  const t = useTranslate()

  const distro = useAppStoreKey('runtimeEnvironments', (hosts) =>
    wslHostDistroForTarget(target, hosts)
  )
  if (isWebClientLocation()) {
    return null
  }
  if (!menu && draftScope) {
    return (
      <div className="flex flex-wrap items-center gap-2 border-b border-sidebar-border px-3 py-2">
        <span className="min-w-0 flex-1 basis-40 text-xs text-muted-foreground">
          {t(
            'roan.poolQuotaHint',
            'Out of personal quota? Continue this conversation in the ROAN compute pool.'
          )}
        </span>
        <Button
          size="toolbar"
          onClick={() => {
            openPoolFromAccount(draftScope)
            close()
          }}
        >
          {t('roan.continueInPool', 'Continue with the compute pool')}
        </Button>
      </div>
    )
  }
  if (!menu || (provider !== 'claude' && provider !== 'codex')) {
    return null
  }
  const name = provider === 'claude' ? 'Claude' : 'Codex'
  const scope = distro
    ? 'WSL'
    : target.kind === 'environment'
      ? t('roan.remote', 'Remote')
      : t('roan.local', 'Local')
  const choose = () => {
    close()
    appStoreActions.openSettingsTarget({
      pane: 'accounts',
      repoId: null,
      sectionId: `accounts-${provider}`,
      hostScope: target,
      intent: 'native-accounts'
    })
    appStoreActions.openSettingsPage()
  }
  const label = t('roan.chooseAccount', 'Choose {{value0}} {{value1}} account', {
    value0: scope,
    value1: name
  })
  return (
    <DropdownMenuItem onSelect={choose}>
      <UsersRound />
      <span className="min-w-0 whitespace-normal">
        {label} {t('roan.nextLaunch', '· Next launch')}
      </span>
    </DropdownMenuItem>
  )
}
