import React from 'react'
import type { RoanAuthStatus } from '../../../../shared/roan/types'
import { RoanLoginPanel } from './RoanLoginPanel'
import { applyRoanAuthStatus } from './roan-auth-state'

/** 启动登录门：未登录时占据整个窗口，不进入上游界面。 */
export function RoanLoginGate({
  auth,
  notice
}: {
  auth: RoanAuthStatus | null
  notice?: string | null
}): React.JSX.Element {
  return (
    <div
      className="flex min-h-screen w-full flex-col items-center justify-center gap-6 bg-background p-6 text-foreground"
      data-testid="roan-login-gate"
    >
      <div className="flex flex-col items-center gap-2">
        <div className="flex size-12 items-center justify-center rounded-xl bg-primary font-mono text-sm font-bold text-primary-foreground shadow-sm">
          &gt;_
        </div>
        <div className="text-lg font-semibold tracking-tight">ROAN IDE</div>
        <div className="text-xs text-muted-foreground">连接 ROAN 调度中心后开始使用</div>
      </div>
      {notice ? (
        <div
          className="w-full max-w-md rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive"
          role="alert"
          data-testid="roan-login-notice"
        >
          {notice}
        </div>
      ) : null}
      <RoanLoginPanel auth={auth} autoFocus onAuth={(status) => applyRoanAuthStatus(status)} />
      <div className="text-[11px] text-muted-foreground">
        调度中心默认 https://agents.roan.life
      </div>
    </div>
  )
}

export function RoanBootScreen(): React.JSX.Element {
  return (
    <div
      className="flex min-h-screen w-full flex-col items-center justify-center gap-3 bg-background text-foreground"
      data-testid="roan-boot"
    >
      <div className="flex size-12 items-center justify-center rounded-xl bg-primary font-mono text-sm font-bold text-primary-foreground shadow-sm">
        &gt;_
      </div>
      <div className="text-sm font-semibold tracking-tight">ROAN IDE</div>
      <div className="text-xs text-muted-foreground">正在检查登录状态…</div>
    </div>
  )
}
