import { confirmSiteSwitch } from './RoanSiteSwitchPrompt'
import React, { useEffect, useRef, useState } from 'react'
import { ChevronDown, Loader2 } from 'lucide-react'
import { useTranslate, type Translate } from '@/i18n/use-translate'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import type { RoanAuthStatus, RoanSiteLookup } from '../../../../shared/roan/types'
import { schedulerOrigin } from '../../../../shared/roan/scheduler-url'
import { roanUi } from './roan-ui-state'
import { RoanLanguagePicker } from './RoanLanguagePicker'

type Message = { message: (t: Translate) => string }

export function RoanLoginPanel({
  auth,
  loginSite,
  onAuth,
  onCancel,
  autoFocus = false
}: {
  loginSite?: string
  auth: RoanAuthStatus | null
  onAuth: (status: RoanAuthStatus) => void
  onCancel?: () => void
  autoFocus?: boolean
}): React.JSX.Element {
  const t = useTranslate()
  const [email, setEmail] = useState('')
  const [manual, setManual] = useState(false)
  const [address, setAddress] = useState(auth?.baseUrl ?? '')
  const [choices, setChoices] = useState<Extract<RoanSiteLookup, { kind: 'found' }>>()
  const [pending, setPending] = useState<string>()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<Message>()
  const sequence = useRef(0)

  useEffect(() => {
    let active = true
    const off = window.api.roan.onWebAuthResult((result) => {
      sequence.current++
      setBusy(false)
      setPending(undefined)
      if (result.ok && result.auth) {
        onAuth(result.auth)
      } else {
        setError({
          message: (t) =>
            result.errorMsg || t('roan.browserAuthorizationFailed', 'Browser authorization failed')
        })
      }
    })
    const started = window.api.roan.onWebAuthStarted((event) => {
      setError(undefined)
      setPending(event.baseUrl)
    })
    void window.api.roan.consumeWebAuthResult().then((result) => {
      if (active && result && !result.ok && result.errorMsg) {
        setError({ message: () => result.errorMsg! })
      }
    })
    return () => {
      active = false
      off()
      started()
    }
  }, [onAuth])

  useEffect(
    () => () => {
      sequence.current++
    },
    []
  )

  async function authorize(raw: string, loopback = false): Promise<void> {
    const value = raw.trim()
    const base = schedulerOrigin(value.includes('://') ? value : `https://${value}`)
    if (!base?.startsWith('https://')) {
      setError({ message: (t) => t('roan.siteHttps', 'Enter a valid HTTPS site address.') })
      return
    }
    if (auth?.reviewOwner && base !== auth.baseUrl && !(await confirmSiteSwitch())) return
    const id = ++sequence.current
    setBusy(true)
    setError(undefined)
    try {
      const result = await window.api.roan.startWebAuth(base, { email: email.trim(), loopback })
      if (id !== sequence.current) {
        return
      }
      if (result.ok) {
        setPending(base)
      } else {
        setError({
          message: (t) =>
            result.errorMsg ||
            t('roan.cantOpenTheAuthorizationPage', 'Can’t open the authorization page')
        })
      }
    } catch {
      setError({
        message: (t) =>
          t(
            'roan.cantOpenTheAuthorizationPageTryAgain',
            'Can’t open the authorization page. Try again.'
          )
      })
    } finally {
      if (id === sequence.current) {
        setBusy(false)
      }
    }
  }

  async function findSites(): Promise<void> {
    const id = ++sequence.current
    setError(undefined)
    setBusy(true)
    const result = await window.api.roan
      .findSites(email.trim())
      .catch(() => ({ kind: 'manual' as const }))
    if (sequence.current !== id) {
      return
    }
    setBusy(false)
    switch (result.kind) {
      case 'invalid':
        setError({ message: (t) => t('roan.siteInvalid', 'Enter a valid email address.') })
        return
      case 'limited':
        setError({ message: (t) => t('roan.siteLimited', 'Too many attempts. Try again later.') })
        return
      case 'manual':
        setManual(true)
        setError({
          message: (t) =>
            t(
              'roan.siteUnavailable',
              'Unable to find your site right now. Enter the site address or try again later.'
            )
        })
        return
      case 'found':
        if (!result.sites.length) {
          setError({
            message: (t) =>
              t('roan.siteNotFound', 'This email has no access yet. Contact your administrator.')
          })
        } else if (result.sites.length === 1) {
          await authorize(result.sites[0].url)
        } else {
          setChoices(result)
        }
    }
  }

  return (
    <div
      className="mx-auto flex max-h-[92vh] w-full max-w-md flex-col gap-4 overflow-y-auto rounded-xl border border-border bg-card p-6 text-card-foreground shadow-sm"
      data-testid="roan-login-panel"
    >
      <RoanLanguagePicker />
      <h2 className="text-base font-semibold">
        {t('roan.signInToROANOS308', 'Sign in to ROAN OS')}
      </h2>
      {pending ? (
        <div className="space-y-3 text-xs" data-testid="roan-web-auth-pending">
          <p>
            {t(
              'roan.selectAuthorizeOnTheROANOSPageTo',
              'Select Authorize on the ROAN OS page to sign in automatically.'
            )}
          </p>
          <div className="flex flex-wrap gap-2">
            <Button
              variant="outline"
              size="sm"
              data-testid="roan-web-auth-loopback"
              disabled={busy}
              onClick={() => void authorize(pending, true)}
            >
              {t('roan.browserDidntReturn', 'Browser didn’t return?')}
            </Button>
            <Button
              variant="ghost"
              size="sm"
              data-testid="roan-web-auth-cancel"
              disabled={busy}
              onClick={async () => {
                if ((await window.api.roan.cancelWebAuth()).ok) {
                  setPending(undefined)
                  onCancel?.()
                }
              }}
            >
              {t('roan.cancel', 'Cancel')}
            </Button>
          </div>
        </div>
      ) : loginSite ? (
        <div className="space-y-3" data-testid="roan-confirm-site">
          <p className="text-xs text-muted-foreground">
            {t('roan.siteConfirm', 'Check the site before continuing in your browser.')}
          </p>
          <p dir="ltr" className="break-all rounded-lg border p-3 text-sm font-medium">
            {new URL(loginSite).host}
          </p>
          <div className="flex gap-2">
            <Button className="flex-1" disabled={busy} onClick={() => void authorize(loginSite)}>
              {t('roan.siteContinue', 'Continue')}
            </Button>
            <Button variant="outline" disabled={busy} onClick={() => roanUi.closeLogin()}>
              {t('roan.cancel', 'Cancel')}
            </Button>
          </div>
        </div>
      ) : (
        <>
          <form
            className="space-y-3"
            onSubmit={(event) => {
              event.preventDefault()
              if (!busy && !choices) {
                void findSites()
              }
            }}
          >
            <label className="block space-y-1.5 text-xs font-medium">
              <span>{t('roan.siteEmail', 'Email')}</span>
              <Input
                type="email"
                required
                autoComplete="email"
                maxLength={320}
                data-testid="roan-email"
                value={email}
                autoFocus={autoFocus}
                disabled={busy}
                onChange={(event) => {
                  setEmail(event.target.value)
                  setChoices(undefined)
                  setError(undefined)
                }}
              />
            </label>
            {choices ? (
              <div className="space-y-2">
                <p className="text-xs text-muted-foreground">
                  {t('roan.siteChoose', 'Choose a site')}
                </p>
                {choices.sites.map((site) => (
                  <Button
                    key={site.url}
                    type="button"
                    variant="outline"
                    className="w-full justify-between"
                    disabled={busy}
                    onClick={() => void authorize(site.url)}
                  >
                    <span className="truncate">{site.name}</span>
                    {site.url === choices.preferred && (
                      <span className="text-xs text-muted-foreground">
                        {t('roan.siteLast', 'Last used')}
                      </span>
                    )}
                  </Button>
                ))}
              </div>
            ) : (
              <Button type="submit" className="w-full" disabled={busy}>
                {busy && <Loader2 className="size-4 animate-spin" />}
                {t('roan.siteContinue', 'Continue')}
              </Button>
            )}
          </form>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="self-center text-muted-foreground"
            aria-expanded={manual}
            disabled={busy}
            onClick={() => setManual(!manual)}
          >
            {t('roan.siteManual', 'Other sign-in options')}
            <ChevronDown className={manual ? 'size-4 rotate-180' : 'size-4'} />
          </Button>
          {manual && (
            <form
              className="space-y-2 border-t pt-3"
              onSubmit={(event) => {
                event.preventDefault()
                if (!busy) {
                  void authorize(address)
                }
              }}
            >
              <label className="block space-y-1.5 text-xs font-medium">
                <span>{t('roan.siteAddress', 'Site address')}</span>
                <Input
                  data-testid="roan-server-url"
                  autoComplete="off"
                  spellCheck={false}
                  placeholder="https://"
                  value={address}
                  onChange={(event) => {
                    setAddress(event.target.value)
                    setError(undefined)
                  }}
                  disabled={busy}
                  required
                />
              </label>
              <Button
                type="submit"
                variant="outline"
                className="w-full"
                data-testid="roan-web-auth"
                disabled={busy}
              >
                {t('roan.authorizeInBrowser', 'Authorize in browser')}
              </Button>
            </form>
          )}
        </>
      )}
      {error && (
        <div role="alert" data-testid="roan-login-error" className="text-xs text-destructive">
          {error.message(t)}
        </div>
      )}
    </div>
  )
}
