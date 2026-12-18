import React, { useCallback, useEffect, useState } from 'react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Switch } from '@/components/ui/switch'
import type { RoanAuthStatus, RoanSettings } from '../../../../shared/roan/types'
import { roanUi } from './roan-ui-state'

/** ROAN 设置：账号（钥匙串里的个人密钥）、调度中心地址、隐藏项开关（默认全关）。 */
export function RoanSettingsPanel({
  auth,
  onAuth
}: {
  auth: RoanAuthStatus | null
  onAuth: (status: RoanAuthStatus) => void
}): React.JSX.Element {
  const [settings, setSettings] = useState<RoanSettings | null>(null)
  const [baseUrl, setBaseUrl] = useState('')
  const [saving, setSaving] = useState(false)
  const [message, setMessage] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    let alive = true
    void window.api.roan.getSettings().then((s) => {
      if (alive) {
        setSettings(s)
        setBaseUrl(s.baseUrl)
      }
    })
    return () => {
      alive = false
    }
  }, [])

  const patch = useCallback(async (p: Partial<RoanSettings>) => {
    setError(null)
    try {
      const next = await window.api.roan.updateSettings(p)
      setSettings(next)
      setBaseUrl(next.baseUrl)
      setMessage('已保存')
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    }
  }, [])

  const saveBaseUrl = useCallback(async () => {
    const trimmed = baseUrl.trim()
    if (!trimmed) return
    setSaving(true)
    try {
      await patch({ baseUrl: trimmed })
    } finally {
      setSaving(false)
    }
  }, [baseUrl, patch])

  const logout = useCallback(async () => {
    await window.api.roan.logout()
    const status = await window.api.roan.getAuthStatus()
    onAuth(status)
  }, [onAuth])

  return (
    <div className="mx-auto flex min-h-0 w-full max-w-2xl flex-1 flex-col gap-5 overflow-auto py-1">
      <section className="space-y-2 rounded-lg border border-border p-4">
        <h3 className="text-xs font-semibold text-foreground">登录</h3>
        {auth?.configured ? (
          <>
            <div className="grid grid-cols-1 gap-1 text-xs text-muted-foreground sm:grid-cols-2">
              <div>
                身份：<span className="text-foreground">{auth.me?.name || '未知'}</span>
                {auth.me?.role_label ? `（${auth.me.role_label}）` : ''}
              </div>
              <div>
                密钥：<span className="font-mono text-foreground">{auth.keyPrefix || '—'}</span>
                <span className="ml-1">来源：{auth.source === 'env' ? 'ROAN_TEST_KEY' : '系统钥匙串'}</span>
              </div>
              <div className="sm:col-span-2">
                调度中心：<span className="font-mono text-foreground">{auth.baseUrl}</span>
              </div>
            </div>
            {auth.errorMsg ? (
              <div className="text-xs text-destructive">
                密钥校验失败：{auth.errorMsg}
              </div>
            ) : null}
            <div className="flex gap-2 pt-1">
              <Button type="button" size="xs" variant="outline" onClick={() => roanUi.openLogin()}>
                更换密钥
              </Button>
              <Button type="button" size="xs" variant="ghost" onClick={() => void logout()}>
                退出登录
              </Button>
            </div>
          </>
        ) : (
          <div className="space-y-2">
            <div className="text-xs text-muted-foreground">尚未登录调度中心。</div>
            <Button type="button" size="xs" onClick={() => roanUi.openLogin()}>
              登录
            </Button>
          </div>
        )}
      </section>

      <section className="space-y-2 rounded-lg border border-border p-4">
        <h3 className="text-xs font-semibold text-foreground">调度中心地址</h3>
        <div className="flex gap-2">
          <Input
            value={baseUrl}
            onChange={(e) => setBaseUrl(e.target.value)}
            placeholder="https://agents.roan.life"
          />
          <Button type="button" size="sm" disabled={saving} onClick={() => void saveBaseUrl()}>
            保存
          </Button>
        </div>
        <div className="text-[11px] text-muted-foreground">
          默认 https://agents.roan.life（可用环境变量 ROAN_SCHEDULER_URL 覆盖）。
        </div>
      </section>

      <section className="space-y-3 rounded-lg border border-border p-4">
        <h3 className="text-xs font-semibold text-foreground">高级：本机执行</h3>
        <div className="flex items-start justify-between gap-4">
          <div>
            <div className="text-xs text-foreground">本机执行（高级）</div>
            <div className="text-[11px] text-muted-foreground">
              默认关闭。开启后才允许在本地工作区执行 AI 代理；ROAN 派单永远走算力池。
            </div>
          </div>
          <Switch
            checked={settings?.localExecutionEnabled === true}
            onCheckedChange={(checked) => void patch({ localExecutionEnabled: checked })}
          />
        </div>
        <div className="flex items-start justify-between gap-4">
          <div>
            <div className="text-xs text-foreground">插件市场</div>
            <div className="text-[11px] text-muted-foreground">默认关闭。</div>
          </div>
          <Switch
            checked={settings?.pluginMarketplaceEnabled === true}
            onCheckedChange={(checked) => void patch({ pluginMarketplaceEnabled: checked })}
          />
        </div>
        <div className="flex items-start justify-between gap-4">
          <div>
            <div className="text-xs text-foreground">自动更新</div>
            <div className="text-[11px] text-muted-foreground">默认关闭；开启后只从 ide.roan.life 检查更新。</div>
          </div>
          <Switch
            checked={settings?.autoUpdateEnabled === true}
            onCheckedChange={(checked) => void patch({ autoUpdateEnabled: checked })}
          />
        </div>
      </section>

      {message ? <div className="text-xs text-muted-foreground">{message}</div> : null}
      {error ? <div className="text-xs text-destructive">{error}</div> : null}
    </div>
  )
}
