import React, { useCallback, useEffect, useRef, useState } from 'react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import type { RoanAuthStatus } from '../../../../shared/roan/types'
import { roanAuthHost } from './roan-auth-state'

const DEFAULT_BASE_URL = 'https://agents.roan.life'
const WEB_AUTH_TTL_MS = 5 * 60 * 1000

function normalizeServerInput(
  raw: string
): { ok: true; url: string } | { ok: false; errorMsg: string } {
  const trimmed = raw.trim().replace(/\/+$/, '')
  if (!trimmed) {
    return { ok: false, errorMsg: '请填写调度中心地址' }
  }
  const withScheme = /^[a-z][a-z0-9+.-]*:\/\//i.test(trimmed) ? trimmed : `https://${trimmed}`
  try {
    const parsed = new URL(withScheme)
    if (parsed.protocol !== 'https:' && parsed.protocol !== 'http:') {
      throw new Error('unsupported protocol')
    }
    return { ok: true, url: parsed.toString().replace(/\/+$/, '') }
  } catch {
    return { ok: false, errorMsg: '服务器地址无效，请输入 http(s):// 开头的地址' }
  }
}

type WebAuthPending = { mode: 'app' | 'loopback' }

export function RoanLoginPanel({
  auth,
  onAuth,
  autoFocus = false
}: {
  auth: RoanAuthStatus | null
  onAuth: (status: RoanAuthStatus) => void
  autoFocus?: boolean
}): React.JSX.Element {
  const initialBaseUrl = auth?.baseUrl || DEFAULT_BASE_URL
  const [baseUrl, setBaseUrl] = useState(initialBaseUrl)
  const [webBusy, setWebBusy] = useState(false)
  const [webPending, setWebPending] = useState<WebAuthPending | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [hint, setHint] = useState<string | null>(null)
  const baseUrlTouched = useRef(false)

  useEffect(() => {
    if (!baseUrlTouched.current && auth?.baseUrl) {
      setBaseUrl(auth.baseUrl)
    }
  }, [auth?.baseUrl])

  // 网页授权回调结果（roan://auth / 本机回环 / 超时 / 取消）
  useEffect(() => {
    const off = window.api.roan?.onWebAuthResult?.((result) => {
      setWebBusy(false)
      if (result.ok) {
        setWebPending(null)
        setError(null)
        setHint(null)
        if (result.auth) {
          onAuth(result.auth)
        }
        return
      }
      setWebPending(null)
      setHint(null)
      setError(result.errorMsg || result.errorCode || '网页授权失败')
    })
    return () => off?.()
  }, [onAuth])

  // 主进程发起的网页授权（roan://login?server= 深链或界面按钮）：同步服务器地址并显示待授权状态。
  useEffect(() => {
    const off = window.api.roan?.onWebAuthStarted?.((started) => {
      baseUrlTouched.current = false
      setBaseUrl(started.baseUrl)
      setWebBusy(false)
      setWebPending({ mode: started.mode })
      setError(null)
      setHint(
        started.mode === 'loopback'
          ? '已用本机回环方式打开授权页，请在网页里点击「授权」，完成后这里会自动登录。'
          : '已在浏览器打开调度中心授权页，请在网页里点击「授权」，完成后这里会自动登录。'
      )
    })
    return () => off?.()
  }, [])

  // 冷启动（open-url / argv）时主进程可能已在渲染层订阅前处理完回调，取一次待提示结果。
  useEffect(() => {
    let alive = true
    void window.api.roan
      ?.consumeWebAuthResult?.()
      .then((result) => {
        if (!alive || !result || result.ok) {
          return
        }
        setError(result.errorMsg || result.errorCode || '网页授权失败')
      })
      .catch(() => {})
    return () => {
      alive = false
    }
  }, [])

  // 待授权状态 5 分钟后自动清除提示（主进程同时会广播超时）。
  useEffect(() => {
    if (!webPending) {
      return
    }
    const timer = window.setTimeout(() => {
      setWebPending(null)
      setError('网页授权已超时，请重新点击「网页授权」')
    }, WEB_AUTH_TTL_MS)
    return () => window.clearTimeout(timer)
  }, [webPending])

  const startWebAuth = useCallback(
    async (loopback: boolean) => {
      if (webBusy) {
        return
      }
      const server = normalizeServerInput(baseUrl)
      if (!server.ok) {
        setError(server.errorMsg)
        return
      }
      setWebBusy(true)
      setError(null)
      setHint(null)
      try {
        const res = await window.api.roan.startWebAuth(
          server.url,
          loopback ? { loopback: true } : undefined
        )
        setWebBusy(false)
        if (!res.ok) {
          setWebPending(null)
          setError(res.errorMsg || res.errorCode || '无法打开授权页面')
          return
        }
        setWebPending({ mode: res.mode ?? (loopback ? 'loopback' : 'app') })
        setHint(
          loopback
            ? '已用本机回环方式重新打开授权页，请在网页里点击「授权」，完成后这里会自动登录。'
            : '已在浏览器打开调度中心授权页，请在网页里点击「授权」，完成后这里会自动登录。'
        )
      } catch {
        setWebBusy(false)
        setError('无法打开授权页面，请重试')
      }
    },
    [baseUrl, webBusy]
  )

  const cancelWebAuth = useCallback(async () => {
    try {
      const result = await window.api.roan.cancelWebAuth()
      if (result.ok) {
        setWebPending(null)
        setHint(null)
      }
    } catch {
      setError('无法取消网页授权，请重试')
    }
  }, [])

  return (
    <div
      className="mx-auto flex w-full max-w-md flex-col gap-4 rounded-xl border border-border bg-card p-6 text-card-foreground shadow-sm"
      data-testid="roan-login-panel"
    >
      <div className="space-y-1">
        <h2 className="text-base font-semibold text-foreground">登录 ROAN 调度中心</h2>
        <p className="text-xs leading-relaxed text-muted-foreground">
          请在调度中心网页确认登录。密钥保存在系统钥匙串（macOS Keychain / Windows
          凭据管理器），不会写入项目目录或日志。
        </p>
      </div>
      <div className="space-y-2">
        <label className="text-xs font-medium text-foreground" htmlFor="roan-server-url">
          服务器地址
        </label>
        <Input
          id="roan-server-url"
          data-testid="roan-server-url"
          type="url"
          autoComplete="off"
          spellCheck={false}
          placeholder={DEFAULT_BASE_URL}
          value={baseUrl}
          onChange={(e) => {
            baseUrlTouched.current = true
            setBaseUrl(e.target.value)
          }}
          autoFocus={autoFocus}
          disabled={webBusy || Boolean(webPending)}
        />
        <div className="text-[11px] text-muted-foreground">
          默认 {DEFAULT_BASE_URL}，可改为自建或本地调度中心地址。
        </div>
      </div>

      <div className="space-y-2 rounded-lg border border-border/70 p-3">
        <div className="text-xs font-medium text-foreground">网页授权</div>
        <div className="text-[11px] leading-relaxed text-muted-foreground">
          在系统浏览器打开调度中心授权页，点「授权」后 IDE 会自动完成登录。
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <Button
            type="button"
            data-testid="roan-web-auth"
            disabled={webBusy}
            onClick={() => void startWebAuth(false)}
          >
            {webBusy ? '正在打开…' : '网页授权'}
          </Button>
          {webPending ? (
            <>
              <Button
                type="button"
                variant="outline"
                size="sm"
                data-testid="roan-web-auth-loopback"
                disabled={webBusy}
                onClick={() => void startWebAuth(true)}
              >
                浏览器没跳回来？
              </Button>
              <Button
                type="button"
                variant="ghost"
                size="sm"
                data-testid="roan-web-auth-cancel"
                disabled={webBusy}
                onClick={() => void cancelWebAuth()}
              >
                取消
              </Button>
            </>
          ) : null}
        </div>
        {webPending ? (
          <div
            className="rounded-md border border-border bg-muted/40 px-2.5 py-2 text-[11px] leading-relaxed text-muted-foreground"
            data-testid="roan-web-auth-pending"
          >
            等待浏览器完成授权（5 分钟内有效）。
            {webPending.mode === 'app' ? (
              <span>
                {' '}
                如果浏览器没有自动跳回 IDE，点上方「浏览器没跳回来？」改用本机回环地址重新授权。
              </span>
            ) : (
              <span> 已切换为本机回环地址，请在新打开的授权页点「授权」。</span>
            )}
          </div>
        ) : null}
      </div>

      {error ? (
        <div
          className="rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive"
          role="alert"
          data-testid="roan-login-error"
        >
          {error}
        </div>
      ) : null}
      {hint ? (
        <div className="text-xs text-muted-foreground" data-testid="roan-login-hint">
          {hint}
        </div>
      ) : null}
      <div className="text-[11px] text-muted-foreground">当前服务器：{roanAuthHost(baseUrl)}</div>
    </div>
  )
}
