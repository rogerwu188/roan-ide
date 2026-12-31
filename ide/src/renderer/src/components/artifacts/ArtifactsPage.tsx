import { ArtifactManagement, patchArtifact } from './artifact-management'
import { artifactName } from './artifact-display-labels'
import { Dialog, DialogContent, DialogTitle, DialogFooter } from '@/components/ui/dialog'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import type { ArtifactPatch } from '../../../../shared/artifacts/artifacts'
import { useRoanUi } from '../roan/roan-ui-state'
import {
  useRoanAuth,
  roanAuthIsConnected,
  refreshRoanAuth
} from '@/components/roan/roan-auth-state'
import { signInForSharing } from '@/components/roan/sharing-auth'
import { useMemo, useCallback, useEffect, useId, useRef, useState } from 'react'
import { useAppStoreKey } from '@/store/use-app-store-keys'
import { useTranslate } from '@/i18n/use-translate'
import { useRoanTeamFeatureBlocked } from '@/lib/roan-team-policy'
import { isImeOwnedKeyboardEvent } from '@/lib/text-input/ime/ime-composition-keyboard-event'
import { ROAN_CLOUD_TEAM_POLICY_FLAGS } from '../../../../shared/roan-profiles/roan-cloud-team-policy'
import { ArtifactCollection } from './ArtifactCollection'
import { RailPage } from '@/components/rail-page/RailPage'
import { RailPageHeader, RailPageRefreshButton } from '@/components/rail-page/RailPageHeader'
import { ArtifactDetailDrawer } from './ArtifactDetailDrawer'
import { ArtifactsPageSkeleton } from './ArtifactsPageSkeleton'
import {
  ArtifactsPageAuthState,
  ArtifactsPageEmptyState,
  ArtifactsPageErrorBanner
} from './ArtifactsPageStates'
import { useArtifactPagination } from './useArtifactPagination'
import { useArtifactDeletion } from './use-artifact-deletion'
import { ArtifactLiveRegion } from './ArtifactLiveRegion'
import { appStoreActions } from '@/store/actions'

/** Why after a frame: the pressed control (pill ×, Clear, Delete, a deleted row) unmounts on commit and
 * drops focus to body. Only then does focus move: to the Filters button, or to the page itself once the
 * list and its Filters button are gone (the last row was deleted). Focus anywhere else is left alone. */
function focusIfDropped(
  filterButtonRef: React.RefObject<HTMLButtonElement | null>,
  pageId: string
) {
  requestAnimationFrame(() => {
    const active = document.activeElement
    if (active && active !== document.body) {
      return
    }
    const filterButton = filterButtonRef.current
    const target = filterButton?.isConnected ? filterButton : document.getElementById(pageId)
    target?.focus({ preventScroll: true })
  })
}

export default function ArtifactsPage(): React.JSX.Element {
  const t = useTranslate()
  const closePage = appStoreActions.closeArtifactsPage
  const { status: authStatus } = useRoanAuth()
  const refreshAuth = refreshRoanAuth
  const openSettingsPage = appStoreActions.openSettingsPage
  const openSettingsTarget = appStoreActions.openSettingsTarget
  // Claim publishing is blocked only after settings load; sharing requires explicit capability opt-in.
  const publishingBlockedByTeam = useRoanTeamFeatureBlocked(
    ROAN_CLOUD_TEAM_POLICY_FLAGS.artifactSharing
  )
  const publishingBlocked = useAppStoreKey('settings', (settings) =>
    settings ? settings.artifactSharingEnabled !== true : false
  )
  const [selectedSlug, setSelectedSlug] = useState<string | null>(null)
  const [editing, setEditing] = useState<{
    id: string
    title: string
    owner: string | null
  } | null>(null)
  const [changing, setChanging] = useState(false)
  const { loginOpen } = useRoanUi()
  const signedIn = roanAuthIsConnected(authStatus)
  useEffect(() => {
    if (!signedIn) {
      void signInForSharing()
    }
  }, [signedIn])
  const needsReconnect = authStatus?.configured === true
  const {
    accountIdentity,
    artifacts,
    hasLoadedCurrentPage,
    error,
    loading,
    loadingMore,
    nextCursor,
    loadArtifacts,
    loadMoreArtifacts,
    replaceArtifact,
    removeArtifact,
    setError
  } = useArtifactPagination(authStatus, refreshAuth)
  const { deleteBusy, deletingSlugs, deleteArtifacts, deletedAnnouncement } = useArtifactDeletion({
    accountIdentity,
    refreshAuth,
    removeArtifact,
    setError
  })
  const change = useCallback(
    async (input: ArtifactPatch): Promise<boolean> => {
      if (changing || deleteBusy) {
        return false
      }
      setChanging(true)
      try {
        const item = await patchArtifact(input)
        if (!item) {
          return false
        }
        replaceArtifact(item)
        return true
      } finally {
        setChanging(false)
      }
    },
    [changing, deleteBusy, replaceArtifact]
  )
  const clearSelectionRef = useRef<(() => boolean) | null>(null)
  const filterButtonRef = useRef<HTMLButtonElement>(null)
  const pageId = useId()
  const restoreFocus = (): void => focusIfDropped(filterButtonRef, pageId)
  const selectedArtifact =
    selectedSlug === null
      ? null
      : (artifacts.find(({ artifact }) => artifact.slug === selectedSlug) ?? null)

  if (selectedSlug !== null && selectedArtifact === null) {
    // Drop a vanished selection during render so a later reload cannot reopen it.
    setSelectedSlug(null)
  }

  useEffect(() => {
    function onKeyDown(event: KeyboardEvent): void {
      if (
        editing ||
        loginOpen ||
        event.key !== 'Escape' ||
        event.defaultPrevented ||
        isImeOwnedKeyboardEvent(event)
      ) {
        return
      }
      const target = event.target
      if (!(target instanceof HTMLElement)) {
        return
      }
      if (target.dataset.escapeClearsValue === 'true') {
        return
      }
      if (
        target instanceof HTMLInputElement ||
        target instanceof HTMLTextAreaElement ||
        target instanceof HTMLSelectElement ||
        target.isContentEditable
      ) {
        event.preventDefault()
        target.blur()
        return
      }
      if (selectedSlug) {
        event.preventDefault()
        setSelectedSlug(null)
        return
      }
      if (clearSelectionRef.current?.()) {
        event.preventDefault()
        return
      }
      event.preventDefault()
      closePage()
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [closePage, selectedSlug, editing, loginOpen])

  // A true total only (D1 R6): every page is loaded, nothing is loading and the last load did not fail.
  const artifactCount =
    signedIn && hasLoadedCurrentPage && !loading && !error && !nextCursor ? artifacts.length : null
  const errorNotice = error ? (
    <ArtifactsPageErrorBanner
      error={error}
      loading={loading}
      onRetry={() => void loadArtifacts()}
    />
  ) : null

  const management = useMemo<React.ContextType<typeof ArtifactManagement>>(
    () => ({
      busy: changing || deleteBusy,
      canShare: !publishingBlocked && !publishingBlockedByTeam,
      change,
      rename: (item) =>
        setEditing({ id: item.artifact.slug, title: artifactName(item), owner: accountIdentity })
    }),
    [accountIdentity, changing, deleteBusy, publishingBlocked, publishingBlockedByTeam, change]
  )
  return (
    <ArtifactManagement.Provider value={management}>
      <RailPage as="main" id={pageId} tabIndex={-1} className="outline-none">
        <RailPageHeader
          title={t('auto.components.artifacts.ArtifactsPage.title', 'Artifacts')}
          count={artifactCount}
          actions={
            signedIn ? (
              <RailPageRefreshButton
                label={t('auto.components.artifacts.ArtifactsPage.refresh', 'Refresh')}
                busy={loading}
                onRefresh={() => void loadArtifacts()}
              />
            ) : null
          }
        />
        {!signedIn ? (
          <>
            {errorNotice}
            <ArtifactsPageAuthState needsReconnect={needsReconnect} />
          </>
        ) : loading && artifacts.length === 0 ? (
          <>
            {errorNotice}
            <ArtifactsPageSkeleton />
          </>
        ) : artifacts.length === 0 ? (
          <>
            {errorNotice}
            <ArtifactsPageEmptyState
              hasMore={Boolean(nextCursor)}
              loadingMore={loadingMore}
              publishingBlocked={publishingBlocked}
              publishingBlockedByTeam={publishingBlockedByTeam}
              onLoadMore={() => void loadMoreArtifacts()}
              onOpenArtifactsSettings={() => {
                openSettingsTarget({ pane: 'artifacts', repoId: null })
                openSettingsPage()
              }}
            />
          </>
        ) : (
          <ArtifactCollection
            artifacts={artifacts}
            deleteBusy={deleteBusy || changing}
            deletingSlugs={deletingSlugs}
            filterButtonRef={filterButtonRef}
            restoreFocus={restoreFocus}
            selectedSlug={selectedSlug}
            selectArtifact={setSelectedSlug}
            deleteArtifacts={deleteArtifacts}
            clearSelectionRef={clearSelectionRef}
            hasMore={Boolean(nextCursor)}
            loadingMore={loadingMore}
            loadMore={() => void loadMoreArtifacts()}
            notice={errorNotice}
          />
        )}

        {/* Page-level, not in the list: deleting the last artifact unmounts the list before this reads. */}
        <ArtifactLiveRegion
          message={
            deletedAnnouncement
              ? t(
                  'auto.components.artifacts.ArtifactsPage.deleted',
                  '{{count}} artifacts deleted',
                  {
                    count: deletedAnnouncement.count,
                    defaultValue_one: '{{count}} artifact deleted'
                  }
                )
              : ''
          }
          seq={deletedAnnouncement?.seq ?? 0}
        />
        <ArtifactDetailDrawer
          item={loginOpen ? null : selectedArtifact}
          deleting={selectedArtifact ? deletingSlugs.has(selectedArtifact.artifact.slug) : false}
          deleteDisabled={deleteBusy || changing}
          onClose={() => setSelectedSlug(null)}
          onClosed={restoreFocus}
          onDelete={(target) => void deleteArtifacts([target])}
        />
        {editing && editing.owner === accountIdentity && (
          <Dialog
            open={!loginOpen}
            onOpenChange={(open) => {
              if (!open && !changing) {
                setEditing(null)
              }
            }}
          >
            <DialogContent className="sm:max-w-md" aria-describedby={undefined}>
              <DialogTitle>{t('roan.renameArtifact', 'Rename artifact')}</DialogTitle>
              <form
                className="space-y-4"
                onSubmit={(event) => {
                  event.preventDefault()
                  const title = editing.title.trim()
                  if (title) {
                    void change({ id: editing.id, title }).then((saved) => {
                      if (saved) {
                        setEditing(null)
                      }
                    })
                  }
                }}
              >
                <Input
                  autoFocus
                  maxLength={512}
                  aria-label={t('roan.renameArtifact', 'Rename artifact')}
                  value={editing.title}
                  onChange={(event) => setEditing({ ...editing, title: event.target.value })}
                />
                <DialogFooter>
                  <Button
                    type="button"
                    variant="outline"
                    disabled={changing}
                    onClick={() => setEditing(null)}
                  >
                    {t('common.cancel', 'Cancel')}
                  </Button>
                  <Button type="submit" disabled={changing || !editing.title.trim()}>
                    {t('common.save', 'Save')}
                  </Button>
                </DialogFooter>
              </form>
            </DialogContent>
          </Dialog>
        )}
      </RailPage>
    </ArtifactManagement.Provider>
  )
}
