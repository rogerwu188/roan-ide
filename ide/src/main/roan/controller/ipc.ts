import { app, ipcMain, powerMonitor, safeStorage } from 'electron'
import { join } from 'node:path'
import type { ControllerCommand, ControllerScope } from '../../../shared/roan/controller'
import { schedulerOrigin } from '../../../shared/roan/scheduler-url'
import { isFullTrustRendererSender } from '../../ipc/renderer-requests/main-renderer-sender-trust'
import { hasFullTrustWindow, onAppWindowsChanged } from '../../window/app-window-registry'
import { sendToAllFullWindows } from '../../window/app-window-routing'
import { mainI18n, translateMain } from '../../i18n/main-translate'
import { currentReviewOwner } from '../roan-http'
import { readRoanBaseUrl, readAccountSettings } from '../roan-settings'
import { readControllerCheckpoint, saveControllerCheckpoint } from './checkpoint'
import { loadRoanKey } from '../roan-keychain'
import { ControllerMcp } from './mcp'
import { ControllerSession, type SavedSession } from './session'
import { controllerAccount, controllerAccountChanging } from './lifecycle'

type Entry = { scope: ControllerScope; session: ControllerSession }
type Backup = { scope: ControllerScope; saved: SavedSession }
const sessions = new Map<string, Entry>()
let generation = 0
let sleeping = false
let stopping = false
let restored = false

function path(owner?: string): string {
  return join(
    app.getPath('userData'),
    owner ? `roan-controller-${owner}.bin` : 'roan-controller.bin'
  )
}

let restoredOwner: string | undefined

function checkpoint(): void {
  if (!restored) {
    return
  }
  try {
    if (!restoredOwner) {
      return
    }
    const entries: Backup[] = []
    for (const { session, scope } of sessions.values()) {
      const saved = session.save()
      if (saved) {
        entries.push({ scope, saved })
      }
    }
    if (!entries.length) {
      saveControllerCheckpoint(path(restoredOwner), null)
    } else if (
      safeStorage.isEncryptionAvailable() &&
      (process.platform !== 'linux' || safeStorage.getSelectedStorageBackend() !== 'basic_text')
    ) {
      const ciphertext = safeStorage.encryptString(JSON.stringify(entries))
      saveControllerCheckpoint(path(restoredOwner), ciphertext)
    }
  } catch {
    // When secure storage is locked, keep the connection only in memory.
  }
}

function open(
  scope: ControllerScope,
  base: string,
  key: string,
  saved?: SavedSession
): ControllerSession {
  const session = new ControllerSession({
    mcp: new ControllerMcp(base, key, scope.project, saved?.connection),
    restored: saved,
    language: () => mainI18n.language || 'en',
    blocked: () =>
      translateMain(
        'roan.controlBlocked',
        'An action needs your review. Check the task and project permissions.'
      ),
    generate: async (...args) => {
      const { generateWithSubscription } = await import('./subscription')
      return generateWithSubscription(...args)
    },
    changed: () => {
      if (sessions.get(scope.project)?.session !== session) {
        return
      }
      checkpoint()
      sendToAllFullWindows('roan:controllerChanged', scope)
    }
  })
  sessions.set(scope.project, { session, scope })
  return session
}

function suspend(): void {
  for (const { session } of sessions.values()) {
    session.suspend()
  }
}

function available(): boolean {
  return !stopping && !sleeping && !controllerAccountChanging() && hasFullTrustWindow()
}

async function restore(): Promise<void> {
  if (!available()) {
    return
  }
  if (!restored) {
    const epoch = generation
    const base = await readRoanBaseUrl()
    if (!schedulerOrigin(base)) {
      return
    }
    const credentials = await loadRoanKey(base)
    const owner = await currentReviewOwner(base, credentials)
    if (epoch !== generation || !available() || !credentials.key || !owner || restored) {
      return
    }
    const settings = readAccountSettings()
    const legacy =
      !settings.activeOwner || settings.accounts?.some((a) => a.owner === owner && a.legacy)
    const encrypted =
      (await readControllerCheckpoint(path(owner))) ??
      (legacy ? await readControllerCheckpoint(path()) : null)
    if (epoch !== generation || !available() || restored) {
      return
    }
    restoredOwner = owner
    if (!encrypted) {
      restored = true
      return
    }
    const backups: Backup[] = JSON.parse(safeStorage.decryptString(encrypted))
    restored = true
    for (const { scope, saved } of backups) {
      if (scope.expectedOwner === owner && !sessions.has(scope.project)) {
        open(scope, base, credentials.key, saved)
      }
    }
  }
  for (const { session } of sessions.values()) {
    void session.resume()
  }
}

function wake(): void {
  void restore().catch(() => {})
}

export function registerController(): void {
  controllerAccount.on('reset', () => {
    generation++
    checkpoint()
    restored = false
    restoredOwner = undefined
    const old = [...sessions.values()]
    sessions.clear()
    for (const { session } of old) {
      session.suspend()
    }
  })
  controllerAccount.on('ready', wake)
  app.on('will-quit', () => {
    if (!stopping) {
      stopping = true
      suspend()
    }
  })
  void app.whenReady().then(() => {
    powerMonitor.on('suspend', () => {
      sleeping = true
      suspend()
    })
    powerMonitor.on('resume', () => {
      sleeping = false
      wake()
    })
    onAppWindowsChanged(() => {
      if (!hasFullTrustWindow()) {
        suspend()
      } else {
        wake()
      }
    })
    wake()
  })
  ipcMain.handle(
    'roan:controller',
    async ({ sender }, scope: ControllerScope, command: ControllerCommand) => {
      if (
        !isFullTrustRendererSender(sender) ||
        controllerAccountChanging() ||
        !scope?.expectedOwner ||
        typeof scope.project !== 'string' ||
        !scope.project.trim() ||
        !command?.kind
      ) {
        throw new Error('CONTROLLER_FORBIDDEN')
      }
      const epoch = generation
      const existing = sessions.get(scope.project)
      if (existing?.scope.expectedOwner === scope.expectedOwner && command.kind === 'view') {
        return existing.session.view()
      }
      if (command.kind === 'view' && !existing && restored) {
        return {
          state: 'unknown',
          sequence: 0,
          mine: false,
          busy: false,
          messages: [],
          minutes: 15
        }
      }
      if (!restored) {
        await restore().catch(() => {})
      }
      const base = await readRoanBaseUrl()
      const credentials = await loadRoanKey(base)
      if (
        !schedulerOrigin(base) ||
        !credentials.key ||
        scope.expectedOwner !== (await currentReviewOwner(base, credentials)) ||
        base !== (await readRoanBaseUrl()) ||
        epoch !== generation ||
        !available()
      ) {
        throw new Error('CONTROLLER_FORBIDDEN')
      }
      const entry = sessions.get(scope.project)
      if (entry && entry.scope.expectedOwner !== scope.expectedOwner) {
        throw new Error('CONTROLLER_FORBIDDEN')
      }
      const session = entry?.session ?? open(scope, base, credentials.key)
      const result = await session.command(command)
      if (epoch !== generation) {
        throw new Error('CONTROLLER_FORBIDDEN')
      }
      return result
    }
  )
}
