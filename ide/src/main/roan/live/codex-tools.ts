import { createHash, randomUUID } from 'node:crypto'
import type {
  CodexAppServerConnectionHandlers,
  CodexAppServerServerRequest
} from '../../codex/app-server/codex-app-server-connection-types'
import type { LiveToolHost } from './live-tools'
import { localServer } from './approval'
import { fileTools } from './local-permissions'
import { codexLocalPermissions } from './codex-permissions'
import { record, validName } from './live-protocol'
import { LiveWorktree, text, type Arguments, type ChangePreview } from './worktree'

type Tool = { host: LiveToolHost; name: string }
type Pending = { resolve: (ok: boolean) => void }
type Content = { type: 'inputText'; text: string } | { type: 'inputImage'; imageUrl: string }

const promptPrefix = 'example-project-'

export async function codexTools(
  hosts: LiveToolHost[],
  cwd: string,
  lifetime: AbortSignal,
  check: () => Promise<void>,
  patch: (path: string, before: string | null, after: string) => string
) {
  const tree = new LiveWorktree(cwd)
  const tools = new Map<string, Tool>()
  const pending = new Map<string, Pending>()
  const advertised = await Promise.all(
    hosts.map(async (host) => ({
      host,
      definitions: await host.list().catch((): Awaited<ReturnType<typeof host.list>> => [])
    }))
  )
  const dynamicTools = advertised.flatMap(({ host, definitions }) =>
    definitions.flatMap(({ name, description, inputSchema }) => {
      const candidate = host.name === localServer ? name : `${host.name}-${name}`
      const label =
        validName(candidate) && !tools.has(candidate)
          ? candidate
          : `tool_${createHash('sha256')
              .update(JSON.stringify([host.name, name]))
              .digest('hex')
              .slice(0, 32)}`
      if (tools.has(label)) {
        return []
      }
      tools.set(label, { host, name })
      return [{ name: label, description: description || name, inputSchema }]
    })
  )
  lifetime.throwIfAborted()
  const permissions = codexLocalPermissions()
  let turn = new AbortController()
  function interrupt() {
    turn.abort()
    turn = new AbortController()
  }

  function approve(
    handlers: CodexAppServerConnectionHandlers,
    params: Arguments,
    file: boolean,
    signal: AbortSignal
  ): Promise<boolean> {
    signal.throwIfAborted()
    const present = handlers.onServerRequest
    if (!present || pending.size >= 64) {
      return Promise.resolve(false)
    }
    const id = promptPrefix + randomUUID()
    return new Promise<boolean>((resolve, reject) => {
      const cancel = () => finish(false)
      const finish = (allowed: boolean) => {
        signal.removeEventListener('abort', cancel)
        pending.delete(id)
        resolve(allowed && !signal.aborted)
      }
      pending.set(id, { resolve: finish })
      signal.addEventListener('abort', cancel, { once: true })
      try {
        present({
          id,
          params,
          method: file ? 'item/fileChange/requestApproval' : 'item/commandExecution/requestApproval'
        })
      } catch (error) {
        reject(error)
        cancel()
      }
    })
  }

  // Only responses from the local prompt registry can grant access. A wire response cannot.
  function answer(payload: Arguments): boolean {
    const { id, result } = payload
    if (typeof id !== 'string' || !id.startsWith(promptPrefix)) {
      return false
    }
    const entry = pending.get(id)
    const decision = record(result) && result.decision
    entry?.resolve(decision === 'accept' || decision === 'acceptForSession')
    return true
  }

  async function invoke(
    request: CodexAppServerServerRequest,
    handlers: CodexAppServerConnectionHandlers
  ) {
    const signal = AbortSignal.any([lifetime, turn.signal])
    let card: Arguments | undefined
    let ids: Arguments = {}
    let contentItems: Content[] = []
    let success = false
    let local = false
    let denied = false
    try {
      const { params } = request
      if (!record(params) || !record(params.arguments)) {
        throw new Error('Invalid arguments')
      }
      const args = structuredClone(params.arguments)
      const label = text(params, 'tool')
      const itemId = text(params, 'callId')
      ids = { threadId: text(params, 'threadId'), turnId: text(params, 'turnId') }
      const tool = tools.get(label)
      if (!tool || params.namespace) {
        throw new Error('Unavailable tool')
      }
      local = tool.host.name === localServer
      const command =
        local && label === 'Bash' ? text(args, 'command') : `${label} ${JSON.stringify(args)}`
      signal.throwIfAborted()
      await check()
      let preview: ChangePreview | undefined
      if (local && fileTools.has(label)) {
        preview = await tree.preview(label, args)
        const { path, before, after } = preview
        const change = {
          path,
          kind: { type: before === null ? 'add' : 'update' },
          diff: patch(path, before, after)
        }
        card = { type: 'fileChange', id: itemId, changes: [change] }
      } else if (local && label === 'Bash') {
        card = { type: 'commandExecution', id: itemId, command, cwd, commandActions: [] }
      }
      signal.throwIfAborted()
      if (card) {
        handlers.onNotification?.('item/started', {
          ...ids,
          item: { ...card, status: 'inProgress' }
        })
      }
      const { pick, decision } = permissions.check(local, tool.name, args)
      if (decision === 'deny') {
        denied = true
        throw new Error('Permission denied')
      }
      if (decision === 'ask') {
        const allowed = await approve(
          handlers,
          {
            ...ids,
            itemId,
            cwd,
            command,
            reason: preview ? `${label} ${preview.path}` : command,
            ...(preview ? { grantRoot: preview.path } : {})
          },
          !!preview,
          AbortSignal.any([signal, pick])
        )
        denied = !allowed
        if (denied) {
          throw new Error('Permission denied')
        }
        await check()
      }
      signal.throwIfAborted()
      if (pick.aborted) {
        throw new Error('Permission denied')
      }
      const result = await tool.host.call(tool.name, args, signal, preview)
      success = !result.isError
      for (const part of result.content) {
        if (part.type === 'text') {
          contentItems.push({ type: 'inputText', text: part.text })
        }
        if (part.type === 'image') {
          contentItems.push({
            type: 'inputImage',
            imageUrl: `data:${part.mimeType};base64,${part.data}`
          })
        }
      }
    } catch (error) {
      const message =
        (local || denied) && error instanceof Error ? error.message : 'Tool call failed'
      contentItems = [{ type: 'inputText', text: message }]
    }
    if (card && !signal.aborted) {
      const aggregatedOutput = contentItems
        .map((item) => (item.type === 'inputText' ? item.text : ''))
        .join('\n')
      handlers.onNotification?.('item/completed', {
        ...ids,
        item: {
          ...card,
          status: success ? 'completed' : 'failed',
          ...(card.type === 'commandExecution'
            ? { aggregatedOutput, exitCode: success ? 0 : 1 }
            : {})
        }
      })
    }
    return { success, contentItems }
  }

  function wireParams(method: string, params?: Arguments) {
    if (method === 'turn/interrupt') {
      interrupt()
    }
    if (method === 'thread/start' || method === 'thread/resume' || method === 'turn/start') {
      permissions.applyRequest(params)
      // config can carry command credentials. Local paths and sandbox grants belong to this host.
      const safe = { ...params }
      for (const key of [
        'config',
        'cwd',
        'sandbox',
        'sandboxPolicy',
        'approvalPolicy',
        'approvalsReviewer',
        'collaborationMode'
      ]) {
        delete safe[key]
      }
      return method === 'turn/start' ? safe : { ...safe, dynamicTools }
    }
    return params
  }

  function wrap(
    handlers: CodexAppServerConnectionHandlers,
    reply: (payload: Arguments) => boolean
  ) {
    return {
      ...handlers,
      onServerRequest(request) {
        if (typeof request.id === 'string' && request.id.startsWith(promptPrefix)) {
          reply({ id: request.id, error: { code: -32600, message: 'Reserved id' } })
        } else if (request.method === 'item/tool/call') {
          void invoke(request, handlers).then(
            (result) => reply({ id: request.id, result }),
            () => reply({ id: request.id, result: { success: false, contentItems: [] } })
          )
        } else {
          handlers.onServerRequest?.(request)
        }
      },
      onNotification(method, params) {
        if (method === 'roan/live/cancelTools') {
          interrupt()
          return
        }
        if (method === 'turn/completed') {
          interrupt()
        }
        const item = record(params) ? params.item : undefined
        if (
          record(item) &&
          item.type === 'dynamicToolCall' &&
          typeof item.tool === 'string' &&
          (fileTools.has(item.tool) || item.tool === 'Bash')
        ) {
          return
        }
        handlers.onNotification?.(method, params)
      }
    } satisfies CodexAppServerConnectionHandlers
  }
  return {
    wireParams,
    threadReply: permissions.threadReply,
    wrap,
    answer,
    interrupt,
    setLocalToolPermission: permissions.setLocalToolPermission
  }
}
