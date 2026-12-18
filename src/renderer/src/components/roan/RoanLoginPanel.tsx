import React, { useCallback, useEffect, useRef, useState } from 'react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import type { RoanAuthStatus } from '../../../../shared/roan/types'
import { roanAuthHost } from './roan-auth-state'

const DEFAULT_BASE_URL = 'https://agents.roan.life'
const WEB_AUTH_TTL_MS = 5 * 60 * 1000

function normalizeServerInput(raw: string): { ok: true; url: string } | { ok: false; errorMsg: string } {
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

/**
 * 登录：服务器地址可改。
 * - 网页授权（默认）：系统浏览器打开 /connect/ide，IDE 接收 roan://auth 回调或本机回环回调，自动完成登录。
 * - 个人接入密钥 / 粘贴授权码（eci_…，备用）：直接校验或换取密钥。
 * 密钥只进主进程钥匙串，不写日志。
 */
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
  const [key, setKey] = useState('')
  const [authCode, setAuthCode] = useState('')
  const [busy, setBusy] = useState(false)
  const [webBusy, setWebBusy] = useState(false)
  const [exchangeBusy, setExchangeBusy] = useState(false)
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
        return
      }
      setWebPending(null)
      setError(result.errorMsg || result.errorCode || '网页授权失败')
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

  const submitKey = useCallback(async () => {
    if (busy) {
      return
    }
    const trimmed = key.trim()
    if (!trimmed) {
      setError('请输入个人接入密钥')
      return
    }
    const server = normalizeServerInput(baseUrl)
    if (!server.ok) {
      setError(server.errorMsg)
      return
    }
    setBusy(true)
    setError(null)
    setHint(null)
    try {
      const res = await window.api.roan.loginWithKey(trimmed, server.url)
      if (!res.ok || !res.auth) {
        setError(res.errorMsg || res.errorCode || '密钥校验失败')
        return
      }
      setKey('')
      setBaseUrl(res.auth.baseUrl)
      baseUrlTouched.current = false
      onAuth(res.auth)
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    } finally {
      setBusy(false)
    }
  }, [key, baseUrl, busy, onAuth])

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
      } catch (err) {
        setError(err instanceof Error ? err.message : String(err))
      } finally {
        setWebBusy(false)
      }
    },
    [baseUrl, webBusy]
  )

  const cancelWebAuth = useCallback(async () => {
    setWebPending(null)
    setHint(null)
    try {
      await window.api.roan.cancelWebAuth?.()
    } catch {
      // 取消失败不影响界面。
    }
  }, [])

  const submitAuthCode = useCallback(async () => {
    if (exchangeBusy) {
      return
    }
    const trimmed = authCode.trim()
    if (!trimmed) {
      setError('请粘贴授权码')
      return
    }
    const server = normalizeServerInput(baseUrl)
    if (!server.ok) {
      setError(server.errorMsg)
      return
    }
    setExchangeBusy(true)
    setError(null)
    setHint(null)
    try {
      const res = await window.api.roan.exchangeCode(trimmed, server.url)
      if (!res.ok || !res.auth) {
        setError(res.errorMsg || res.errorCode || '授权码兑换失败')
        return
      }
      setAuthCode('')
      setBaseUrl(res.auth.baseUrl)
      baseUrlTouched.current = false
      onAuth(res.auth)
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err))
    } finally {
      setExchangeBusy(false)
    }
  }, [authCode, baseUrl, exchangeBusy, onAuth])

  return (
    <div
      className="mx-auto flex w-full max-w-md flex-col gap-4 rounded-xl border border-border bg-card p-6 text-card-foreground shadow-sm"
      data-testid="roan-login-panel"
    >
      <div className="space-y-1">
        <h2 className="text-base font-semibold text-foreground">登录 ROAN 调度中心</h2>
        <p className="text-xs leading-relaxed text-muted-foreground">
          推荐「网页授权」一键登录，也可粘贴个人接入密钥或授权码。密钥保存在系统钥匙串（macOS Keychain /
          Windows 凭据管理器），不会写入项目目录或日志。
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
          disabled={busy}
        />
        <div className="text-[11px] text-muted-foreground">默认 {DEFAULT_BASE_URL}，可改为自建或本地调度中心地址。</div>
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

      <div className="space-y-2">
        <label className="text-xs font-medium text-foreground" htmlFor="roan-personal-key">
          个人接入密钥
        </label>
        <div className="flex items-center gap-2">
          <Input
            id="roan-personal-key"
            data-testid="roan-personal-key"
            type="password"
            autoComplete="off"
            spellCheck={false}
            autoFocus={autoFocus}
            placeholder="粘贴个人接入密钥"
            value={key}
            onChange={(e) => setKey(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter') {
                void submitKey()
              }
            }}
            disabled={busy}
          />
          <Button type="button" data-testid="roan-connect" disabled={busy} onClick={() => void submitKey()}>
            {busy ? '连接中…' : '连接'}
          </Button>
        </div>
      </div>

      <div className="space-y-2">
        <label className="text-xs font-medium text-foreground" htmlFor="roan-auth-code">
          粘贴授权码（备用）
        </label>
        <div className="flex items-center gap-2">
          <Input
            id="roan-auth-code"
            data-testid="roan-auth-code"
            type="text"
            autoComplete="off"
            spellCheck={false}
            placeholder="eci_…"
            value={authCode}
            onChange={(e) => setAuthCode(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter') {
                void submitAuthCode()
              }
            }}
            disabled={exchangeBusy}
          />
          <Button
            type="button"
            variant="outline"
            data-testid="roan-exchange-code"
            disabled={exchangeBusy}
            onClick={() => void submitAuthCode()}
          >
            {exchangeBusy ? '兑换中…' : '授权码登录'}
          </Button>
        </div>
        <div className="text-[11px] text-muted-foreground">
          授权页上的「复制授权码」可粘贴到这里；一次性使用，5 分钟内有效。
        </div>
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
