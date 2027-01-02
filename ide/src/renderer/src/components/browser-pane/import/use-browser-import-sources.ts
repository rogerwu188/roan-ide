import { useAppStoreKey } from '@/store/use-app-store-keys'
import type { BrowserPageCookieImportRoute } from '@/store/slices/browser/browser-slice-contract'
import type {
  BrowserDataImportCategoryResults,
  BrowserDataImportSelection
} from '../../../../../shared/browser/import/browser-data-import-types'
import type {
  BrowserImportDestinationRoute,
  DetectedImportBrowser
} from './browser-data-import-model'
const EMPTY_BROWSERS: readonly DetectedImportBrowser[] = []

export type BrowserDataImportDialogProps = {
  open: boolean
  onOpenChange: (open: boolean) => void
  profileId: string
  /** Omit in Settings callers to read `detectedBrowsers` from the store only while open. */
  detectedBrowsers?: readonly DetectedImportBrowser[]
  detectedBrowsersLoaded?: boolean
  onFetchDetectedBrowsers?: () => void
  pageRoute?: BrowserPageCookieImportRoute
  /** Reads the opening page's site (registrable domain) once, offered as "only this site". */
  readPageSite?: () => string | null
  destinationRoute?: BrowserImportDestinationRoute
  initialCategories?: Partial<BrowserDataImportSelection>
  onImportCookieFile?: () => Promise<void> | void
  onCompleted?: (results: BrowserDataImportCategoryResults) => void
  /** Explicit connected element to focus when the dialog closes (for menu-item openers that unmount). */
  returnFocusRef?: React.RefObject<HTMLElement | null>
}

export function useBrowserImportSources(
  propBrowsers?: readonly DetectedImportBrowser[],
  propLoaded?: boolean
) {
  const storeBrowsers = useAppStoreKey('detectedBrowsers', (detectedBrowsers) =>
    propBrowsers ? null : detectedBrowsers
  )
  const storeLoaded = useAppStoreKey('detectedBrowsersLoaded', (detectedBrowsersLoaded) =>
    propBrowsers ? true : detectedBrowsersLoaded
  )
  const detectedBrowsers = propBrowsers ?? storeBrowsers ?? EMPTY_BROWSERS
  const detectedBrowsersLoaded = propLoaded ?? storeLoaded

  return { detectedBrowsers, detectedBrowsersLoaded }
}
