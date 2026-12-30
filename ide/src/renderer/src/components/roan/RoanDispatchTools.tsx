import { useId, useSyncExternalStore } from 'react'
import { Checkbox } from '@/components/ui/checkbox'
import { useTranslate } from '@/i18n/use-translate'
import type { RoanAuthStatus } from '../../../../shared/roan/types'
import { getRoanAuthState, useRoanAuth } from './roan-auth-state'
import {
  getRoanProjectState,
  projectOptionValue,
  useRoanProjects,
  type RoanProjectState
} from './roan-project-state'

function preferenceKey(status: RoanAuthStatus | null, projects: RoanProjectState) {
  if (
    !status?.configured ||
    status.errorCode ||
    !status.me ||
    !status.reviewOwner ||
    !projects.dispatchToolsSupported ||
    projects.error ||
    !projects.current
  ) {
    return null
  }
  const project = projects.projects.find((p) => projectOptionValue(p) === projects.current)
  if (!project || (status.me.role !== 'admin' && project.my_role !== 'owner')) {
    return null
  }
  return JSON.stringify(['roan.dispatch.v1', status.reviewOwner, projects.current])
}

// The task dialog and the conversation composer can be mounted at the same time.
const listeners = new Set<() => void>()
const fallback = new Map<string, boolean>()

function subscribe(listener: () => void) {
  listeners.add(listener)
  window.addEventListener('storage', listener)
  return () => {
    listeners.delete(listener)
    window.removeEventListener('storage', listener)
  }
}

function read(key: string | null) {
  if (!key) {
    return undefined
  }
  if (fallback.has(key)) {
    return fallback.get(key)
  }
  try {
    return window.localStorage.getItem(key) === 'true'
  } catch {
    return false
  }
}

export function useDispatchTools(starting: boolean) {
  const { status } = useRoanAuth()
  const projects = useRoanProjects()
  const key = starting ? preferenceKey(status, projects) : null
  const enabled = useSyncExternalStore(
    subscribe,
    () => read(key),
    () => undefined
  )
  const current = () =>
    key === preferenceKey(getRoanAuthState().status, getRoanProjectState()) && enabled === read(key)
  function change(value: boolean) {
    if (!key || !current()) {
      return
    }
    try {
      window.localStorage.setItem(key, String(value))
      fallback.delete(key)
    } catch {
      fallback.set(key, value)
    }
    for (const listener of listeners) {
      listener()
    }
  }
  return { enabled, change, current }
}

export function DispatchToolsOption({
  choice,
  disabled
}: {
  choice: ReturnType<typeof useDispatchTools>
  disabled: boolean
}) {
  const t = useTranslate()
  const id = useId()
  if (choice.enabled === undefined) {
    return null
  }
  return (
    <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs">
      <label className="flex items-center gap-2 font-medium" htmlFor={id}>
        <Checkbox
          id={id}
          aria-describedby={`${id}-hint`}
          checked={choice.enabled}
          disabled={disabled}
          onCheckedChange={(value) => choice.change(value === true)}
        />
        {t('roan.allowDispatchTools', 'Allow dispatch tools')}
      </label>
      <span id={`${id}-hint`} className="text-muted-foreground">
        {t(
          'roan.dispatchToolsLimits',
          'Current project only. Each task can submit up to 20 subtasks, with up to 10 unfinished at a time.'
        )}
      </span>
    </div>
  )
}
