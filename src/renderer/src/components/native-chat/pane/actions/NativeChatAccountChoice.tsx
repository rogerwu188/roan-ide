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
  target,
  close,
  menu = false
}: {
  provider: string
  target: RuntimeClientTarget
  close: () => void
  menu?: boolean
}) {
  const distro = useAppStoreKey('runtimeEnvironments', (hosts) =>
    wslHostDistroForTarget(target, hosts)
  )
  if (isWebClientLocation() || (provider !== 'claude' && provider !== 'codex')) {
    return null
  }
  const name = provider === 'claude' ? 'Claude' : 'Codex'
  const scope = distro ? 'WSL' : target.kind === 'environment' ? '远端' : '本机'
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
  const label = `选择${scope} ${name} 账户`
  if (menu) {
    return (
      <DropdownMenuItem onSelect={choose}>
        <UsersRound />
        <span className="min-w-0 whitespace-normal">{label} · 下次启动</span>
      </DropdownMenuItem>
    )
  }
  return (
    <div className="flex flex-wrap items-center gap-2 border-b border-sidebar-border px-3 py-2">
      <Button variant="outline" size="toolbar" onClick={choose}>
        {label}
      </Button>
      <span className="min-w-0 flex-1 basis-40 text-xs text-muted-foreground">
        {scope === '本机'
          ? '用量来自原生账户，不能据此判断池模型。'
          : '使用工作区所在环境的账户，不注入本机池凭据。'}
        切换后请新建聊天。
      </span>
    </div>
  )
}
