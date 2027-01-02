import type { ReactNode } from 'react'
import { TooltipProvider } from '@/components/ui/tooltip'
import { ConfirmationDialogProvider } from '@/components/dismiss/confirmation/confirmation-dialog'
import { LinkRoutingPreferenceDialogProvider } from '@/components/link-actions/link-routing-preference-dialog'

// Portals inherit context from their React parent, but sibling surfaces and separate windows don't.
export function WindowProviders({ children }: { children: ReactNode }): React.JSX.Element {
  return (
    <TooltipProvider>
      <ConfirmationDialogProvider>
        <LinkRoutingPreferenceDialogProvider>{children}</LinkRoutingPreferenceDialogProvider>
      </ConfirmationDialogProvider>
    </TooltipProvider>
  )
}
