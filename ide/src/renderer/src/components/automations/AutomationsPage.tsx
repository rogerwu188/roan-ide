import { useEffect, useLayoutEffect, useState } from 'react'
import { RailPageNav, RailPageToolbar } from '@/components/rail-page/RailPageToolbar'
import { useRoanAuth } from '@/components/roan/roan-auth-state'
import { useTranslate } from '@/i18n/use-translate'
import { getRoanUiState, roanUi } from '@/components/roan/roan-ui-state'
import { appStoreActions } from '@/store/actions'
import { useAppStoreFields, useAppStoreKey } from '@/store/use-app-store-keys'
import { canRunRoanNative } from '../../../../shared/roan/execution-policy'
import { AutomationsPageSurface } from './AutomationsPageSurface'
import { useAutomationsPageController } from './use-automations-page-controller'
import { PoolAutomationsPage } from './pool/PoolAutomationsPage'

function NativeAutomationsPage(): React.JSX.Element {
  const controller = useAutomationsPageController()
  return <AutomationsPageSurface controller={controller} />
}

export default function AutomationsPage(): React.JSX.Element {
  const { status } = useRoanAuth()
  const opening = useAppStoreKey('automationsPageFocusTitleOnOpen')
  useLayoutEffect(() => {
    if (opening) {
      if (getRoanUiState().panelOpen) {
        roanUi.closePanel()
      }
      appStoreActions.setAutomationsPageFocusTitleOnOpen(false)
    }
  }, [opening])
  const identity = JSON.stringify([
    status?.baseUrl,
    status?.reviewOwner,
    status?.me?.email,
    status?.me?.name,
    status?.me?.role
  ])
  return <AutomationViews key={identity} nativeAllowed={canRunRoanNative(status)} />
}

function AutomationViews({ nativeAllowed }: { nativeAllowed: boolean }) {
  const t = useTranslate()
  const requested = useAppStoreFields(
    [
      'automationsPageLocationRequest',
      'automationsPageBotFilterRequest',
      'pendingAutomationRunNavigation'
    ],
    (state) =>
      Boolean(
        state.automationsPageLocationRequest ||
        state.automationsPageBotFilterRequest ||
        state.pendingAutomationRunNavigation
      )
  )
  const [native, setNative] = useState(requested)
  useEffect(() => {
    if (!nativeAllowed) {
      setNative(false)
    } else if (requested) {
      setNative(true)
    }
  }, [requested, nativeAllowed])

  return (
    <div className="flex h-full min-h-0 flex-col bg-background text-foreground [--rail-page-gutter:24px]">
      {nativeAllowed && (
        <RailPageToolbar
          start={
            <RailPageNav
              label={t('roan.runOn', 'Run on')}
              items={[
                {
                  key: 'pool',
                  label: t('roan.computePool', 'Compute pool'),
                  current: !native,
                  onSelect: () => setNative(false)
                },
                {
                  key: 'native',
                  label: t('poolAutomation.local', 'Local and SSH'),
                  current: native,
                  onSelect: () => setNative(true)
                }
              ]}
            />
          }
        />
      )}
      {nativeAllowed && native ? (
        <div className="min-h-0 flex-1">
          <NativeAutomationsPage />
        </div>
      ) : (
        <PoolAutomationsPage />
      )}
    </div>
  )
}
