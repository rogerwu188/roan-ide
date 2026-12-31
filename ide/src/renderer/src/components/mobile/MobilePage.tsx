import '@/assets/mobile-page.css'
import {
  isRailDestinationShown,
  setRailDestinationShown
} from '@/components/app-rail/app-rail-destinations'
import { useAppStoreFields } from '@/store/use-app-store-keys'
import { appStoreActions } from '@/store/actions'
import { useMobilePageEscape } from './use-mobile-page-escape'
import { MobilePageToolbar } from './MobilePageToolbar'
import { PhoneConversation } from './PhoneConversation'

export default function MobilePage(): React.JSX.Element {
  const close = appStoreActions.closeMobilePage
  useMobilePageEscape(close)
  const shown = useAppStoreFields(['settings', 'appRailPreview'], (state) =>
    isRailDestinationShown(state, 'mobile')
  )
  return (
    <div className="mobile-page-root scrollbar-sleek">
      <MobilePageToolbar
        showMobileButton={shown}
        onClose={close}
        onToggleMobileSidebarButton={() => setRailDestinationShown('mobile', !shown)}
      />
      <div className="mx-auto max-w-lg p-6">
        <PhoneConversation />
      </div>
    </div>
  )
}
