import { RoanLanguagePicker } from './RoanLanguagePicker'
import { useTranslate, type Translate } from '@/i18n/use-translate'
import React, { useCallback, useEffect, useRef, useState } from 'react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import type { RoanAuthStatus } from '../../../../shared/roan/types'
import { roanAuthHost } from './roan-auth-state'

const DEFAULT_BASE_URL = 'http://127.0.0.1:8787'
const WEB_AUTH_TTL_MS = 5 * 60 * 1000

function normalizeServerInput(
  raw: string
): { ok: true; url: string } | { ok: false; message: (t: Translate) => string } {
  const trimmed = raw.trim().replace(/\/+$/, '')
  if (!trimmed) {
    return {
      ok: false,
      message: (t) => t('roan.enterTheROANOSURL', 'Enter the ROAN OS URL')
    }
  }
  const withScheme = /^[a-z][a-z0-9+.-]*:\/\//i.test(trimmed) ? trimmed : `https://${trimmed}`
  try {
    const parsed = new URL(withScheme)
    if (parsed.protocol !== 'https:' && parsed.protocol !== 'http:') {
      throw new Error('unsupported protocol')
    }
    return { ok: true, url: parsed.toString().replace(/\/+$/, '') }
  } catch {
    return {
      ok: false,
      message: (t) =>
        t(
          'roan.enterAServerURLStartingWithHttpOr',
          'Enter a server URL starting with http:// or https://'
        )
    }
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
  const t = useTranslate()

  const initialBaseUrl = auth?.baseUrl || DEFAULT_BASE_URL
  const [baseUrl, setBaseUrl] = useState(initialBaseUrl)
  const [webBusy, setWebBusy] = useState(false)
  const [webPending, setWebPending] = useState<WebAuthPending | null>(null)
  // Resolve local validation and authorization messages again when the language changes.
  const [error, setError] = useState<{ message: (t: Translate) => string } | null>(null)
  const [hint, setHint] = useState<{ message: (t: Translate) => string } | null>(null)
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
      setError({
        message: (t) =>
          result.errorMsg ||
          result.errorCode ||
          t('roan.browserAuthorizationFailed', 'Browser authorization failed')
      })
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
      setHint({
        message: (t) =>
          started.mode === 'loopback'
            ? t(
                'roan.localCallbackOpenedSelectAuthorizeInTheBrowser',
                'Local callback opened. Select Authorize in the browser to sign in automatically.'
              )
            : t(
                'roan.selectAuthorizeOnTheROANOSPageTo',
                'Select Authorize on the ROAN OS page to sign in automatically.'
              )
      })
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
        setError({
          message: (t) =>
            result.errorMsg ||
            result.errorCode ||
            t('roan.browserAuthorizationFailed', 'Browser authorization failed')
        })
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
      setError({
        message: (t) =>
          t(
            'roan.authorizationTimedOutSelectAuthorizeInBrowserAgain',
            'Authorization timed out. Select Authorize in browser again.'
          )
      })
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
        setError(server)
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
          setError({
            message: (t) =>
              res.errorMsg ||
              res.errorCode ||
              t('roan.cantOpenTheAuthorizationPage', 'Can’t open the authorization page')
          })
          return
        }
        setWebPending({ mode: res.mode ?? (loopback ? 'loopback' : 'app') })
        setHint({
          message: (t) =>
            loopback
              ? t(
                  'roan.localCallbackReopenedSelectAuthorizeInTheBrowser',
                  'Local callback reopened. Select Authorize in the browser to sign in automatically.'
                )
              : t(
                  'roan.selectAuthorizeOnTheROANOSPageTo',
                  'Select Authorize on the ROAN OS page to sign in automatically.'
                )
        })
      } catch {
        setWebBusy(false)
        setError({
          message: (t) =>
            t(
              'roan.cantOpenTheAuthorizationPageTryAgain',
              'Can’t open the authorization page. Try again.'
            )
        })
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
      setError({
        message: (t) =>
          t(
            'roan.cantCancelBrowserAuthorizationTryAgain',
            'Can’t cancel browser authorization. Try again.'
          )
      })
    }
  }, [])

  return (
    <div
      className="mx-auto flex max-h-[92vh] overflow-y-auto w-full max-w-md flex-col gap-4 rounded-xl border border-border bg-card p-6 text-card-foreground shadow-sm"
      data-testid="roan-login-panel"
    >
      <RoanLanguagePicker />
      <div className="space-y-1">
        <h2 className="text-base font-semibold text-foreground">
          {t('roan.signInToROANOS308', 'Sign in to ROAN OS')}
        </h2>
        <p className="text-xs leading-relaxed text-muted-foreground">
          {t(
            'roan.confirmInROANOSYourKeyStaysIn',
            'Confirm in ROAN OS. Your key stays in macOS Keychain or Windows Credential Manager, outside project files and logs.'
          )}
        </p>
      </div>
      <div className="space-y-2">
        <label className="text-xs font-medium text-foreground" htmlFor="roan-server-url">
          {t('roan.serverURL', 'Server URL')}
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
          {t('roan.default', 'Default')} {DEFAULT_BASE_URL}
          {t(
            'roan.youCanUseALocalOrSelfHosted',
            '. You can use a local or self-hosted ROAN OS server.'
          )}
        </div>
      </div>

      <div className="space-y-2 rounded-lg border border-border/70 p-3">
        <div className="text-xs font-medium text-foreground">
          {t('roan.authorizeInBrowser', 'Authorize in browser')}
        </div>
        <div className="text-[11px] leading-relaxed text-muted-foreground">
          {t(
            'roan.openROANOSInYourBrowserAndSelect',
            'Open ROAN OS in your browser and select Authorize to sign in automatically.'
          )}
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <Button
            type="button"
            data-testid="roan-web-auth"
            disabled={webBusy}
            onClick={() => void startWebAuth(false)}
          >
            {webBusy
              ? t('roan.opening', 'Opening…')
              : t('roan.authorizeInBrowser', 'Authorize in browser')}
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
                {t('roan.browserDidntReturn', 'Browser didn’t return?')}
              </Button>
              <Button
                type="button"
                variant="ghost"
                size="sm"
                data-testid="roan-web-auth-cancel"
                disabled={webBusy}
                onClick={() => void cancelWebAuth()}
              >
                {t('roan.cancel', 'Cancel')}
              </Button>
            </>
          ) : null}
        </div>
        {webPending ? (
          <div
            className="rounded-md border border-border bg-muted/40 px-2.5 py-2 text-[11px] leading-relaxed text-muted-foreground"
            data-testid="roan-web-auth-pending"
          >
            {t(
              'roan.waitingForAuthorizationTheLinkExpiresIn5',
              'Waiting for authorization. The link expires in 5 minutes.'
            )}
            {webPending.mode === 'app' ? (
              <span>
                {' '}
                {t(
                  'roan.ifTheIDEDoesntReopenSelectBrowserDidnt',
                  'If the IDE doesn’t reopen, select “Browser didn’t return?” to retry with a local callback.'
                )}
              </span>
            ) : (
              <span>
                {' '}
                {t(
                  'roan.usingALocalCallbackSelectAuthorizeOnThe',
                  'Using a local callback. Select Authorize on the new page.'
                )}
              </span>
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
          {error.message(t)}
        </div>
      ) : null}
      {hint ? (
        <div className="text-xs text-muted-foreground" data-testid="roan-login-hint">
          {hint.message(t)}
        </div>
      ) : null}
      <div className="text-[11px] text-muted-foreground">
        {t('roan.currentServer', 'Current server · ')}
        {roanAuthHost(baseUrl)}
      </div>
    </div>
  )
}
