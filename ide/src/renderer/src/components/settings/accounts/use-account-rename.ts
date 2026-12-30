import { useState, type SetStateAction } from 'react'
import type { RenameAccountTarget } from './accounts-pane-types'
export function useAccountRename(accountOwnerKey: string) {
  const [renameSession, setRenameSession] = useState<{
    ownerKey: string
    target: RenameAccountTarget
  } | null>(null)
  const [renamingAccountKeys, setRenamingAccountKeys] = useState<ReadonlySet<string>>(
    () => new Set()
  )
  const renameTarget = renameSession?.ownerKey === accountOwnerKey ? renameSession.target : null
  const setRenameTarget = (next: SetStateAction<RenameAccountTarget | null>): void =>
    setRenameSession((current) => {
      const active = current?.ownerKey === accountOwnerKey ? current.target : null
      const resolved = typeof next === 'function' ? next(active) : next
      return resolved ? { ownerKey: accountOwnerKey, target: resolved } : null
    })

  return { renameTarget, setRenameTarget, renamingAccountKeys, setRenamingAccountKeys }
}
