import React, { useEffect } from 'react'
import { cn } from '@/lib/class-names'
import { roanUi } from '@/components/roan/roan-ui-state'
import {
  initRoanAuth,
  refreshRoanAuth,
  roanIdentityLabel,
  roanAuthIsConnected,
  useRoanAuth
} from '@/components/roan/roan-auth-state'

/** 底部状态栏常显 ROAN 调度中心连接状态：身份与服务器 / 未连接。 */
export function RoanStatusSegment(): React.JSX.Element | null {
  const auth = useRoanAuth()

  useEffect(() => {
    initRoanAuth()
    const timer = window.setInterval(() => {
      void refreshRoanAuth()
    }, 30_000)
    return () => window.clearInterval(timer)
  }, [])

  if (typeof window === 'undefined' || !window.api?.roan) {
    return null
  }
  const status = auth.status
  const connected = roanAuthIsConnected(status)
  const label = connected && status ? roanIdentityLabel(status) : '未连接'
  return (
    <button
      type="button"
      data-testid="roan-status"
      data-connected={connected ? 'true' : 'false'}
      title={connected ? label : 'ROAN 调度中心未连接，点击登录'}
      onClick={() => {
        if (connected) {
          roanUi.openPanel('tasks')
        } else {
          roanUi.openLogin()
        }
      }}
      className="inline-flex min-w-0 cursor-pointer items-center gap-1.5 rounded px-1 text-xs text-muted-foreground transition-colors hover:bg-accent hover:text-foreground"
    >
      <span
        className={cn(
          'size-1.5 shrink-0 rounded-full',
          connected ? 'bg-emerald-500' : 'bg-muted-foreground/50'
        )}
      />
      <span className="truncate">{label}</span>
    </button>
  )
}
