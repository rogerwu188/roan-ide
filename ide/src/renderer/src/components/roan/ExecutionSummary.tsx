import { useTranslate } from '@/i18n/use-translate'
import type { RoanAuthStatus } from '../../../../shared/roan/types'

type Props = {
  host: string
  mode: 'local' | 'ssh' | 'wsl' | 'pool'
  agent?: string
  status: RoanAuthStatus | null
  existing?: boolean
}

export function ExecutionSummary(props: Props): React.JSX.Element {
  const t = useTranslate()

  const { host, mode, agent, existing } = props
  const pooled = mode === 'pool'
  const account =
    mode === 'ssh'
      ? t('roan.remoteAccount', 'Remote account')
      : mode === 'wsl'
        ? t('roan.wslAccount', 'WSL account')
        : t('roan.localPersonalAccount', 'Local personal account')
  const pending = mode !== 'pool' && !agent
  const channel = pending
    ? t('roan.chooseAnExecutor', 'Choose an executor')
    : pooled
      ? t('roan.roanOS', 'ROAN OS')
      : account
  const quota = pending
    ? t('roan.pendingConfirmation', 'Pending confirmation')
    : pooled
      ? t('roan.roanOS244', 'ROAN OS')
      : account
  return (
    <div
      className="flex flex-wrap gap-x-3 gap-y-1 text-xs text-muted-foreground [overflow-wrap:anywhere]"
      aria-label={t('roan.executionDetails', 'Execution details')}
    >
      <span>
        {t('roan.host', 'Host ·')} {host}
      </span>
      <span>
        {t('roan.modelProvider', 'Model provider ·')} {channel}
      </span>
      <span>
        {t('roan.quotaChargedTo', 'Quota charged to ·')} {quota}
      </span>
      {existing && mode === 'local' && (
        <span>
          {t(
            'roan.currentSettingsExistingConnectionsMayStillUseThe',
            'Current settings. Existing connections may still use the previous account and quota.'
          )}
        </span>
      )}
    </div>
  )
}
