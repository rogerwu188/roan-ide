import { useEffect } from 'react'
import { useAppStore } from '@/store'
import { WindowProviders } from '@/app-shell/WindowProviders'
import { RoanRoot } from './RoanRoot'
import { RoanBootScreen } from './RoanLoginGate'
import { initRoanAuth, useRoanAuth } from './roan-auth-state'

export function RoanDesktopGate({ children }: { children: React.ReactNode }): React.JSX.Element {
  const auth = useRoanAuth()
  useEffect(() => {
    // Workspace hydration runs only after the sign-in gate opens.
    if (!useAppStore.getState().settings) {
      try {
        const settings = window.api.settings?.getSync?.()
        if (settings) {
          useAppStore.setState({ settings })
        }
      } catch (error) {
        console.warn('[i18n] Could not read sign-in language', error)
      }
    }
    initRoanAuth()
  }, [])
  if (auth.loading) {
    return <RoanBootScreen />
  }
  return (
    <WindowProviders>
      {children}
      <RoanRoot />
    </WindowProviders>
  )
}
