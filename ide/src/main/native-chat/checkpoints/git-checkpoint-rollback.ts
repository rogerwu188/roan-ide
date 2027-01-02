import { constants } from 'node:fs'
import { writeBackupFileList } from './git-checkpoint-backup-file-list'
import { chmod, copyFile, mkdir, rename, rm, symlink, writeFile } from 'node:fs/promises'
import path from 'node:path'
import { assertRewindParents } from './git-checkpoint-path-containment'
import {
  assertParentContainedInRoot,
  canSafelyOverwriteForRollback
} from './git-checkpoint-file-identity'

export type EntryLocation = {
  baseDir: string
  hostBaseDir: string
  relPath: string
  hostPath: string
  wslDistro?: string | null
  commitOid?: string
  expectedBlobOid?: string
  blockingAncestor?: boolean
}

export type BackupEntry =
  | (EntryLocation & { kind: 'absent' })
  | (EntryLocation & { kind: 'file'; backupPath: string; mode: number; preFingerprint: string })
  | (EntryLocation & { kind: 'moved'; backupPath: string })
  | (EntryLocation & { kind: 'symlink'; target: string; preFingerprint: string })

/** Best-effort per-entry rollback (LIFO); enforces workspace containment and byte-exact ownership. */
export async function rollbackWorkspaceEntries(
  backupDir: string,
  entries: ReadonlyMap<string, BackupEntry>
): Promise<{ failed: number; errors: unknown[] }> {
  const errors: unknown[] = []
  for (const entry of [...entries.values()].toReversed()) {
    try {
      await assertRewindParents(entry.hostBaseDir, entry.hostPath)
      const verdict = await canSafelyOverwriteForRollback(entry)
      if (verdict === 'already-original') {
        continue
      }
      if (verdict === 'conflict') {
        errors.push(
          new Error(`Skipped rollback for unproven/concurrently modified path: ${entry.hostPath}`)
        )
        continue
      }
      await assertRewindParents(entry.hostBaseDir, entry.hostPath)
      await assertParentContainedInRoot(entry.hostBaseDir, entry.hostPath)
      if (entry.kind === 'absent') {
        await rm(entry.hostPath, { recursive: true, force: true })
        continue
      }
      await mkdir(path.dirname(entry.hostPath), { recursive: true })
      await assertRewindParents(entry.hostBaseDir, entry.hostPath)
      await assertParentContainedInRoot(entry.hostBaseDir, entry.hostPath)
      // A missing path can reappear between the safety check and restoration.
      if (verdict !== 'missing') {
        await rm(entry.hostPath, { recursive: true, force: true })
      }
      if (entry.kind === 'moved') {
        if (verdict === 'missing' && (await canSafelyOverwriteForRollback(entry)) !== 'missing') {
          throw new Error(`Rollback target changed: ${entry.hostPath}`)
        }
        await rename(entry.backupPath, entry.hostPath)
      } else if (entry.kind === 'symlink') {
        await symlink(entry.target, entry.hostPath)
      } else {
        await copyFile(entry.backupPath, entry.hostPath, constants.COPYFILE_EXCL)
        await chmod(entry.hostPath, entry.mode)
      }
    } catch (error) {
      errors.push(error)
    }
  }
  if (errors.length) {
    await writeBackupFileList(backupDir, [...entries.values()]).catch((error: unknown) =>
      errors.push(error)
    )
    const manifest = Array.from(entries.values(), (entry) => ({
      originalPath: entry.hostPath,
      kind: entry.kind,
      ...('backupPath' in entry ? { backup: path.basename(entry.backupPath) } : {}),
      ...(entry.kind === 'symlink' ? { target: entry.target } : {})
    }))
    try {
      await writeFile(path.join(backupDir, 'manifest.json'), JSON.stringify(manifest, null, 2), {
        flag: 'wx',
        mode: 0o600
      })
    } catch (error) {
      errors.push(error)
    }
  }
  return { failed: errors.length, errors }
}
