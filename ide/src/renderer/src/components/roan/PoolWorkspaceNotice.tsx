import { useState } from 'react'
import { useTranslate } from '@/i18n/use-translate'
import { Button } from '@/components/ui/button'
import type { PoolWorkspace } from './pool-workspace'
import { getRoanUiState } from './roan-ui-state'

export function PoolWorkspaceNotice({
  workspace,
  disabled
}: {
  workspace: PoolWorkspace
  disabled?: boolean
}) {
  const t = useTranslate()
  const [state, setState] = useState<'idle' | 'pushing' | 'pushed' | 'failed'>('idle')
  const { worktreeId, cwd, branch, remoteName, remoteUrl, detached } = workspace
  async function push() {
    if (!branch || !remoteUrl || !remoteName || detached || state === 'pushing') return
    setState('pushing')
    try {
      const { appStoreActions } = await import('@/store/actions')
      const info = await window.api.roan.repoInfo(cwd)
      if (
        !info.ok ||
        info.branch !== branch ||
        info.detached ||
        info.remoteName !== remoteName ||
        info.remoteUrl !== remoteUrl ||
        getRoanUiState().workspace !== workspace ||
        appStoreActions.getKnownWorktreeById(worktreeId, 'local')?.path !== cwd
      )
        throw Error()
      await appStoreActions.pushBranch(
        worktreeId,
        cwd,
        false,
        undefined,
        { remoteName, branchName: branch },
        { runtimeTarget: { kind: 'local' } }
      )
      setState('pushed')
    } catch {
      setState('failed')
    }
  }
  return (
    <div className="flex flex-wrap items-center gap-2 px-1 py-1 text-xs text-muted-foreground">
      <span>{t('roan.poolUnpushed', 'The compute pool cannot read unpushed local changes.')}</span>
      {branch && remoteName && remoteUrl && !detached && (
        <Button
          type="button"
          variant="outline"
          size="xs"
          disabled={disabled || state === 'pushing'}
          onClick={() => void push()}
        >
          {t('roan.pushThenContinue', 'Push current branch and continue')}
        </Button>
      )}
      <span className="break-all">
        {remoteName && remoteUrl && branch && !detached ? [remoteName, branch].join('/') : branch}
      </span>
      {state === 'pushed' && (
        <span role="status">
          {t('roan.poolBranchPushed', 'Branch pushed. Review your message and send it.')}
        </span>
      )}
      {state === 'failed' && (
        <span role="alert" className="text-destructive">
          {t(
            'roan.poolPushFailed',
            'Couldn’t push. Check the remote and branch. Your draft is saved.'
          )}
        </span>
      )}
    </div>
  )
}
