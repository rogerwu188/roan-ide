import type { Translate } from '@/i18n/use-translate'
import { getManagedAccountPrimaryLabel } from '../../../../../shared/agent-accounts/managed-account-display-names'
import { getObservedAccountUsage } from '../../../../../shared/agent-usage/rate-limits/account-usage-observations'
import {
  getProviderAccountRuntime,
  providerAccountIsActiveInView
} from '../../provider-accounts/provider-account-visibility'
import type { AccountsPaneSectionModel } from './accounts-pane-types'
import { ROAN_POOL_NAME } from './roan/roan-pool-accounts'

export function managedProviderSummary(
  model: AccountsPaneSectionModel,
  provider: 'codex' | 'claude',
  t: Translate
) {
  const codex = provider === 'codex'
  const rows = codex ? model.visibleCodexAccounts : model.visibleClaudeAccounts
  const poolActive = model.roanPool?.[provider]
  const pool = model.roanPool
  const poolLabel = pool?.failed
    ? '账户选择读取失败'
    : pool?.loading
      ? '正在读取账户…'
      : poolActive
        ? pool?.custom[provider]
          ? '算力池 · 自定义命令受阻'
          : pool?.connected
            ? ROAN_POOL_NAME + ' · auto'
            : '算力池 · 待登录'
        : undefined
  const selected = rows.filter((account) =>
    providerAccountIsActiveInView(
      account,
      codex ? model.codexAccounts : model.claudeAccounts,
      model.accountRuntime,
      model.accountVisibilityOptions
    )
  )
  const current = selected[0]
  const loaded = codex ? model.codexAccountsLoaded !== false : model.claudeAccountsLoaded !== false
  const systemActive = loaded && (codex ? model.systemCodexActive : model.systemClaudeActive)
  const usage = codex ? model.codexAccountUsage : model.claudeAccountUsage
  const runtime = model.accountRuntime
  const systemUsage = getObservedAccountUsage(usage, {
    accountId: null,
    runtime: runtime.runtime,
    wslDistro: runtime.wslDistro ?? null
  })
  const warning = codex
    ? model.activeCodexAuthWarning
    : current && 'needsSignIn' in current && current.needsSignIn
  return {
    loaded,
    count: loaded ? rows.length + Number(!!model.roanPool) : undefined,
    current: poolLabel
      ? poolLabel
      : selected.length > 1
        ? t('accounts.directory.multiple', '{{value0}} active', { value0: selected.length })
        : current
          ? getManagedAccountPrimaryLabel(current)
          : systemActive
            ? t('auto.components.settings.AccountsPane.f2a265f8c7', 'System default')
            : undefined,
    limits:
      poolLabel || selected.length > 1 || warning
        ? null
        : current
          ? getObservedAccountUsage(usage, {
              accountId: current.id,
              ...getProviderAccountRuntime(current)
            })
          : systemActive
            ? systemUsage
            : null,
    systemUsage,
    systemActive
  }
}
