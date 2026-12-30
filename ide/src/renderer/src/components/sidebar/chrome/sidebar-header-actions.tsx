import React, { useCallback, useRef, useState } from 'react'
import { ChevronDown, FolderPlus, Plus } from 'lucide-react'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogTitle,
  DialogTrigger
} from '@/components/ui/dialog'
import { RoanProjectCreate } from '@/components/roan/RoanProjectCreate'
import { roanUi } from '@/components/roan/roan-ui-state'
import { useAppStoreKey } from '@/store/use-app-store-keys'
import { Button } from '@/components/ui/button'
import { cn } from '@/lib/class-names'
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'
import { formatOptionalPrimaryShortcutLabel } from '@/lib/keyboard/useShortcutLabel'
import { useTranslate } from '@/i18n/use-translate'
import { openWorkspaceCreationComposerWithTourHandoff } from '../../contextual-tours/workspace-creation-tour-handoff'
import {
  openProjectWindowCreateComposer,
  openWorkspaceWindowCreateComposer
} from '@/lib/workspace/creation/project-window-create-target'
import type { AddRepoDialogEntryRequest } from '../project-admission/dialog/add-repo-dialog-types'
import { AddProjectMenu } from '../project-admission/menu/AddProjectMenu'
import SidebarWorkspaceOptionsMenu from '../worktree-list/controls/SidebarWorkspaceOptionsMenu'
import { SIDEBAR_HEADER_REVEAL_ON_HOVER_CLASS } from '../sidebar-header-reveal'
import { appStoreActions } from '@/store/actions'

function AddProjectButton({
  preserveWorkspaceBoardOpen,
  onMenuOpenChange
}: {
  preserveWorkspaceBoardOpen: boolean
  onMenuOpenChange?: (open: boolean) => void
}): React.JSX.Element {
  const t = useTranslate()

  const openModal = appStoreActions.openModal
  const label = t('roan.localProjectMenu', 'Local project menu')
  const handleOpenEntryRequest = useCallback(
    (entryRequest: AddRepoDialogEntryRequest) => {
      openModal('add-repo', { entryRequest })
    },
    [openModal]
  )

  return (
    <AddProjectMenu
      side="bottom"
      align="start"
      tooltipLabel={label}
      tooltipSide="bottom"
      preserveWorkspaceBoardOpen={preserveWorkspaceBoardOpen}
      onOpenChange={onMenuOpenChange}
      onOpenEntryRequest={handleOpenEntryRequest}
    >
      <Button
        variant="ghost"
        size="icon-xs"
        type="button"
        className="text-muted-foreground"
        aria-label={label}
        data-workspace-board-preserve-open={preserveWorkspaceBoardOpen ? '' : undefined}
      >
        <ChevronDown className="size-3.5" strokeWidth={2.25} />
      </Button>
    </AddProjectMenu>
  )
}

function NewRoanProjectButton(): React.JSX.Element {
  const t = useTranslate()

  const [open, setOpen] = useState(false)
  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogTrigger asChild>
        <Button
          type="button"
          variant="ghost"
          size="icon-xs"
          title={t('roan.newROANOSProject', 'New ROAN OS project')}
          aria-label={t('roan.newROANOSProject', 'New ROAN OS project')}
          className="text-muted-foreground"
        >
          <FolderPlus className="size-3.5" strokeWidth={2.25} />
        </Button>
      </DialogTrigger>
      <DialogContent className="sm:max-w-md">
        <DialogTitle>{t('roan.newROANOSProject', 'New ROAN OS project')}</DialogTitle>
        <DialogDescription>
          {t(
            'roan.groupTasksInTheWorkbenchWithoutCreatingA',
            'Group tasks in the workbench without creating a local folder.'
          )}
        </DialogDescription>
        <RoanProjectCreate
          askRepository
          onCancel={() => setOpen(false)}
          onCreated={() => {
            setOpen(false)
            roanUi.openPool()
          }}
        />
      </DialogContent>
    </Dialog>
  )
}

function NewWorkspaceButton({
  preserveWorkspaceBoardOpen,
  projectScoped = false,
  windowScoped = false
}: {
  preserveWorkspaceBoardOpen: boolean
  projectScoped?: boolean
  windowScoped?: boolean
}): React.JSX.Element {
  const t = useTranslate()
  const keybindings = useAppStoreKey('keybindings')
  // Show the primary create shortcut so aliases do not crowd the tooltip.
  const shortcutLabel = formatOptionalPrimaryShortcutLabel('workspace.create', keybindings)
  const label = t('auto.components.sidebar.SidebarHeader.92154beb7e', 'New workspace')

  const handleCreateWorkspace = useCallback(() => {
    roanUi.closePanel()
    if (projectScoped && openProjectWindowCreateComposer('sidebar')) {
      return
    }
    if (windowScoped && openWorkspaceWindowCreateComposer('sidebar')) {
      return
    }
    openWorkspaceCreationComposerWithTourHandoff()
  }, [projectScoped, windowScoped])

  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Button
          variant="ghost"
          size="icon-xs"
          type="button"
          className="text-muted-foreground"
          aria-label={label}
          data-workspace-board-preserve-open={preserveWorkspaceBoardOpen ? '' : undefined}
          data-contextual-tour-target="workspace-create-control"
          onClick={handleCreateWorkspace}
        >
          <Plus className="size-3.5" strokeWidth={2.25} />
        </Button>
      </TooltipTrigger>
      <TooltipContent side="bottom" sideOffset={6}>
        {label}
        {shortcutLabel ? <span className="ml-1.5 text-background/60">{shortcutLabel}</span> : null}
      </TooltipContent>
    </Tooltip>
  )
}

export function SidebarHeaderActions({
  onWorkspaceBoardMenuOpenChange,
  agentsViewActive = false,
  inboxShowing = false,
  activityOptionsTarget,
  projectScoped = false,
  windowScoped = false,
  activityBell
}: {
  onWorkspaceBoardMenuOpenChange: (open: boolean) => void
  agentsViewActive?: boolean
  /** Rail on with Activity open: the header is Activity's alone, so the project controls leave. */
  inboxShowing?: boolean
  activityOptionsTarget?: React.Ref<HTMLDivElement>
  projectScoped?: boolean
  windowScoped?: boolean
  /** Always-visible activity bell, placed beside New workspace so hover-only controls leave no gap. */
  activityBell?: React.ReactNode
}): React.JSX.Element {
  const hideAddProject = projectScoped || windowScoped
  const openMenusRef = useRef({ options: false, addProject: false })
  const [optionsOpen, setOptionsOpen] = useState(false)
  const keptHintOpen = useAppStoreKey('worktreeCardsIntroKeptHintOpen')
  const updateMenuOpen = useCallback(
    (menu: 'options' | 'addProject', open: boolean) => {
      openMenusRef.current[menu] = open
      if (menu === 'options') {
        setOptionsOpen(open)
      }
      onWorkspaceBoardMenuOpenChange(
        openMenusRef.current.options || openMenusRef.current.addProject
      )
    },
    [onWorkspaceBoardMenuOpenChange]
  )

  return (
    <div className="flex shrink-0 items-center gap-0.5" data-sidebar-header-actions="">
      <div
        ref={activityOptionsTarget}
        // The inbox adds Mark all read beside its options, so its slot grows with them.
        className={
          inboxShowing
            ? 'flex h-6 shrink-0 items-center gap-1'
            : cn(
                'flex size-6 shrink-0 items-center',
                SIDEBAR_HEADER_REVEAL_ON_HOVER_CLASS,
                // The kept-cards hint points at this button, so it stays shown while the hint is up.
                (optionsOpen || keptHintOpen) && 'can-hover:opacity-100'
              )
        }
      >
        {agentsViewActive ? null : (
          <SidebarWorkspaceOptionsMenu
            preserveWorkspaceBoardOpen
            onMenuOpenChange={(open) => updateMenuOpen('options', open)}
          />
        )}
      </div>
      {inboxShowing ? null : (
        <>
          {/* The activity view lists agents, not projects. */}
          {hideAddProject || agentsViewActive ? null : (
            // Always shown: Clone from URL lives here, and people could not find it behind hover.
            <div className="flex shrink-0 items-center">
              <AddProjectButton
                preserveWorkspaceBoardOpen
                onMenuOpenChange={(open) => updateMenuOpen('addProject', open)}
              />
            </div>
          )}
          {activityBell}
          {hideAddProject || agentsViewActive ? null : <NewRoanProjectButton />}
          <NewWorkspaceButton
            preserveWorkspaceBoardOpen
            projectScoped={projectScoped}
            windowScoped={windowScoped}
          />
        </>
      )}
    </div>
  )
}
