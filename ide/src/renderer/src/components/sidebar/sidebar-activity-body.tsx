import { Button } from '@/components/ui/button'
import { MessagesSquare } from 'lucide-react'
import { useTranslate } from '@/i18n/use-translate'
import React from 'react'
import { lazyWithRetry } from '@/app-shell/startup/lazy-with-retry'
import { useAppStore } from '@/store'
import { selectRailPageHidesWorkspaceList } from '@/components/app-rail/app-rail-layout'
import type { SidebarAgentsListProps } from '../activity/sidebar/SidebarAgentsList'

// Load the shared Activity badge/list pipeline after the sidebar shell.
const SidebarAgentsList = lazyWithRetry(() => import('../activity/sidebar/SidebarAgentsList'))
const ActivityInbox = lazyWithRetry(() => import('../activity/inbox/ActivityInbox'))

/**
 * The sidebar's Activity body. Rail off: today's list, and its bell badge while closed. Rail on: the inbox, mounted
 * only while it shows, so nothing runs for Activity while it is closed or a rail page hides the list (the rail's
 * own dot covers that). Going to a rail page counts as leaving Activity.
 */
export function SidebarActivityBody({
  inbox,
  countTarget,
  ...props
}: SidebarAgentsListProps & {
  inbox: boolean
  /** The header's slot after its Activity title, for the inbox's row count. */
  countTarget?: HTMLElement | null
}): React.JSX.Element | null {
  const hiddenByRailPage = useAppStore(selectRailPageHidesWorkspaceList)
  const t = useTranslate()
  const chats =
    props.active !== false && !hiddenByRailPage ? (
      <Button
        className="mx-2 my-1 justify-start"
        variant="ghost"
        size="sm"
        onClick={() => window.dispatchEvent(new CustomEvent('roan:show-conversations'))}
      >
        <MessagesSquare />
        {t('activityChats.chats', 'Conversations')}
      </Button>
    ) : null
  if (!inbox) {
    return (
      <>
        {chats}
        <SidebarAgentsList {...props} />
      </>
    )
  }
  return props.active && !hiddenByRailPage ? (
    <>
      {chats}
      <ActivityInbox
        actionsTarget={props.optionsTarget}
        countTarget={countTarget}
        readFilter={props.readFilter}
        setReadFilter={props.setReadFilter}
      />
    </>
  ) : null
}
