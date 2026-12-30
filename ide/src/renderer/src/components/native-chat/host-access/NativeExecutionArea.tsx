import { useTranslate } from '@/i18n/use-translate'
import { registerNativePoolAction } from './native-pool-action'
import { useLayoutEffect, useState, type ComponentProps, type ReactNode } from 'react'
import { toast } from 'sonner'
import type { NativeChatMessage } from '../../../../../shared/native-chat/native-chat-types'
import {
  getRoanAuthState,
  useRoanAuth,
  roanAuthIsConnected
} from '@/components/roan/roan-auth-state'
import { roanUi } from '@/components/roan/roan-ui-state'
import { ExecutionSummary } from '@/components/roan/ExecutionSummary'
import { Button } from '@/components/ui/button'
import { useBotHostLabel } from '@/components/bots/use-bot-host-label'
import { useAppStoreFieldsWhen } from '@/store/use-app-store-keys'
import { workspaceOwnerKeys } from '@/lib/workspace/ownership/worktree-runtime-owner-state'
import { getResolvedExecutionHostIdForWorktree } from '@/lib/workspace/ownership/resolved-worktree-execution-host'
import { canRunRoanNative } from '../../../../../shared/roan/execution-policy'
import type { ExecutionHostId } from '../../../../../shared/execution-host/execution-host'
import { parseWslUncPath } from '../../../../../shared/file-access/wsl-paths'

export type NativeExecutionInfo = {
  agent: string
  scope?: string
  messages?: readonly NativeChatMessage[]
  accountBlocked?: boolean
  hostId?: ExecutionHostId | null
  hostLabel?: string | null
  wslDistro?: string | null
  worktreePath?: string
  worktreeId?: string
  terminal?: boolean
  terminalChoice?: boolean
  onSwitchToTerminal?: () => void
}

export function NativeExecutionArea({
  execution,
  active = true,
  children
}: {
  execution: NativeExecutionInfo
  active?: boolean
  children: ReactNode
}): React.JSX.Element {
  const t = useTranslate()

  const { status, loading } = useRoanAuth()
  const { agent, hostLabel, onSwitchToTerminal, worktreeId } = execution
  const [copying, setCopying] = useState(false)
  const owner = useAppStoreFieldsWhen(
    !execution.hostId && !!worktreeId,
    workspaceOwnerKeys,
    (state) => (worktreeId ? getResolvedExecutionHostIdForWorktree(state, worktreeId) : null),
    null
  )
  const hostId = execution.hostId ?? owner
  const label = useBotHostLabel(hostId ?? 'local')
  const connected = roanAuthIsConnected(status)
  async function openPool() {
    if (!connected) {
      roanUi.openLogin()
      return
    }
    if (copying) return
    setCopying(true)
    const before = getRoanAuthState().status
    try {
      const { poolHandoff } = await import('./pool-handoff')
      const entry = await poolHandoff({ ...execution, hostId })
      if (!before?.reviewOwner || getRoanAuthState().status?.reviewOwner !== before.reviewOwner)
        throw Error()
      roanUi.openPool(entry)
    } catch {
      toast.error(
        t(
          'roan.poolTransferFailed',
          'Couldn’t copy the conversation. Check the attachments and try again. The original draft is unchanged.'
        )
      )
    } finally {
      setCopying(false)
    }
  }
  useLayoutEffect(() => {
    if (active && execution.scope && connected)
      return registerNativePoolAction(execution.scope, openPool)
    return undefined
  })
  const poolAction = (
    <Button
      size="xs"
      type="button"
      variant={execution.accountBlocked ? 'default' : 'outline'}
      disabled={copying}
      onClick={() => void openPool()}
    >
      {!connected
        ? t('roan.signInToROANOS', 'Sign in to ROAN OS')
        : execution.scope || execution.accountBlocked
          ? t('roan.continueInPool', 'Continue with the compute pool')
          : t('roan.usePool', 'Use compute pool')}
    </Button>
  )
  if (!canRunRoanNative(status)) {
    return (
      <div className="flex shrink-0 flex-wrap items-center justify-center gap-2 border-t border-border p-3 text-xs text-muted-foreground">
        {loading ? (
          t('roan.checkingExecutionPermissions', 'Checking execution permissions…')
        ) : (
          <>
            {poolAction}
            {onSwitchToTerminal && (
              <Button size="xs" variant="outline" onClick={onSwitchToTerminal}>
                {t('roan.backToTerminal', 'Back to terminal')}
              </Button>
            )}
          </>
        )}
      </div>
    )
  }
  const distro = execution.wslDistro ?? parseWslUncPath(execution.worktreePath ?? '')?.distro
  const host = distro
    ? `WSL · ${distro}`
    : hostLabel ||
      label ||
      (hostId === 'local'
        ? t('roan.local', 'Local')
        : t('roan.pendingConfirmation', 'Pending confirmation'))
  return (
    <>
      <NativeExecutionBanner
        mode={distro ? 'wsl' : hostId === 'local' ? 'local' : 'ssh'}
        host={host}
        agent={hostId ? agent : undefined}
        status={status}
        action={poolAction}
      />
      {children}
    </>
  )
}

export function NativeExecutionBanner({
  action,
  ...summary
}: ComponentProps<typeof ExecutionSummary> & { action?: ReactNode }): React.JSX.Element {
  return (
    <div className="mx-auto flex w-full max-w-(--chat-content-max-width) shrink-0 flex-wrap items-center justify-between gap-2 px-3 py-2">
      <ExecutionSummary {...summary} />
      {action}
    </div>
  )
}
