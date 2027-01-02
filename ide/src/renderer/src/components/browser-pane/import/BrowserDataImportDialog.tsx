import { importCookiesFromFile } from './import-cookies-from-file'
import { createNonSecureContextUuid } from '../../../../../shared/identifiers/non-secure-context-uuid'
import { useEffect, useId, useMemo, useRef, useState } from 'react'
import { FileUp, Loader2 } from 'lucide-react'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle
} from '@/components/ui/dialog'
import { useMountedRef } from '@/hooks/useMountedRef'
import { useTranslate } from '@/i18n/use-translate'
import { useAppStore } from '@/store/index'
import type {
  BrowserImportProgress,
  BrowserImportCategory,
  BrowserDataImportCategoryResults,
  BrowserDataImportSelection
} from '../../../../../shared/browser/import/browser-data-import-types'
import { BrowserCookieImportSitePicker } from './BrowserCookieImportSitePicker'
import { useBrowserCookieImportSiteScope } from './browser-cookie-import-site-scope'
import { BrowserDataImportCategoryList } from './BrowserDataImportCategoryList'
import { BrowserDataImportResultsCard } from './BrowserDataImportResultsCard'
import { BrowserDataImportSourceSelect } from './BrowserDataImportSourceSelect'
import {
  DEFAULT_BROWSER_IMPORT_SELECTION,
  buildBrowserImportSourceOptions,
  defaultBrowserImportSourceOption,
  effectiveImportCategories,
  failedCategoriesFromResults,
  hasAnyCategorySelected,
  supportsChromiumOnlyCategories,
  type BrowserImportRun,
  type BrowserImportSourceOption
} from './browser-data-import-model'
import { runBrowserDataImport } from './browser-data-import-runner'

import {
  useBrowserImportSources,
  type BrowserDataImportDialogProps
} from './use-browser-import-sources'
export type { BrowserDataImportDialogProps } from './use-browser-import-sources'
type DialogPhase = 'configure' | 'importing' | 'complete'

/** Returns null while closed so tabs, new-tab hints, and profile rows carry zero idle dialog cost. */
export function BrowserDataImportDialog(
  props: BrowserDataImportDialogProps
): React.JSX.Element | null {
  return props.open ? <BrowserDataImportDialogOpen {...props} /> : null
}

function BrowserDataImportDialogOpen({
  onOpenChange,
  profileId,
  detectedBrowsers: propBrowsers,
  detectedBrowsersLoaded: propLoaded,
  onFetchDetectedBrowsers,
  pageRoute,
  readPageSite,
  destinationRoute,
  initialCategories,
  onImportCookieFile,
  onCompleted,
  returnFocusRef
}: BrowserDataImportDialogProps): React.JSX.Element {
  const t = useTranslate()
  const mountedRef = useMountedRef()
  const idPrefix = useId()
  const [opener] = useState<HTMLElement | null>(() =>
    document.activeElement instanceof HTMLElement ? document.activeElement : null
  )

  const { detectedBrowsers, detectedBrowsersLoaded } = useBrowserImportSources(
    propBrowsers,
    propLoaded
  )
  const route = pageRoute && pageRoute.kind !== 'local' ? pageRoute : destinationRoute
  const cookiesOnlyRemote = route?.kind === 'client-host' || route?.kind === 'remote-runtime'
  const sshTargetId = route?.kind === 'ssh' ? route.sshTargetId : undefined
  const remoteHostLabel = route && route.kind !== 'local' ? route.hostLabel : null

  const options = useMemo(
    () => buildBrowserImportSourceOptions(detectedBrowsers),
    [detectedBrowsers]
  )

  const [selectedKey, setSelectedKey] = useState<string>('')
  const [selection, setSelection] = useState<BrowserDataImportSelection>(() => ({
    ...DEFAULT_BROWSER_IMPORT_SELECTION,
    ...initialCategories
  }))
  const [phase, setPhase] = useState<DialogPhase>('configure')
  const [activeCategories, setActiveCategories] = useState<BrowserDataImportSelection>(
    DEFAULT_BROWSER_IMPORT_SELECTION
  )
  const pending = useRef<{ id: string; cancelled: boolean } | null>(null)
  const [cancelled, setCancelled] = useState(false)
  const [progress, setProgress] = useState<
    Partial<Record<BrowserImportCategory, BrowserImportProgress['status']>>
  >({})
  useEffect(
    () => () => {
      const run = pending.current
      if (run) {
        void window.api.browser.cancelDataImport(run.id).catch(() => {})
      }
    },
    []
  )
  const [results, setResults] = useState<BrowserDataImportCategoryResults | null>(null)
  // Retry reuses the source and sites of the run it retries, even if the source list changed.
  const [activeRun, setActiveRun] = useState<BrowserImportRun | null>(null)
  const [historyMergedCount, setHistoryMergedCount] = useState<number | null>(null)
  const [topError, setTopError] = useState<string | null>(null)

  const fetchCallbackRef = useRef(onFetchDetectedBrowsers)

  useEffect(() => {
    if (fetchCallbackRef.current) {
      fetchCallbackRef.current()
    } else {
      void useAppStore.getState().fetchDetectedBrowsers()
    }
  }, [])

  const selectedOption =
    phase === 'importing' && activeRun
      ? activeRun.source
      : (options.find((opt) => opt.key === selectedKey) ??
        defaultBrowserImportSourceOption(detectedBrowsers, options))
  const supportsChromium = selectedOption
    ? supportsChromiumOnlyCategories(selectedOption.browserFamily)
    : false
  const effectiveSelection = effectiveImportCategories(
    selection,
    selectedOption?.browserFamily ?? null,
    cookiesOnlyRemote
  )
  const siteScope = useBrowserCookieImportSiteScope(readPageSite, selectedOption?.key ?? null)
  const chosenSites = siteScope.sites(effectiveSelection.cookies)
  const canImport = Boolean(
    selectedOption &&
    hasAnyCategorySelected(effectiveSelection) &&
    (chosenSites === undefined || chosenSites.length > 0)
  )
  const retrySelection = failedCategoriesFromResults(results)
  const hasRetryableError = Object.values(retrySelection).filter(Boolean).length > 1

  const closeIfIdle = (nextOpen: boolean): void => {
    if (nextOpen || phase !== 'importing') {
      onOpenChange(nextOpen)
    }
  }

  const summarySource = activeRun?.source ?? selectedOption

  const runCategories = async (
    categoriesToRun: BrowserDataImportSelection,
    source: BrowserImportSourceOption | null,
    sites: string[] | undefined
  ): Promise<void> => {
    if (pending.current || !source || !hasAnyCategorySelected(categoriesToRun)) {
      return
    }
    const run = { id: createNonSecureContextUuid(), cancelled: false }
    pending.current = run
    setCancelled(false)
    setProgress(cookiesOnlyRemote ? { cookies: 'running' } : {})
    const unsubscribe = window.api.browser.onImportProgress(({ runId, category, status }) => {
      if (runId === run.id && mountedRef.current) {
        setProgress((prev) => ({ ...prev, [category]: status }))
      }
    })
    setActiveRun({ source, sites })
    setPhase('importing')
    setActiveCategories(categoriesToRun)
    setTopError(null)

    try {
      const outcome = await runBrowserDataImport({
        profileId,
        runId: run.id,
        option: source,
        categoriesToRun,
        existingResults: results,
        existingHistoryMergedCount: historyMergedCount,
        pageRoute,
        sshTargetId,
        cookiesOnlyRemote,
        sites: categoriesToRun.cookies ? sites : undefined
      })
      if (!mountedRef.current) {
        return
      }
      setResults(outcome.results)
      setHistoryMergedCount(outcome.historyMergedCount)
      setPhase('complete')
      onCompleted?.(outcome.results)
    } catch (error) {
      if (!mountedRef.current) {
        return
      }
      if (!run.cancelled) {
        setTopError(error instanceof Error && error.message ? error.message : String(error))
      }
      setPhase(results ? 'complete' : 'configure')
    } finally {
      pending.current = null
      unsubscribe()
    }
  }

  const handleImportFile = async (): Promise<void> => {
    if (onImportCookieFile) {
      closeIfIdle(false)
      await onImportCookieFile()
      return
    }
    closeIfIdle(false)
    await importCookiesFromFile(profileId, pageRoute, t)
  }

  return (
    <Dialog open onOpenChange={closeIfIdle}>
      <DialogContent
        className="sm:max-w-md"
        data-testid="browser-data-import-dialog"
        scrollable
        busy={phase === 'importing'}
        showCloseButton={phase !== 'importing'}
        onCloseAutoFocus={(event) => {
          const target = returnFocusRef?.current?.isConnected
            ? returnFocusRef.current
            : opener?.isConnected
              ? opener
              : null
          if (target) {
            event.preventDefault()
            target.focus()
          }
        }}
      >
        {phase === 'complete' && results ? (
          <>
            <DialogHeader>
              <DialogTitle>
                {cancelled
                  ? t('importSteps.cancelled', 'Import canceled')
                  : t('browser.import.completeTitle', 'Import complete')}
              </DialogTitle>
              <DialogDescription>
                {summarySource
                  ? t('browser.import.completeSubtitle', 'Summary for {{browser}}', {
                      browser: summarySource.browserLabel
                    })
                  : t('browser.import.completeSubtitleGeneric', 'Review the import results below')}
              </DialogDescription>
            </DialogHeader>
            {topError ? <p className="text-xs text-destructive wrap-anywhere">{topError}</p> : null}
            <BrowserDataImportResultsCard
              results={results}
              historyMergedCount={historyMergedCount}
              onRetry={(category) =>
                void runCategories(
                  {
                    passwords: false,
                    cookies: false,
                    history: false,
                    extensions: false,
                    [category]: true
                  },
                  summarySource,
                  activeRun?.sites
                )
              }
            />
            <DialogFooter>
              {hasRetryableError ? (
                <Button
                  type="button"
                  variant="secondary"
                  size="sm"
                  onClick={() =>
                    void runCategories(retrySelection, summarySource, activeRun?.sites)
                  }
                >
                  {t('browser.import.retry', 'Retry')}
                </Button>
              ) : null}
              <Button type="button" size="sm" onClick={() => closeIfIdle(false)}>
                {t('browser.import.done', 'Done')}
              </Button>
            </DialogFooter>
          </>
        ) : (
          <>
            <DialogHeader>
              <DialogTitle>{t('browser.import.title', 'Import from your browser')}</DialogTitle>
              <DialogDescription>
                {t('browser.import.subtitle', 'Choose data to bring over to the built-in browser')}
              </DialogDescription>
            </DialogHeader>

            <div className="space-y-3">
              <BrowserDataImportSourceSelect
                options={options}
                selectedOption={selectedOption}
                detectedBrowsersLoaded={detectedBrowsersLoaded}
                disabled={phase === 'importing'}
                onSelectKey={setSelectedKey}
              />

              <BrowserDataImportCategoryList
                idPrefix={idPrefix}
                hasSource={Boolean(selectedOption)}
                supportsChromium={supportsChromium}
                cookiesOnlyRemote={cookiesOnlyRemote}
                cookiesHostLabel={remoteHostLabel}
                importing={phase === 'importing'}
                effectiveSelection={phase === 'importing' ? activeCategories : effectiveSelection}
                activeCategories={activeCategories}
                progress={progress}
                onToggle={(category, next) =>
                  setSelection((prev) => ({ ...prev, [category]: next }))
                }
                cookiesDetail={
                  selectedOption ? (
                    <BrowserCookieImportSitePicker
                      key={selectedOption.key}
                      source={selectedOption}
                      environmentId={route?.kind === 'remote-runtime' ? route.environmentId : null}
                      siteScope={siteScope}
                      disabled={phase === 'importing'}
                    />
                  ) : null
                }
                cookiesSummary={
                  siteScope.scope.mode === 'chosen'
                    ? t('browser.cookieRefresh.rowSiteCount', '{{count}} sites', {
                        count: siteScope.scope.sites.length,
                        defaultValue_one: '{{count}} site'
                      })
                    : ((siteScope.scope.mode === 'page' ? siteScope.pageSite : null) ??
                      t('browser.import.sites.all', 'All sites'))
                }
              />

              {topError ? (
                <p className="text-xs text-destructive wrap-anywhere">{topError}</p>
              ) : null}
            </div>

            <DialogFooter className="flex-row items-center justify-between sm:justify-between">
              <Button
                type="button"
                variant="ghost-muted"
                size="xs"
                disabled={phase === 'importing'}
                onClick={() => void handleImportFile()}
              >
                <FileUp className="size-3.5" />
                {t('browser.import.fromFile', 'Cookie file…')}
              </Button>
              <div className="flex items-center gap-2">
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  disabled={phase === 'importing' && (cancelled || cookiesOnlyRemote)}
                  onClick={() => {
                    const op = pending.current
                    if (!op) {
                      closeIfIdle(false)
                      return
                    }
                    op.cancelled = true
                    setCancelled(true)
                    void window.api.browser.cancelDataImport(op.id).catch(() => {
                      op.cancelled = false
                      setCancelled(false)
                    })
                  }}
                >
                  {t('browser.import.cancel', 'Cancel')}
                </Button>
                <Button
                  type="button"
                  size="sm"
                  autoFocus
                  disabled={!canImport || phase === 'importing'}
                  onClick={() =>
                    void runCategories(effectiveSelection, selectedOption, chosenSites)
                  }
                >
                  {phase === 'importing' ? (
                    <>
                      <Loader2 className="size-3.5 animate-spin motion-reduce:animate-none" />
                      {cancelled
                        ? t('importSteps.stopping', 'Canceling…')
                        : t('browser.import.importing', 'Importing…')}
                    </>
                  ) : (
                    t('browser.import.submit', 'Import')
                  )}
                </Button>
              </div>
            </DialogFooter>
          </>
        )}
      </DialogContent>
    </Dialog>
  )
}
