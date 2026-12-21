import { useEffect, useState } from 'react'
import { Server } from 'lucide-react'
import { toast } from 'sonner'
import { isWebClientLocation } from '@/app-shell/platform/web-client-location'
import { roanAuthHost, roanAuthIsConnected, useRoanAuth } from '@/components/roan/roan-auth-state'
import { useRoanProjects } from '@/components/roan/roan-project-state'
import { roanUi } from '@/components/roan/roan-ui-state'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import type { RoanSettings } from '../../../../../../shared/roan/types'
import { SettingsGroup } from '../../section-layout/SettingsGroup'
import { poolSelected, type PoolProvider as Provider } from '../../../../../../shared/roan/pool-selection'
import { openAgentSettingsAction } from '../../navigation/open-agent-settings'
import {
  poolSelectionChanged,
  savePoolSelection
} from '@/runtime/provider-accounts/observations/desktop-pool-selection'
import { AccountCard } from '../account-card'

export const ROAN_POOL_NAME = 'ROAN 算力池'

export function useRoanPoolAccounts(
  local: boolean,
  commands: Partial<Record<Provider, string>>
) {
  const { loading, status } = useRoanAuth()
  const { current } = useRoanProjects()
  const available =
    local && typeof window !== 'undefined' && !isWebClientLocation() && Boolean(window.api?.roan)
  const connected = roanAuthIsConnected(status)
  const server = status?.baseUrl
  const identity = status?.me?.email || status?.me?.name
  const [settings, setSettings] = useState<RoanSettings | null>()
  const [saving, setSaving] = useState<Provider | null>(null)
  const [revision, retry] = useState(0)

  useEffect(() => {
    setSettings(undefined)
    if (!available) {
      return
    }
    const refresh = () => retry((value) => value + 1)
    window.addEventListener(poolSelectionChanged, refresh)
    let current = true
    void window.api.roan.getSettings().then(
      (next) => {
        if (current) {
          setSettings(next)
        }
      },
      () => {
        if (current) {
          setSettings(null)
        }
      }
    )
    return () => {
      window.removeEventListener(poolSelectionChanged, refresh)
      current = false
    }
  }, [available, connected, server, identity, revision])

  if (!available) {
    return undefined
  }
  const reading = settings === undefined
  const failed = settings === null
  const setEnabled = async (provider: Provider, enabled: boolean): Promise<void> => {
    setSaving(provider)
    try {
      setSettings(await savePoolSelection(provider, enabled))
    } catch {
      toast.error('未能保存算力池账户选择，请重试。')
    } finally {
      setSaving(null)
    }
  }
  const custom = {
    claude: Boolean(commands?.claude?.trim()),
    codex: Boolean(commands?.codex?.trim())
  }
  return {
    connected,
    custom,
    authLoading: loading,
    host: roanAuthHost(server),
    latencyKey: JSON.stringify([server, identity, current, settings?.lastProject]),
    loading: reading,
    failed,
    selectionLocked: reading || failed || !!saving,
    retry: () => retry((value) => value + 1),
    claude: settings ? poolSelected(settings, 'claude') : false,
    codex: settings ? poolSelected(settings, 'codex') : false,
    saving,
    setEnabled
  }
}

export type RoanPoolAccounts = NonNullable<ReturnType<typeof useRoanPoolAccounts>>

export function RoanPoolOverview({ pool }: { pool: RoanPoolAccounts }) {
  return (
    <SettingsGroup id="accounts-roan-pool">
      <div className="flex flex-wrap items-center gap-3 py-4">
        <Server className="size-5 shrink-0 text-muted-foreground" aria-hidden />
        <div className="min-w-0 flex-1 basis-56 space-y-1">
          <h3 className="font-semibold text-settings-heading">{ROAN_POOL_NAME} · 本机原生聊天</h3>
          <p className="text-settings-detail text-muted-foreground [overflow-wrap:anywhere]">
            {pool.host} · Claude 和 Codex 分开选择。未选池时用系统默认或已有账户。
          </p>
          <p className="text-settings-detail text-muted-foreground">
            选池后由调度中心自动选模型（auto），聊天里的模型选择不生效。切换后请新建聊天，已有连接可能沿用原账户。
          </p>
          <p className="text-settings-detail text-muted-foreground">
            SSH 用远端账户，WSL 用发行版账户。终端 CLI 使用原有登录或配置，不自动注入池凭据。
          </p>
        </div>
        {pool.loading ? (
          <span className="text-xs text-muted-foreground">正在读取账户…</span>
        ) : pool.failed ? (
          <Button variant="outline" size="toolbar" onClick={pool.retry}>
            读取失败，重试
          </Button>
        ) : pool.authLoading ? (
          <span className="text-xs text-muted-foreground">正在确认登录…</span>
        ) : pool.connected ? (
          <Badge variant="success">已登录</Badge>
        ) : (
          <Button size="toolbar" onClick={() => roanUi.openLogin()}>
            网页授权登录
          </Button>
        )}
      </div>
    </SettingsGroup>
  )
}

function PoolLatency({ provider }: { provider: Provider }) {
  const [pending, setPending] = useState(false)
  const [result, setResult] = useState<string>()
  const measure = async () => {
    setPending(true)
    setResult(undefined)
    try {
      const response = await window.api.roan.measurePoolLatency(provider)
      setResult(
        response.ok && typeof response.firstTextMs === 'number'
          ? `首字延迟 ${response.firstTextMs} ms`
          : response.errorMsg || '未收到首字，请重试。'
      )
    } catch {
      setResult('测试失败，请检查调度中心连接。')
    }
    setPending(false)
  }
  return (
    <div className="flex flex-wrap items-center gap-2">
      <span role="status" className="text-xs text-muted-foreground tabular-nums">
        {result ?? (pending ? '等待首字…' : '测试将创建一条调度任务')}
      </span>
      <Button variant="outline" size="toolbar" disabled={pending} onClick={() => void measure()}>
        测试首字延迟
      </Button>
    </div>
  )
}

export function RoanPoolAccount({
  pool,
  provider,
  busy
}: {
  pool: RoanPoolAccounts
  provider: Provider
  busy: boolean
}) {
  const selected = pool[provider]
  const custom = pool.custom[provider]
  const active = selected && !custom && pool.connected
  const name = provider === 'claude' ? 'Claude' : 'Codex'
  return (
    <AccountCard
      label={`${name} · ${ROAN_POOL_NAME}`}
      title={ROAN_POOL_NAME}
      detail={`${pool.host} · 模型 auto`}
      active={active}
      selecting={pool.saving === provider}
      selectDisabled={busy || pool.selectionLocked || !pool.connected || custom || pool.authLoading}
      onSelect={selected ? undefined : () => void pool.setEnabled(provider, true)}
      stackActions
      actions={
        <div className="flex min-w-0 flex-wrap items-center gap-2 text-xs text-muted-foreground">
          {custom && (
            <>
              <span className="[overflow-wrap:anywhere]">
                {selected && '已选池，启动受阻。'}自定义命令不注入池凭据。请在智能体 → {name} 重置命令，或选本地账户。
              </span>
              <Button
                variant="outline"
                size="toolbar"
                onClick={openAgentSettingsAction({ kind: 'local' }).onClick}
              >
                打开智能体设置
              </Button>
            </>
          )}
          {selected && !pool.connected && <span>已选池，请确认登录或切回本地。</span>}
          {selected && (
            <Button
              variant="outline"
              size="toolbar"
              disabled={busy || pool.selectionLocked}
              onClick={() => void pool.setEnabled(provider, false)}
            >
              切回本地账户
            </Button>
          )}
          {selected && pool.connected && (
            <PoolLatency key={`${provider}:${pool.latencyKey}`} provider={provider} />
          )}
        </div>
      }
    />
  )
}
