import type { PaneLinkTooltip } from '@/lib/pane-manager/terminal-links/pane-link-tooltip'
import { useLayoutEffect } from 'react'
import { useAppStoreKey } from '@/store/use-app-store-keys'
import { useNativeChatHoverPreview } from '@/components/native-chat/links/previews/use-native-chat-hover-preview'
import { probeWorkspacePortPageForTarget } from '@/lib/workspace-ports/workspace-port-scan-client'
import { LOCAL_EXECUTION_HOST_ID } from '../../../../../../shared/execution-host/execution-host'
import { isLoopbackHttpUrl } from '../../../../../../shared/workspace/ports/localhost-worktree-labels'
import { createPortal } from 'react-dom'
import { HoverCard, HoverCardContent, HoverCardTrigger } from '@/components/ui/hover-card'
import { NativeChatLinkPeekProvider } from '@/components/native-chat/links/previews/native-chat-link-peek-context'
import { previewableWebUrl } from '@/components/native-chat/links/previews/native-chat-web-link-preview'
import { useUrlPeekBody } from '@/components/native-chat/links/previews/use-url-peek-body'
import { CARD_OFFSET, WINDOW_MARGIN } from '@/components/native-chat/links/previews/link-peek-side'
import type { TerminalUrlPreview } from '@/lib/pane-manager/terminal-links/terminal-url-hover'

export default function TerminalUrlCard({
  preview,
  linkTooltip,
  worktreeId
}: {
  preview: TerminalUrlPreview
  linkTooltip: PaneLinkTooltip
  worktreeId: string
}): React.ReactNode {
  const loopback = isLoopbackHttpUrl(preview.href) ? new URL(preview.href) : null
  const enabled = useAppStoreKey(
    'settings',
    (settings) => settings?.nativeChatLinkPreviews !== false
  )
  if (
    loopback &&
    !loopback.username &&
    !loopback.password &&
    enabled &&
    (preview.hostId === LOCAL_EXECUTION_HOST_ID || preview.runtimeEnvironmentId)
  ) {
    return (
      <LoopbackCard key={preview.href} preview={preview} linkTooltip={linkTooltip} url={loopback} />
    )
  }
  // GitHub parsing drops credentials, so check the original destination before routing.
  if (!previewableWebUrl(preview.href)) {
    return null
  }
  return (
    <NativeChatLinkPeekProvider
      hostId={preview.hostId}
      fileLinkContext={{
        worktreeId,
        runtimeEnvironmentId: preview.runtimeEnvironmentId
      }}
    >
      <Card preview={preview} linkTooltip={linkTooltip} />
    </NativeChatLinkPeekProvider>
  )
}

type CardProps = { preview: TerminalUrlPreview; linkTooltip: PaneLinkTooltip }

function LoopbackCard({ url, ...props }: CardProps & { url: URL }): React.ReactNode {
  const environmentId = props.preview.runtimeEnvironmentId
  // Probe only the listener's root on the terminal's host. Never fetch a printed path or query.
  const { state } = useNativeChatHoverPreview(
    url.origin,
    () => null,
    () =>
      probeWorkspacePortPageForTarget(
        environmentId ? { kind: 'environment', environmentId } : { kind: 'local' },
        {
          host: url.hostname,
          port: url.port ? Number(url.port) : url.protocol === 'https:' ? 443 : 80,
          protocol: url.protocol === 'https:' ? 'https' : 'http'
        }
      )
  )
  if (state.status !== 'ready' || state.value.kind !== 'page') {
    return null
  }
  const { title, faviconDataUrl } = state.value
  return (
    <CardFrame
      {...props}
      body={
        <div className="flex flex-col gap-1.5">
          <div className="flex items-center gap-1.5 text-xs text-muted-foreground">
            {faviconDataUrl && <img src={faviconDataUrl} alt="" className="size-3.5 rounded-sm" />}
            {url.host}
          </div>
          <div className="line-clamp-2 text-sm font-semibold">{title || url.pathname}</div>
        </div>
      }
    />
  )
}

function Card(props: CardProps): React.ReactNode {
  const body = useUrlPeekBody(props.preview.href)
  return <CardFrame {...props} body={body} />
}

function CardFrame({
  preview,
  linkTooltip,
  body
}: CardProps & { body: React.ReactNode }): React.ReactNode {
  const { left, top, height, href, contentRef } = preview
  const hasBody = Boolean(body)
  useLayoutEffect(() => (hasBody ? linkTooltip.cover() : undefined), [hasBody, linkTooltip])
  if (!body) {
    return null
  }
  return (
    <HoverCard
      open
      onOpenChange={(open) => {
        if (!open) {
          preview.dismiss()
        }
      }}
      closeDelay={120}
    >
      {createPortal(
        <HoverCardTrigger asChild>
          <span aria-hidden className="pointer-events-none fixed" style={{ left, top, height }} />
        </HoverCardTrigger>,
        document.body
      )}
      <HoverCardContent
        side={top + height / 2 < window.innerHeight / 2 ? 'bottom' : 'top'}
        sideOffset={CARD_OFFSET}
        collisionPadding={WINDOW_MARGIN}
        onPointerEnter={preview.keepOpen}
        onPointerLeave={(event) => {
          if (event.currentTarget.querySelector(':focus-visible')) {
            event.preventDefault()
          }
        }}
        onBlur={(event) => {
          if (!event.currentTarget.contains(event.relatedTarget)) {
            preview.dismiss()
          }
        }}
        className="flex max-h-(--radix-hover-card-content-available-height) w-96 max-w-[calc(100vw-1rem)] flex-col"
      >
        <div
          ref={contentRef}
          role="region"
          aria-label={href}
          tabIndex={-1}
          className="scrollbar-sleek -m-4 min-h-0 overflow-y-auto rounded-md p-4 focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring focus-visible:outline-none"
          onClickCapture={(event) => {
            // Retry disappears on success. Keep keyboard focus on the result.
            if (event.detail === 0) {
              event.currentTarget.focus({ preventScroll: true })
            }
          }}
        >
          {body}
        </div>
      </HoverCardContent>
    </HoverCard>
  )
}
