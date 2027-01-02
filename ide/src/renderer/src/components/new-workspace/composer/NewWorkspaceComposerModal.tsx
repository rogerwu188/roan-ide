import { Suspense } from 'react'
import { useAppStoreKey } from '@/store/use-app-store-keys'
import { appStoreActions } from '@/store/actions'
import type { ComposerModalData } from './composer-modal-data'
import { DirectWorkItemSetupDialog } from './composer-lazy-dialogs'
import { ComposerModalBody } from './NewWorkspaceComposerBody'
export default function NewWorkspaceComposerModal(): React.JSX.Element | null {
  const visible = useAppStoreKey('activeModal', (s) => s === 'new-workspace-composer')
  const modalData: ComposerModalData | undefined = useAppStoreKey('modalData')

  if (!visible) {
    return null
  }
  if (modalData?.directSetup) {
    return (
      <Suspense fallback={null}>
        <DirectWorkItemSetupDialog key={modalData.directSetup.id} request={modalData.directSetup} />
      </Suspense>
    )
  }

  return <ComposerModalBody modalData={modalData ?? {}} onClose={appStoreActions.closeModal} />
}
