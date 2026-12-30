import { useCallback, useEffect, useRef, useState } from 'react'
import { Cloud, Plus } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { RailPage } from '@/components/rail-page/RailPage'
import {
  RailPageHeader,
  RailPagePrimaryButton,
  RailPageRefreshButton
} from '@/components/rail-page/RailPageHeader'
import {
  refreshRoanAuth,
  roanAuthIsConnected,
  useRoanAuth
} from '@/components/roan/roan-auth-state'
import { roanUi, useRoanUi } from '@/components/roan/roan-ui-state'
import { useTranslate } from '@/i18n/use-translate'
import type {
  AutomationRequest,
  AutomationResponse,
  PoolAutomation,
  PoolDefinition,
  PoolRun
} from '../../../../../shared/roan/automations'
import type { AutomationTemplate } from '../authoring/automation-templates'
import { useAutomationsPageFocus } from '../use-automations-page-history'
import { PoolList, type RowAction } from './PoolList'
import { DeleteAutomationDialog } from './DeleteAutomationDialog'
import { PoolEditor } from './PoolEditor'
import { PoolRuns } from './PoolRuns'
import { usePoolEscape } from './use-pool-escape'
import { poolRequest } from './pool-client'
import { definitionChanges } from './pool-model'
import { reason, requestError, runLabel } from './pool-copy'

type Overlay =
  | { kind: 'editor'; original?: PoolAutomation; template?: AutomationTemplate }
  | { kind: 'delete' | 'history'; plan: PoolAutomation }

type Mutation = Exclude<AutomationRequest, { action: 'get' | 'list' | 'runs' }>

export function PoolAutomationsPage() {
  const t = useTranslate()
  const { status, loading: checking } = useRoanAuth()
  const { panelOpen, loginOpen, newTask } = useRoanUi()
  const [plans, setPlans] = useState<PoolAutomation[]>()
  const [failure, setFailure] = useState<AutomationResponse<unknown>>()
  const [refresh, setRefresh] = useState(0)
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState(false)
  const [overlay, setOverlay] = useState<Overlay>()
  const [error, setError] = useState('')
  const [receipt, setReceipt] = useState<PoolRun>()
  const connected = roanAuthIsConnected(status)
  const expectedOwner = status?.reviewOwner
  const container = useRef<HTMLDivElement>(null)
  useAutomationsPageFocus(
    { key: 'pool', page: 'list', parents: [], returnSelector: null },
    container
  )

  const signIn = useCallback(() => {
    setOverlay(undefined)
    setPlans(undefined)
    setFailure({ ok: false, status: 401 })
    void refreshRoanAuth()
  }, [])

  useEffect(() => {
    if (!connected || loginOpen) {
      return
    }
    let active = true
    setLoading(true)
    void poolRequest({ action: 'list' }).then((res) => {
      if (!active) {
        return
      }
      setLoading(false)
      if (res.ok && Array.isArray(res.data?.automations)) {
        setPlans(res.data.automations)
        setFailure(undefined)
      } else {
        setPlans(undefined)
        setFailure(res)
      }
    })
    return () => {
      active = false
    }
  }, [connected, refresh, loginOpen])

  usePoolEscape(Boolean(overlay || panelOpen || loginOpen || newTask.open))

  function show(next?: Overlay) {
    setError('')
    setReceipt(undefined)
    setOverlay(next)
  }

  function failed(res: AutomationResponse<unknown>) {
    if (res.status === 401) {
      signIn()
    } else {
      setError(requestError(res, t))
    }
  }

  async function mutate(request: Mutation) {
    if (busy) {
      return
    }
    setBusy(true)
    setError('')
    setReceipt(undefined)
    const res = await poolRequest(request)
    setBusy(false)
    if (!res.ok || !res.data) {
      failed(res)
      return
    }
    if ('triggered_at' in res.data) {
      setReceipt(res.data)
    } else {
      setOverlay(undefined)
    }
    setRefresh((n) => n + 1)
  }

  async function act(action: RowAction, plan: PoolAutomation) {
    if (action === 'history' || action === 'delete') {
      show({ kind: action, plan })
    } else if (action === 'edit') {
      setBusy(true)
      show()
      const res = await poolRequest({ action: 'get', id: plan.id })
      setBusy(false)
      if (res.ok && res.data?.can_edit) {
        show({ kind: 'editor', original: res.data })
      } else {
        failed(res.ok ? { ok: false, status: 403 } : res)
      }
    } else {
      await mutate({ action, id: plan.id, expectedOwner })
    }
  }

  function save(definition: PoolDefinition) {
    const original = overlay?.kind === 'editor' && overlay.original
    if (original) {
      const body = definitionChanges(original, definition)
      if (!Object.keys(body).length) {
        show()
        return
      }
      void mutate({ action: 'update', id: original.id, body, expectedOwner })
    } else {
      void mutate({ action: 'create', body: definition, expectedOwner })
    }
  }

  const login =
    !checking &&
    (!status?.configured ||
      (!status.me &&
        status.errorCode !== 'NETWORK_ERROR' &&
        status.errorCode !== 'SERVICE_UNAVAILABLE') ||
      failure?.status === 401)
  const upgrade = failure && (failure.status === 404 || failure.status === 405 || failure.ok)
  const create = t('poolAutomation.create', 'New automation')
  const title = t('auto.components.automations.AutomationsPage.77c2778945', 'Automations')
  const retry = () => {
    show()
    if (!connected || login) {
      void refreshRoanAuth()
    }
    setRefresh((n) => n + 1)
  }

  return (
    <div ref={container} className="flex min-h-0 flex-1 flex-col">
      <RailPage as="main">
        <RailPageHeader
          title={title}
          headingProps={{ tabIndex: -1, 'data-automations-page-title': '' }}
          count={plans?.length}
          badge={
            <span className="flex items-center gap-1.5 text-xs text-muted-foreground">
              <Cloud className="size-4" />
              {t('roan.computePool', 'Compute pool')}
            </span>
          }
          actions={
            plans && (
              <>
                <RailPageRefreshButton
                  label={t('roan.refresh', 'Refresh')}
                  busy={loading}
                  disabled={busy || loading}
                  onRefresh={retry}
                />
                <RailPagePrimaryButton
                  label={create}
                  aria-label={create}
                  icon={<Plus />}
                  disabled={busy || loading}
                  onClick={() => show({ kind: 'editor' })}
                />
              </>
            )
          }
        />
        <div className="scrollbar-sleek min-h-0 flex-1 overflow-auto px-(--rail-page-gutter)">
          {login ? (
            <div className="flex justify-center py-16">
              <Button onClick={() => roanUi.openLogin()}>
                {t('roan.signInToROANOS', 'Sign in to ROAN OS')}
              </Button>
            </div>
          ) : checking || (connected && loading && !plans) ? (
            <div role="status" className="py-12 text-center text-sm text-muted-foreground">
              {t('roan.loading', 'Loading…')}
            </div>
          ) : !connected || failure ? (
            <div role="alert" className="flex flex-col items-center gap-4 py-12 text-sm">
              {upgrade
                ? t('poolAutomation.upgrade', 'Upgrade ROAN OS first.')
                : requestError(
                    failure ?? {
                      ok: false,
                      status: 0,
                      errorCode: status?.errorCode,
                      errorMsg: status?.errorMsg
                    },
                    t
                  )}
              <Button variant="outline" onClick={retry}>
                {t('roan.retry', 'Retry')}
              </Button>
            </div>
          ) : null}
          {!overlay && error && (
            <div role="alert" className="pt-3 text-sm text-destructive">
              {error}
            </div>
          )}
          {receipt && (
            <div role="status" className="pt-3 text-sm">
              {[
                runLabel(receipt, t),
                reason(receipt.reason, receipt.reason_text, t),
                receipt.task_id
              ]
                .filter(Boolean)
                .join(' · ')}
            </div>
          )}
          {plans && (
            <PoolList
              plans={plans}
              busy={busy || loading}
              action={(kind, plan) => void act(kind, plan)}
              create={(template) => show({ kind: 'editor', template })}
              signIn={signIn}
            />
          )}
        </div>
        {overlay?.kind === 'editor' && (
          <PoolEditor
            original={overlay.original}
            template={overlay.template}
            error={error}
            busy={busy}
            close={() => show()}
            save={save}
          />
        )}
        {overlay?.kind === 'history' && (
          <PoolRuns plan={overlay.plan} close={() => show()} signIn={signIn} />
        )}
        {overlay?.kind === 'delete' && (
          <DeleteAutomationDialog
            plan={overlay.plan}
            error={error}
            busy={busy}
            close={() => show()}
            confirm={() => void mutate({ action: 'delete', id: overlay.plan.id, expectedOwner })}
          />
        )}
      </RailPage>
    </div>
  )
}
