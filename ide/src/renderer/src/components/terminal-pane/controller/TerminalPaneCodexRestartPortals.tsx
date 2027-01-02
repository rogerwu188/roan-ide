import { RecoverableRenderErrorBoundary } from '@/components/error-boundaries/RecoverableRenderErrorBoundary'
import { createPortal } from 'react-dom'
import { focusTerminalTabSurface } from '../input/focus/focus-terminal-tab-surface'
import CodexRestartChip from '../account-restart/CodexRestartChip'
import { CodexSharedServerBanner } from '../provider-notices/codex-server-isolation/CodexSharedServerBanner'
import { ClaudeOldTerminalBanner } from '../provider-notices/claude-account-shell/ClaudeOldTerminalBanner'
import { ClaudeDiffPanelNoticeBanner } from '../provider-notices/claude-diff-panel/ClaudeDiffPanelNoticeBanner'
import { NewerDaemonHoldBanner } from '../session-restore/newer-daemon/NewerDaemonHoldBanner'
import { WorkerAutoCloseBanner } from '../worker-lifetime/WorkerAutoCloseBanner'
import { WslDistroStoppedHoldCard } from '../session-restore/wsl-distro/WslDistroStoppedHoldCard'
import type { TerminalPaneController } from './use-terminal-pane-controller'

// Leave the terminal usable even if a notice fails. An inline error card would cover the pane.
function TerminalNoticeBoundary({
  boundaryId,
  children
}: {
  boundaryId: string
  children: React.ReactNode
}): React.JSX.Element {
  return (
    <RecoverableRenderErrorBoundary boundaryId={boundaryId} surface="overlay" fallback={() => null}>
      {children}
    </RecoverableRenderErrorBoundary>
  )
}

export function TerminalPaneCodexRestartPortals({
  controller
}: {
  controller: TerminalPaneController
}): React.JSX.Element {
  const {
    activePane,
    isActive,
    isVisible,
    managedPanes,
    managerRef,
    paneTransportsRef,
    savedLayout,
    tabId,
    worktreeId
  } = controller
  return (
    <>
      {managedPanes.map((pane) => {
        // Why the saved fallback: a restored pane's transport has no pty id until it reattaches.
        const ptyId =
          paneTransportsRef.current.get(pane.id)?.getPtyId() ??
          savedLayout.ptyIdsByLeafId?.[pane.leafId]
        const holdBanner = (
          <>
            <TerminalNoticeBoundary
              boundaryId="terminal.newer-daemon-hold"
              key={`newer-daemon-hold-${pane.id}-${ptyId}`}
            >
              <NewerDaemonHoldBanner tabId={tabId} leafId={pane.leafId} />
            </TerminalNoticeBoundary>
            <TerminalNoticeBoundary
              boundaryId="terminal.wsl-distro-stopped-hold"
              key={`wsl-distro-stopped-hold-${pane.id}`}
            >
              <WslDistroStoppedHoldCard tabId={tabId} leafId={pane.leafId} />
            </TerminalNoticeBoundary>
          </>
        )
        if (!ptyId) {
          // A server's held pane has no terminal handle to bind until it reopens.
          return createPortal(holdBanner, pane.container, `codex-restart-${pane.id}`)
        }
        return createPortal(
          <>
            <TerminalNoticeBoundary
              boundaryId="terminal.codex-restart"
              key={`codex-restart-${pane.id}-${ptyId}`}
            >
              <CodexRestartChip
                isVisible={isVisible}
                ptyId={ptyId}
                onReturnFocus={() => {
                  managerRef.current?.setActivePane(pane.id, { focus: false })
                  focusTerminalTabSurface(tabId, pane.leafId)
                }}
                shouldFocus={isActive && isVisible && activePane?.id === pane.id}
              />
            </TerminalNoticeBoundary>
            <TerminalNoticeBoundary
              boundaryId="terminal.codex-shared-server"
              key={`codex-shared-server-${pane.id}-${ptyId}`}
            >
              <CodexSharedServerBanner ptyId={ptyId} tabId={tabId} leafId={pane.leafId} />
            </TerminalNoticeBoundary>
            <TerminalNoticeBoundary
              boundaryId="terminal.claude-old-terminal"
              key={`claude-old-terminal-${pane.id}-${ptyId}`}
            >
              <ClaudeOldTerminalBanner ptyId={ptyId} tabId={tabId} leafId={pane.leafId} />
            </TerminalNoticeBoundary>
            <TerminalNoticeBoundary
              boundaryId="terminal.claude-diff-panel-notice"
              key={`claude-diff-panel-notice-${pane.id}-${ptyId}`}
            >
              <ClaudeDiffPanelNoticeBanner
                ptyId={ptyId}
                tabId={tabId}
                leafId={pane.leafId}
                container={pane.container}
              />
            </TerminalNoticeBoundary>
            <TerminalNoticeBoundary
              boundaryId="terminal.worker-auto-close"
              key={`worker-auto-close-${pane.id}`}
            >
              <WorkerAutoCloseBanner
                tabId={tabId}
                leafId={pane.leafId}
                worktreeId={worktreeId}
                isVisible={isVisible}
              />
            </TerminalNoticeBoundary>
            {holdBanner}
          </>,
          pane.container,
          `codex-restart-${pane.id}`
        )
      })}
    </>
  )
}
