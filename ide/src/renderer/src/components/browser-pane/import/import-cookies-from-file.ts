import { toast } from 'sonner'
import { browserCookieImportFailureText } from '@/lib/browser/cookies/browser-cookie-import-error-copy'
import { emitBrowserCookieImportToast } from '@/lib/browser/cookies/browser-cookie-import-toast'
import { useAppStore } from '@/store/index'
import type { Translate } from '@/i18n/use-translate'
import type { BrowserDataImportDialogProps } from './use-browser-import-sources'
export async function importCookiesFromFile(
  profileId: string,
  pageRoute: BrowserDataImportDialogProps['pageRoute'],
  t: Translate
) {
  const fileResult = await useAppStore.getState().importCookiesToProfile(profileId, pageRoute)
  if (fileResult.ok) {
    emitBrowserCookieImportToast(
      fileResult.summary,
      t('browser.import.fileImported', 'Imported {{count}} cookies from file.', {
        count: fileResult.summary.importedCookies
      }),
      fileResult
    )
  } else if (fileResult.reason !== 'canceled') {
    toast.error(browserCookieImportFailureText(fileResult))
  }
}
