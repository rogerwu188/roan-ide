import { patchArtifact } from './artifact-management'
import { useRoanAuth, roanAuthIsConnected } from '@/components/roan/roan-auth-state'
import { signInForSharing, sharingAccount } from '@/components/roan/sharing-auth'
import { useEffect, useRef, useState, type RefObject } from 'react'
import { ArrowRight, Loader2, Share2 } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Popover, PopoverAnchor, PopoverContent, PopoverTrigger } from '@/components/ui/popover'
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'
import { useTranslate } from '@/i18n/use-translate'
import { cn } from '@/lib/class-names'
import { useAppStoreKey } from '@/store/use-app-store-keys'
import { useRoanTeamFeatureBlocked } from '@/lib/roan-team-policy'
import { ROAN_CLOUD_TEAM_POLICY_FLAGS } from '../../../../shared/roan-profiles/roan-cloud-team-policy'
import { ArtifactPublishedLinkPanel } from './ArtifactPublishedLinkPanel'
import { usePublishedArtifactLink } from './use-published-artifact-link'
import {
  publishArtifactFromSurface,
  type ArtifactRequestSource,
  type PreparedArtifactRequest
} from './artifact-publish-flow'
import { appStoreActions } from '@/store/actions'

export function ArtifactPublishButton({
  sourceKey,
  createRequest,
  className,
  variant = 'ghost',
  size = 'icon-sm',
  disabled,
  anchorRef,
  open: controlledOpen,
  onOpenChange
}: {
  sourceKey: string
  createRequest: ArtifactRequestSource
  className?: string
  /** For a toolbar whose other buttons use a different style. */
  variant?: React.ComponentProps<typeof Button>['variant']
  size?: React.ComponentProps<typeof Button>['size']
  disabled?: boolean
} & (
  | { anchorRef?: never; open?: never; onOpenChange?: never }
  | {
      anchorRef?: RefObject<HTMLButtonElement | null>
      open: boolean
      onOpenChange: (open: boolean) => void
    }
)): React.JSX.Element {
  const t = useTranslate()
  const [ownOpen, setOwnOpen] = useState(false)
  const open = controlledOpen ?? ownOpen
  const setOpen = onOpenChange ?? setOwnOpen
  const [publishing, setPublishing] = useState(false)
  // A read whose notice the sharer has to see before it goes out.
  const [heldFor, setHeldFor] = useState<{
    sourceKey: string
    prepared: PreparedArtifactRequest
  } | null>(null)
  // Only for the source it was read from: a surface that moved on to another file drops it.
  const held = heldFor?.sourceKey === sourceKey && open ? heldFor.prepared : null
  const setHeld = (prepared: PreparedArtifactRequest | null): void =>
    setHeldFor(prepared ? { sourceKey, prepared } : null)
  const popoverContentRef = useRef<HTMLDivElement>(null)
  const dismissedByExternalFocusRef = useRef(false)
  const { status: authStatus } = useRoanAuth()
  const openSettingsPage = appStoreActions.openSettingsPage
  const openSettingsTarget = appStoreActions.openSettingsTarget
  const settings = useAppStoreKey('settings')
  const signedIn = roanAuthIsConnected(authStatus)
  const teamBlocked = useRoanTeamFeatureBlocked(ROAN_CLOUD_TEAM_POLICY_FLAGS.artifactSharing)
  const sharingEnabled = !teamBlocked && settings?.artifactSharingEnabled === true
  const accountKey = sharingAccount(authStatus)
  const { lookupKey, currentLookup, setLinkLookup, retryLookup } = usePublishedArtifactLink(
    sourceKey,
    accountKey,
    open
  )
  const checkingLink =
    signedIn && currentLookup?.status !== 'loaded' && currentLookup?.status !== 'error'
  const publishedLink = currentLookup?.status === 'loaded' ? currentLookup.shareUrl : null
  const busy = publishing
  const blocked = disabled || busy

  // Why: out-of-process <webview> and <iframe> clicks bypass Radix's document pointerdown outside-dismiss.
  useEffect(() => {
    if (!open || busy) {
      return
    }
    dismissedByExternalFocusRef.current = false
    const isEmbeddedPageElement = (target: EventTarget | null): boolean =>
      target instanceof HTMLElement && (target.tagName === 'WEBVIEW' || target.tagName === 'IFRAME')
    const dismiss = (): void => {
      dismissedByExternalFocusRef.current = true
      setOpen(false)
    }
    const handleWindowBlur = (): void => {
      if (isEmbeddedPageElement(document.activeElement)) {
        dismiss()
      }
    }
    const handleFocusIn = (event: FocusEvent): void => {
      if (isEmbeddedPageElement(event.target)) {
        dismiss()
      }
    }
    window.addEventListener('blur', handleWindowBlur)
    document.addEventListener('focusin', handleFocusIn, true)
    return () => {
      window.removeEventListener('blur', handleWindowBlur)
      document.removeEventListener('focusin', handleFocusIn, true)
    }
  }, [busy, open, setOpen])

  const publish = async (): Promise<void> => {
    if (blocked || !sharingEnabled) {
      return
    }
    setPublishing(true)
    try {
      const confirmed = held
      setHeld(null)
      const result = confirmed
        ? await publishArtifactFromSurface(async () => confirmed.request)
        : await publishArtifactFromSurface(createRequest, setHeld)
      if (result) {
        if (lookupKey) {
          setLinkLookup({
            key: lookupKey,
            status: 'loaded',
            slug: result.item.artifact.slug,
            shareUrl: result.item.shareUrl
          })
        }
      }
    } finally {
      setPublishing(false)
    }
  }

  const toggle = async (): Promise<void> => {
    if (!currentLookup?.slug || !lookupKey || busy) {
      return
    }
    setPublishing(true)
    try {
      const item = await patchArtifact({ id: currentLookup.slug, public: !publishedLink })
      if (item) {
        setLinkLookup({
          key: lookupKey,
          status: 'loaded',
          slug: item.artifact.slug,
          shareUrl: item.shareUrl
        })
      }
    } finally {
      setPublishing(false)
    }
  }
  const openArtifactsSettings = (): void => {
    setOpen(false)
    openSettingsTarget({ pane: 'artifacts', repoId: null })
    openSettingsPage()
  }

  const label = t('auto.components.artifacts.ArtifactPublishButton.a4a49da6af', 'Publish artifact')
  return (
    <Popover
      open={open}
      onOpenChange={(nextOpen) => {
        if (!busy) {
          setHeld(null)
          setOpen(nextOpen)
        }
      }}
    >
      {anchorRef ? (
        <PopoverAnchor
          // oxlint-disable-next-line typescript/consistent-type-assertions -- SAFETY: DOM refs are transiently null before mount, though Radix's virtualRef type omits that lifecycle state.
          virtualRef={anchorRef as RefObject<HTMLButtonElement>}
        />
      ) : (
        <Tooltip>
          <TooltipTrigger asChild>
            <PopoverTrigger asChild>
              <Button
                type="button"
                variant={variant}
                size={size}
                className={cn('shrink-0', className)}
                disabled={blocked}
                aria-label={label}
              >
                {publishing ? <Loader2 className="animate-spin" /> : <Share2 />}
              </Button>
            </PopoverTrigger>
          </TooltipTrigger>
          <TooltipContent side="bottom" sideOffset={4}>
            {label}
          </TooltipContent>
        </Tooltip>
      )}

      <PopoverContent
        ref={popoverContentRef}
        tabIndex={-1}
        align="end"
        sideOffset={6}
        className="w-80 p-0"
        onOpenAutoFocus={(event) => {
          event.preventDefault()
          popoverContentRef.current?.focus({ preventScroll: true })
        }}
        onCloseAutoFocus={(event) => {
          if (dismissedByExternalFocusRef.current) {
            dismissedByExternalFocusRef.current = false
            event.preventDefault()
            return
          }
          if (!anchorRef) {
            return
          }
          event.preventDefault()
          anchorRef.current?.focus({ preventScroll: true })
        }}
      >
        <div className="space-y-1 border-b border-border/60 px-4 py-3.5">
          <h3 className="text-sm font-semibold">
            {t('auto.components.artifacts.ArtifactPublishButton.confirmTitle', 'Publish artifact')}
          </h3>
          <p className="text-xs leading-5 text-muted-foreground">
            {publishedLink
              ? t(
                  'auto.components.artifacts.ArtifactPublishButton.publishedDescription',
                  'Anyone with this link can view the shared file.'
                )
              : t(
                  'auto.components.artifacts.ArtifactPublishButton.confirmDescription',
                  'Only you can view this artifact until you generate a public link.'
                )}
          </p>
        </div>

        <div className="space-y-3 p-4">
          {!signedIn ? (
            <div className="flex items-center justify-between gap-3">
              <div className="min-w-0 space-y-0.5">
                <p className="text-xs font-medium">
                  {t(
                    'auto.components.artifacts.ArtifactPublishButton.accountTitle',
                    'ROAN OS account'
                  )}
                </p>
                <p className="text-[11px] leading-4 text-muted-foreground">
                  {t(
                    'auto.components.artifacts.ArtifactPublishButton.accountDescription',
                    'Sign in to create and manage this link.'
                  )}
                </p>
              </div>
              <Button variant="outline" size="xs" onClick={() => void signInForSharing()}>
                {authStatus?.configured === true
                  ? t(
                      'auto.components.artifacts.ArtifactPublishButton.signInAgain',
                      'Sign in again'
                    )
                  : t('auto.components.artifacts.ArtifactPublishButton.signIn', 'Sign in')}
              </Button>
            </div>
          ) : null}

          {!sharingEnabled ? (
            <div className={cn('space-y-2', !signedIn && 'border-t border-border/60 pt-3')}>
              <div className="space-y-0.5">
                <p className="text-xs font-medium">
                  {teamBlocked
                    ? t(
                        'settings.artifacts.teamDisabled',
                        'Artifact sharing is turned off by your team.'
                      )
                    : t(
                        'auto.components.artifacts.ArtifactPublishButton.publishingOffTitle',
                        'Artifact sharing is off'
                      )}
                </p>
                {!teamBlocked && (
                  <p className="text-[11px] leading-4 text-muted-foreground">
                    {t(
                      'auto.components.artifacts.ArtifactPublishButton.publishingOffDescription',
                      'Learn about public links and enable sharing in Settings.'
                    )}
                  </p>
                )}
              </div>
              <Button
                type="button"
                variant="outline"
                size="sm"
                className="w-full"
                onClick={openArtifactsSettings}
              >
                {t(
                  'auto.components.artifacts.ArtifactPublishButton.openSettings',
                  'Open Artifacts settings'
                )}
                <ArrowRight />
              </Button>
            </div>
          ) : null}

          {checkingLink ? (
            <div className="flex items-center justify-center gap-2 py-2 text-xs text-muted-foreground">
              <Loader2 className="size-3.5 animate-spin" />
              {t(
                'auto.components.artifacts.ArtifactPublishButton.checkingLink',
                'Checking for an existing link…'
              )}
            </div>
          ) : currentLookup?.status === 'error' ? (
            <div className="space-y-2">
              <p className="text-xs leading-5 text-muted-foreground">
                {t(
                  'auto.components.artifacts.ArtifactPublishButton.checkFailed',
                  'Could not check for an existing link.'
                )}
              </p>
              <Button
                type="button"
                variant="outline"
                size="sm"
                className="w-full"
                onClick={retryLookup}
              >
                {t('auto.components.artifacts.ArtifactPublishButton.tryAgain', 'Try again')}
              </Button>
            </div>
          ) : held ? (
            <div className="space-y-2">
              <p className="text-xs leading-5 text-muted-foreground">{held.notice}</p>
              <Button
                type="button"
                size="sm"
                className="w-full"
                disabled={!sharingEnabled || busy}
                onClick={() => void publish()}
              >
                {publishing ? <Loader2 className="animate-spin" /> : <Share2 />}
                {t('auto.components.artifacts.ArtifactPublishButton.shareAnyway', 'Publish anyway')}
              </Button>
            </div>
          ) : publishedLink ? (
            <>
              <ArtifactPublishedLinkPanel
                key={publishedLink}
                shareUrl={publishedLink}
                publishing={publishing}
                sharingEnabled={sharingEnabled}
                onUpdate={() => void publish()}
              />
              <Button
                size="sm"
                className="w-full"
                variant="outline"
                disabled={busy}
                onClick={() => void toggle()}
              >
                {t('roan.stopArtifactSharing', 'Disable public link')}
              </Button>
            </>
          ) : (
            <>
              <Button
                type="button"
                size="sm"
                className="w-full"
                disabled={!sharingEnabled || busy}
                onClick={() => void publish()}
              >
                {publishing ? <Loader2 className="animate-spin" /> : <Share2 />}
                {currentLookup?.slug
                  ? t('roan.updateArtifact', 'Update artifact')
                  : t('roan.publishArtifact', 'Publish artifact')}
              </Button>
              {currentLookup?.slug && (
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  className="w-full"
                  disabled={!sharingEnabled || busy}
                  onClick={() => void toggle()}
                >
                  {t(
                    'auto.components.artifacts.ArtifactPublishButton.sharePublicLink',
                    'Generate link'
                  )}
                </Button>
              )}
            </>
          )}
        </div>
      </PopoverContent>
    </Popover>
  )
}
