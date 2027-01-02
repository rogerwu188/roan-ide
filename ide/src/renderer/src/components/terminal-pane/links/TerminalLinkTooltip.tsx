import { useEffect, useSyncExternalStore } from 'react'
import { createPortal } from 'react-dom'
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'
import type { PaneLinkTooltip } from '@/lib/pane-manager/terminal-links/pane-link-tooltip'

export function TerminalLinkTooltip({ tooltip }: { tooltip: PaneLinkTooltip }): React.ReactNode {
  const view = useSyncExternalStore(tooltip.subscribe, tooltip.getView)
  // A hidden pane must not bring its old tooltip back when it is shown again.
  useEffect(() => tooltip.dismiss, [tooltip])
  if (!view) {
    return null
  }
  const { text, left, top, height, preview } = view
  return (
    <Tooltip
      open
      onOpenChange={(open) => {
        if (!open) {
          tooltip.dismiss()
        }
      }}
    >
      {createPortal(
        <TooltipTrigger asChild>
          <span aria-hidden className="pointer-events-none fixed" style={{ left, top, height }} />
        </TooltipTrigger>,
        document.body
      )}
      <TooltipContent
        side="top"
        sideOffset={4}
        collisionPadding={8}
        wrap="normal"
        variant={preview ? 'tab-preview' : 'default'}
        className={preview ? 'w-96 break-all' : 'max-w-[min(40rem,calc(100vw-1rem))] break-all'}
      >
        {preview?.kind === 'image' && (
          <img src={preview.src} alt="" className="mb-2 max-h-48 w-full object-contain" />
        )}
        {preview?.kind === 'text' && (
          <pre className="mb-2 overflow-hidden font-mono text-xs whitespace-pre">
            {preview.text}
          </pre>
        )}
        {text}
      </TooltipContent>
    </Tooltip>
  )
}
