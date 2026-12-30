// Node 24, offline. Resolve the desktop's TypeScript imports without starting Electron.
import assert from 'node:assert/strict'
import { registerHooks } from 'node:module'
import test from 'node:test'

const renderer = new URL('../src/renderer/src/', import.meta.url)
const fixtures = new Map([
  ['react', 'export function useSyncExternalStore() { throw Error("unexpected render") }'],
  ['@/store', 'export const useAppStore = null'],
  [
    '@/lib/workspace/ownership/window-ownership-client',
    `export const currentWindowProjectClaim = () => window.projectClaim
     export const currentWindowWorkspaceClaims = () => []
     export const isWorkspaceWindow = () => false`
  ],
  [
    '@/components/sidebar/worktree-list/rows/header-create-workspace-target',
    'export const getHeaderCreateWorkspaceTarget = () => ({})'
  ]
])
registerHooks({
  resolve(id, context, next) {
    if (fixtures.has(id)) {
      return { shortCircuit: true, url: 'data:text/javascript,' + encodeURIComponent(fixtures.get(id)) }
    }
    if (id.startsWith('@/')) return next(new URL(id.slice(2) + '.ts', renderer).href, context)
    if (id.startsWith('.') && !id.endsWith('.ts')) return next(id + '.ts', context)
    return next(id, context)
  }
})

const { matchesNewTaskShortcut } = await import('../src/renderer/src/hooks/app-commands/new-task-shortcut.ts')
const { resolveWindowShortcutAction } = await import('../src/shared/keybindings/window-shortcut-policy.ts')
const { resolveWindowShortcutDispatch } = await import('../src/shared/keybindings/window-shortcut-dispatch.ts')
const { getEffectiveKeybindingsForAction } = await import('../src/shared/keybindings/effective.ts')
const { appMenuShortcutHint } = await import('../src/main/menu/app-menu-shortcut-hint.ts')
const { roanUi, getRoanUiState } = await import('../src/renderer/src/components/roan/roan-ui-state.ts')
const { openNewWorkspaceFromShortcut } = await import('../src/renderer/src/hooks/app-commands/new-workspace-command.ts')
const { FEATURE_WALL_WORKFLOWS, getFeatureWallMediaTile } = await import('../src/shared/feature-education/explore/feature-wall-workflows.ts')
const { FEATURE_WALL_TILES } = await import('../src/shared/feature-education/explore/feature-wall-tiles.ts')

class Target {
  constructor(selector) { this.selector = selector }
  matches(selector) { return selector.split(', ').includes(this.selector) }
  closest(selector) { return this.matches(selector) ? this : null }
}
globalThis.Element = globalThis.HTMLElement = Target
globalThis.window = {}
const chord = { key: 'n', code: 'KeyN', target: new Target('button'), defaultPrevented: false }
const app = { context: 'app' }

for (const platform of ['darwin', 'win32', 'linux']) {
  test(platform + ' resolves task and workspace separately and never registers a native task key', () => {
    const mac = platform === 'darwin'
    const input = { ...chord, metaKey: mac, ctrlKey: !mac }
    const task = (event, overrides) => matchesNewTaskShortcut(event, platform, overrides, app)
    assert.equal(task(input), true)
    assert.equal(task({ ...input, metaKey: !mac, ctrlKey: mac }), false)
    assert.equal(task({ ...input, metaKey: true, ctrlKey: true }), false)
    assert.equal(task({ ...input, altKey: true }), false)
    assert.equal(task({ ...input, shiftKey: true }), false)
    assert.equal(resolveWindowShortcutAction(input, platform), null)
    assert.deepEqual(resolveWindowShortcutAction({ ...input, shiftKey: true }, platform), {
      type: 'openNewWorkspace'
    })
    const bindings = getEffectiveKeybindingsForAction('roan.newTask', platform)
    const hint = appMenuShortcutHint('task', bindings, platform)
    assert.ok(!hint.accelerator || hint.registerAccelerator === false)
    assert.equal(task(input, { 'roan.newTask': [] }), false)
    assert.equal(task(input, { 'workspace.create': ['Mod+N'] }), false)
    assert.equal(task(input, { 'tab.newTerminal': ['Mod+N'] }), false)
    assert.equal(task({ ...input, key: 'u', code: 'KeyU' }, { 'roan.newTask': ['Mod+U'] }), true)
  })
}

test('text input, editor, terminal, composition and other owners keep their keys', () => {
  const input = { ...chord, ctrlKey: true }
  for (const selector of [
    'input', 'textarea', 'select', '[contenteditable="true"]', '[role="textbox"]',
    '.monaco-editor', '.rich-markdown-editor', '.cm-editor', '.xterm', '.xterm-helper-textarea',
    '[data-shortcut-recorder-active]', '[data-browser-keyboard-proxy]'
  ]) {
    assert.equal(matchesNewTaskShortcut({ ...input, target: new Target(selector) }, 'linux', {}, app), false, selector)
  }
  for (const extra of [
    { defaultPrevented: true }, { isComposing: true }, { key: 'Process' }, { key: 'Dead' },
    { altGraph: true }, { getModifierState: (key) => key === 'AltGraph' }
  ]) {
    assert.equal(matchesNewTaskShortcut({ ...input, ...extra }, 'linux', {}, app), false)
  }
  for (const terminalShortcutPolicy of ['terminal-first', 'roan-first']) {
    const context = { context: 'terminal', terminalShortcutPolicy }
    assert.equal(matchesNewTaskShortcut(input, 'linux', {}, context), false)
  }
  const workspace = { type: 'openNewWorkspace' }
  assert.equal(resolveWindowShortcutDispatch(workspace, { input: { isComposing: true } }), 'pass')
  assert.equal(resolveWindowShortcutDispatch(workspace, { input, isAutoRepeat: true }), 'consume')
  assert.equal(resolveWindowShortcutAction({ ...input, shiftKey: true }, 'linux', {}, {
    context: 'terminal', terminalShortcutPolicy: 'terminal-first'
  }), null)
})

test('startup is scoped to the account and a late project list cannot undo navigation', () => {
  const storage = new Map()
  window.localStorage = { getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value) }
  roanUi.resetAccount(true, 'alpha')
  assert.equal(getRoanUiState().panelOpen, false)
  roanUi.projectsReady('selected')
  assert.equal(getRoanUiState().panelOpen, false)
  roanUi.resetAccount(true, 'beta')
  roanUi.projectsReady('')
  assert.equal(getRoanUiState().panelOpen, true)
  assert.equal(getRoanUiState().tab, 'tasks')
  roanUi.closePanel()
  roanUi.resetAccount(true, 'beta')
  roanUi.projectsReady('')
  assert.equal(getRoanUiState().panelOpen, false)
  roanUi.resetAccount(true, 'alpha')
  roanUi.openPanel('workers')
  roanUi.projectsReady('')
  assert.equal(getRoanUiState().tab, 'workers')
  roanUi.setTab('settings')
  roanUi.resetAccount(false, 'alpha')
  assert.equal(getRoanUiState().panelOpen, false)
  roanUi.closePanel()
  roanUi.resetAccount(true, 'alpha')
  assert.equal(getRoanUiState().panelOpen, true)
  assert.equal(getRoanUiState().tab, 'settings')
  assert.deepEqual([...storage.values()].sort(), ['editor', 'settings'])
})

test('corrupt storage keeps manual navigation available', () => {
  window.localStorage = { getItem: () => 'invalid', setItem: () => { throw Error('blocked') } }
  roanUi.resetAccount(true, 'test')
  assert.equal(getRoanUiState().panelOpen, false)
  roanUi.closePanel()
  roanUi.projectsReady('')
  assert.equal(getRoanUiState().panelOpen, false)
  roanUi.openPanel('workers')
  assert.equal(getRoanUiState().tab, 'workers')
})

test('a blocked preference store still allows first-use project selection and dismissal', () => {
  window.localStorage = {
    getItem() { throw Error('unavailable') },
    setItem() { throw Error('unavailable') }
  }
  roanUi.resetAccount(true, 'fixture')
  roanUi.projectsReady('')
  assert.equal(getRoanUiState().panelOpen, true)
  roanUi.closePanel()
  roanUi.projectsReady('')
  assert.equal(getRoanUiState().panelOpen, false)
})

test('workspace creation preserves window scope and issue context without replacing a task draft', () => {
  roanUi.resetAccount()
  window.projectClaim = { hostId: 'local', repoId: 'sample' }
  const state = {
    activeModal: 'none',
    activeView: 'tasks',
    taskPageData: { openLinearIssue: { identifier: 'DEMO-4', title: 'Fix typo' } },
    openModal(id, data) {
      this.activeModal = id
      this.modalData = data
    }
  }
  roanUi.openNewTask({ prompt: 'draft' })
  roanUi.openNewTask()
  openNewWorkspaceFromShortcut(state)
  assert.equal(state.activeModal, 'none')
  assert.equal(getRoanUiState().newTask.seed.prompt, 'draft')
  roanUi.closeNewTask()
  roanUi.openPanel('tasks')
  openNewWorkspaceFromShortcut(state)
  assert.equal(state.activeModal, 'new-workspace-composer')
  assert.equal(state.modalData.initialRepoId, 'sample')
  assert.equal(state.modalData.lockProject, true)
  assert.equal(state.modalData.linkedWorkItem.linearIdentifier, 'DEMO-4')
  assert.equal(state.modalData.telemetrySource, 'shortcut')
  const seed = state.modalData
  openNewWorkspaceFromShortcut(state)
  assert.equal(state.modalData, seed)
  assert.equal(getRoanUiState().newTask.open, false)
  assert.equal(getRoanUiState().panelOpen, false)
})

test('a regular window opens an unscoped workspace without stale issue data', () => {
  roanUi.resetAccount()
  window.projectClaim = null
  const state = {
    activeView: 'terminal',
    activeModal: 'none',
    taskPageData: { openLinearIssue: { identifier: 'DEMO-1', title: 'Old' } },
    openModal(id, data) {
      this.activeModal = id
      this.modalData = data
    }
  }
  openNewWorkspaceFromShortcut(state)
  assert.equal(state.activeModal, 'new-workspace-composer')
  assert.deepEqual(state.modalData, { telemetrySource: 'shortcut' })
})

test('the five guides reach every local topic without network navigation', () => {
  const seen = new Set()
  for (const workflow of FEATURE_WALL_WORKFLOWS) {
    for (const id of [workflow.primaryTileId, ...workflow.relatedTileIds]) {
      const tile = getFeatureWallMediaTile(id)
      assert.ok(tile)
      seen.add(tile.id)
    }
  }
  assert.equal(FEATURE_WALL_WORKFLOWS.length, 5)
  assert.equal(seen.size, 12)
  assert.deepEqual(seen, new Set(FEATURE_WALL_TILES.map(tile => tile.id)))
  for (const entry of [...FEATURE_WALL_WORKFLOWS, ...FEATURE_WALL_TILES]) {
    assert.ok(entry.helpText.trim())
    assert.doesNotMatch(entry.helpText, /https?:|\/downloads/)
    assert.equal('docsUrl' in entry, false)
  }
})
