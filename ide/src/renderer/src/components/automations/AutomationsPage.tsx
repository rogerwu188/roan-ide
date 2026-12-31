import { getRoanUiState, roanUi } from '@/components/roan/roan-ui-state'
import { useLayoutEffect, useState } from 'react'
import { RailPageNav, RailPageToolbar } from '@/components/rail-page/RailPageToolbar'
import { useRoanAuth } from '@/components/roan/roan-auth-state'
import { useTranslate } from '@/i18n/use-translate'
import { useAppStoreFields } from '@/store/use-app-store-keys'
import { isWebClientLocation } from '@/app-shell/platform/web-client-location'
import { AutomationsPageSurface } from './AutomationsPageSurface'
import { useAutomationsPageController } from './use-automations-page-controller'
import { PoolAutomationsPage } from './pool/PoolAutomationsPage'

function NativeAutomationsPage(): React.JSX.Element {
  const controller = useAutomationsPageController()
  return <AutomationsPageSurface controller={controller} />
}

export default function AutomationsPage(): React.JSX.Element {
  const { status } = useRoanAuth()
  if (isWebClientLocation() || !window.api?.roan) {
    return <NativeAutomationsPage />
  }
  const identity = JSON.stringify([
    status?.baseUrl,
    status?.reviewOwner,
    status?.me?.email,
    status?.me?.name,
    status?.me?.role
  ])
  return <AutomationViews identity={identity} />
}

function AutomationViews({ identity }: { identity: string }) {
  const t = useTranslate()
  const requested = useAppStoreFields(
    [
      'automationsPageFocusTitleOnOpen',
      'automationsPageLocationRequest',
      'automationsPageBotFilterRequest',
      'pendingAutomationRunNavigation'
    ],
    (state) =>
      Boolean(
        state.automationsPageFocusTitleOnOpen ||
        state.automationsPageLocationRequest ||
        state.automationsPageBotFilterRequest ||
        state.pendingAutomationRunNavigation
      )
  )
  const [native, setNative] = useState(requested)
  useLayoutEffect(() => {
    if (requested) {
      if (getRoanUiState().panelOpen) {
        roanUi.closePanel()
      }
      setNative(true)
    }
  }, [requested])

  return (
    <div className="flex h-full min-h-0 flex-col bg-background text-foreground [--rail-page-gutter:24px]">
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
      {native ? (
        <div className="min-h-0 flex-1">
          <NativeAutomationsPage />
        </div>
      ) : (
        <PoolAutomationsPage key={identity} />
      )}
    </div>
  )
}
