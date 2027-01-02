import { globSync, readFileSync } from 'node:fs'
import ts from 'typescript-api'
import { expect, it } from 'vitest'

// Look at the default desktop owner independently. Backend-only forwarding must not
// satisfy a missing main-process registration, nor should a lazy list without a handler.
function channelSources(): string[] {
  return globSync('src/{preload,main,shared}/**/*.{ts,tsx}').filter((path) => {
    const file = path.replaceAll('\\', '/')
    if (
      /\.test\.|\.fixture\.|\.d\.ts$|\/fixtures\/|\/test-|backend-core-ipc-forwarding\.ts/.test(
        file
      )
    ) {
      return false
    }
    if (file.startsWith('src/preload/')) {
      return true
    }
    const source = readFileSync(path, 'utf8')
    if (file.startsWith('src/shared/')) {
      return /export const \w+\s*=\s*['"][\w-]+:|CHANNEL|REPORT|UsageProviderKey/.test(source)
    }
    return /\b(?:ipcMain|ipc|IpcHandleRegistrar|addFanoutListener|replyChannel|handle|replaceHandler|bindHandler|handleMainWindowSkillIpc|handleBrowserPasswordsChannel|handleContentPacks|handleLocalPane)\b|ipc-message|handlers\.set|CHANNEL/.test(
      source
    )
  })
}

const registrars = new Set([
  'handle',
  'handleOnce',
  'replaceHandler',
  'bindHandler',
  'handleBrowserPasswordsChannel',
  'handleContentPacks',
  'handleMainWindowSkillIpc'
])

// Only these bridges forward a generic parameter. Their concrete callers are visited below.
function isTransportParameter(declaration: ts.Declaration | undefined): boolean {
  if (!declaration || !ts.isParameter(declaration)) {
    return false
  }
  const fn = declaration.parent
  if (ts.isFunctionDeclaration(fn)) {
    return fn.name?.text === 'sendPty' || fn.name?.text === 'invokePty'
  }
  return (
    ts.isArrowFunction(fn) &&
    ts.isPropertyAssignment(fn.parent) &&
    fn.parent.name.getText() === 'send'
  )
}

it('matches every preload request and notification to a desktop handler of the right kind', () => {
  // Resolve shared constants, aliases, destructured channels and typed template prefixes
  // without loading Electron or following the whole application dependency graph.
  const program = ts.createProgram(channelSources(), {
    noResolve: true,
    types: [],
    lib: ['lib.es2022.d.ts'],
    target: ts.ScriptTarget.ESNext,
    module: ts.ModuleKind.ESNext,
    moduleResolution: ts.ModuleResolutionKind.Bundler
  })
  const checker = program.getTypeChecker()
  const invokes = new Set<string>()
  const sends = new Set<string>()
  const handlers = new Set<string>()
  const listeners = new Set<string>()
  const unresolved: string[] = []

  function collect(channels: Set<string>, node: ts.Expression | undefined): void {
    if (!node) {
      return
    }
    if (ts.isStringLiteralLike(node)) {
      channels.add(node.text)
      return
    }
    const span =
      ts.isTemplateExpression(node) && node.templateSpans.length === 1
        ? node.templateSpans[0]
        : undefined
    const type = checker.getTypeAtLocation(span?.expression ?? node)
    for (const part of type.isUnion() ? type.types : [type]) {
      if (part.isStringLiteral()) {
        channels.add(
          span && ts.isTemplateExpression(node)
            ? node.head.text + part.value + span.literal.text
            : part.value
        )
      } else if (channels === invokes || channels === sends) {
        const declaration = checker.getSymbolAtLocation(node)?.valueDeclaration
        if (declaration && ts.isBindingElement(declaration) && declaration.initializer) {
          collect(channels, declaration.initializer)
        } else if (!isTransportParameter(declaration)) {
          unresolved.push(`${node.getSourceFile().fileName} ${node.getText()}`)
        }
      }
    }
  }

  for (const source of program.getSourceFiles()) {
    const file = source.fileName.replaceAll('\\', '/')
    const preload = file.startsWith('src/preload/')
    if (!preload && !file.startsWith('src/main/')) {
      continue
    }
    function visit(node: ts.Node): void {
      if (ts.isCallExpression(node)) {
        const fn = node.expression
        const member = ts.isPropertyAccessExpression(fn)
        const method = member ? fn.name.text : ts.isIdentifier(fn) ? fn.text : ''
        const [first, second] = node.arguments
        if (preload) {
          if (method === 'invokePty' || (member && method === 'invoke')) {
            collect(invokes, first)
          }
          if (
            method === 'sendPty' ||
            (member &&
              (method === 'send' ||
                method === 'sendSync' ||
                (method === 'postMessage' && fn.expression.getText() === 'ipcRenderer')))
          ) {
            collect(sends, first)
          }
        } else {
          if (registrars.has(method) || (method === 'set' && fn.getText() === 'handlers.set')) {
            collect(handlers, first)
          }
          if (method === 'handleLocalPane') {
            collect(handlers, second)
          }
          if (['on', 'once', 'addListener'].includes(method)) {
            collect(listeners, first)
          }
          if (method === 'addFanoutListener') {
            collect(listeners, second)
          }
        }
      }
      // Guest webContents dispatch ipc-message by channel. Window relays bind a replyChannel.
      if (!preload && ts.isPropertyAssignment(node) && node.name.getText() === 'replyChannel') {
        collect(listeners, node.initializer)
      }
      if (
        !preload &&
        ts.isBinaryExpression(node) &&
        /^(ch|channel|event.channel)$/.test(node.left.getText())
      ) {
        collect(listeners, node.right)
      }
      ts.forEachChild(node, visit)
    }
    visit(source)
  }
  expect(unresolved).toEqual([])
  expect(invokes.size).toBeGreaterThan(1000)
  expect(sends.size).toBeGreaterThan(100)
  expect([...invokes].filter((name) => !handlers.has(name))).toEqual([])
  expect([...sends].filter((name) => !listeners.has(name))).toEqual([])
}, 90_000)
