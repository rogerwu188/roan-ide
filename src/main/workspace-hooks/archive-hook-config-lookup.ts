import type { Stats } from 'node:fs'
import { stat } from 'node:fs/promises'
import { readNodeFileWithinLimit } from '../../shared/file-content/node-bounded-file-reader'
import { resolveHookCommandSourcePolicy } from '../../shared/workspace-setup/hooks/hook-command-source-policy'
import type { WorkspaceHookOwner } from '../../shared/workspace-setup/hooks/workspace-hook-owner'
import { parseRoanYaml } from '../../shared/workspace-setup/roan-yaml'
import { MAX_ROAN_YAML_BYTES } from '../../shared/workspace-setup/roan-yaml-file-limit'
import type { RoanHooks } from '../../shared/workspace-setup/roan-yaml-hook-types'
import { getEffectiveHooksFromConfig } from './effective-hook-config'
import { roanYamlPath } from './hooks'

const MAX_CACHED_ROAN_YAML_ENTRIES = 128

const cachedRoanYamlHooks = new Map<string, { fingerprint: string; hooks: RoanHooks | null }>()
const inFlightRoanYamlLoads = new Map<string, Promise<RoanHooks | null>>()

const statFingerprint = (s: Stats): string => `${s.mtimeMs}:${s.ctimeMs}:${s.size}:${s.ino}`

function rememberRoanYamlHooks(path: string, fingerprint: string, hooks: RoanHooks | null): void {
  cachedRoanYamlHooks.delete(path)
  cachedRoanYamlHooks.set(path, { fingerprint, hooks })
  if (cachedRoanYamlHooks.size > MAX_CACHED_ROAN_YAML_ENTRIES) {
    const oldest = cachedRoanYamlHooks.keys().next().value
    if (oldest !== undefined) {
      cachedRoanYamlHooks.delete(oldest)
    }
  }
}

export async function loadHooksAsync(repoPath: string): Promise<RoanHooks | null> {
  const yamlPath = roanYamlPath(repoPath)
  let fileStats: Stats
  try {
    fileStats = await stat(yamlPath)
  } catch {
    cachedRoanYamlHooks.delete(yamlPath)
    return null
  }
  if (!fileStats.isFile() || fileStats.size > MAX_ROAN_YAML_BYTES) {
    cachedRoanYamlHooks.delete(yamlPath)
    return null
  }
  const fingerprint = statFingerprint(fileStats)
  const cached = cachedRoanYamlHooks.get(yamlPath)
  if (cached?.fingerprint === fingerprint) {
    rememberRoanYamlHooks(yamlPath, cached.fingerprint, cached.hooks)
    return cached.hooks
  }
  // Key pending loads by path + stat fingerprint so edits during an in-flight read never serve stale hooks.
  const loadKey = `${yamlPath}\0${fingerprint}`
  const pending = inFlightRoanYamlLoads.get(loadKey)
  if (pending) {
    return pending
  }
  const load = readNodeFileWithinLimit(yamlPath, MAX_ROAN_YAML_BYTES, { regularFileOnly: true })
    .then(({ buffer, stats: readStats }) => {
      const hooks = parseRoanYaml(buffer.toString('utf-8'))
      rememberRoanYamlHooks(yamlPath, statFingerprint(readStats), hooks)
      return hooks
    })
    .catch(() => {
      cachedRoanYamlHooks.delete(yamlPath)
      return null
    })
    .finally(() => {
      if (inFlightRoanYamlLoads.get(loadKey) === load) {
        inFlightRoanYamlLoads.delete(loadKey)
      }
    })
  inFlightRoanYamlLoads.set(loadKey, load)
  return load
}

export async function hasEffectiveArchiveScriptAsync(
  repo: WorkspaceHookOwner,
  worktreePath?: string,
  options: { canReadFilesystem?: () => Promise<boolean> } = {}
): Promise<boolean> {
  const localArchive = repo.hookSettings?.scripts.archive?.trim()
  const policy = resolveHookCommandSourcePolicy(repo.hookSettings?.commandSourcePolicy, {
    hasLocalScript: Boolean(localArchive)
  })
  if (policy === 'local-only') {
    return Boolean(localArchive)
  }
  if (policy === 'run-both' && localArchive) {
    return true
  }
  if (options.canReadFilesystem && !(await options.canReadFilesystem())) {
    return false
  }
  const yamlHooks = await loadHooksAsync(worktreePath ?? repo.path)
  return Boolean(getEffectiveHooksFromConfig(repo, yamlHooks)?.scripts.archive)
}
