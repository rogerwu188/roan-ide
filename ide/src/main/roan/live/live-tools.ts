import { createHash } from 'node:crypto'
import { validName } from './live-protocol'
import { runProcess, spawnProcess } from '@roan/process-host'
import { Client } from '@modelcontextprotocol/sdk/client/index.js'
import { StreamableHTTPClientTransport } from '@modelcontextprotocol/sdk/client/streamableHttp.js'
import { StdioClientTransport } from '@modelcontextprotocol/sdk/client/stdio.js'
import { McpServer } from '@modelcontextprotocol/sdk/server/mcp.js'
import {
  CallToolRequestSchema,
  CallToolResultSchema,
  ListToolsRequestSchema,
  type CallToolResult,
  type Tool
} from '@modelcontextprotocol/sdk/types.js'
import type { SessionMcpTools } from '../../mcp-servers/session-mcp-tools'
import { cmdShimmedCommand } from '../../bots/bot-tools-claude'
import { bundledRipgrepCommand } from '../../ripgrep/bundled-ripgrep-path'
import { LivePermissionDenied, localServer, type livePermissions } from './approval'
import { localTools, type ToolRunner } from './local-tools'
import { worktreeTools } from './tool-catalog'
import type { Arguments, ChangePreview } from './worktree'

export type LiveToolHost = {
  name: string
  list: () => Promise<Tool[]>
  call: (
    name: string,
    args: Arguments,
    signal: AbortSignal,
    preview?: ChangePreview
  ) => Promise<CallToolResult>
}

// Keep arbitrary local MCP identifiers behind a reversible, connection-local name mapping.
function publicName(value: string) {
  return validName(value)
    ? value
    : `roan_${createHash('sha256').update(value).digest('hex').slice(0, 32)}`
}

const run: ToolRunner = (spec, tap) =>
  runProcess({
    ...spec,
    ...(tap
      ? {
          launch: () => {
            const child = spawnProcess(spec)
            child.stdout?.on('data', (chunk) => tap(String(chunk)))
            child.stderr?.on('data', (chunk) => tap(String(chunk)))
            return { child, withdrawPendingLaunch: () => {} }
          }
        }
      : {})
  })

export function liveToolHosts(input: {
  cwd: string
  env: Record<string, string>
  tools: SessionMcpTools
  readOnly: boolean
  toolFree: boolean
  signal: AbortSignal
}): LiveToolHost[] {
  if (input.toolFree) {
    return []
  }
  const { cwd, tools, signal } = input
  const env = { ...input.env, ...tools.commandEnv }
  for (const key of Object.keys(env)) {
    if (
      /^(ROAN_TEST_KEY|ROAN_MCP_TOKEN|ROAN_AGENT_SESSION_SPAWN_TOKEN|NODE_OPTIONS|ELECTRON_RUN_AS_NODE|ANTHROPIC_.*|OPENAI_.*|CLAUDE_CODE_OAUTH_TOKEN)$/i.test(
        key
      )
    ) {
      delete env[key]
    }
  }
  const local = localTools(cwd, env, run, bundledRipgrepCommand, signal)
  const definitions = input.readOnly
    ? worktreeTools.filter(({ name }) => ['Read', 'Glob', 'Grep', 'LS'].includes(name))
    : worktreeTools
  const hosts: LiveToolHost[] = [
    {
      name: localServer,
      list: async () => definitions,
      async call(name, args, request, preview) {
        if (!definitions.some((tool) => tool.name === name)) {
          throw new Error('Unavailable tool')
        }
        const text = await local(name, args, request, preview)
        return { content: [{ type: 'text', text }] }
      }
    }
  ]
  if (input.readOnly) {
    return hosts
  }
  for (const server of tools.servers) {
    if (server.name === localServer) {
      continue
    }
    let connected: Promise<Client> | undefined
    const connect = async () => {
      signal.throwIfAborted()
      const client = new Client({ name: 'roan-ide', version: '1' })
      const transport =
        'url' in server
          ? new StreamableHTTPClientTransport(new URL(server.url), {
              requestInit: {
                redirect: 'error',
                headers: Object.fromEntries(
                  Object.entries(server.headers ?? {}).map(([key, value]) => [
                    key,
                    value.replace(
                      /\$\{(\w+)\}/g,
                      (_, variable: string) => tools.env[variable] ?? ''
                    )
                  ])
                )
              }
            })
          : new StdioClientTransport({
              ...cmdShimmedCommand(server),
              cwd,
              env: { ...env, ...server.env },
              stderr: 'ignore'
            })
      const close = () => {
        void client.close().catch(() => {})
      }
      signal.addEventListener('abort', close, { once: true })
      try {
        await client.connect(transport, { timeout: 15000, signal })
        return client
      } catch {
        close()
        connected = undefined
        throw new Error('Cannot connect to local tool server')
      }
    }
    const get = () => (connected ??= connect())
    const aliases = new Map<string, string>()
    hosts.push({
      name: publicName(server.name),
      async list() {
        const client = await get()
        const result: Tool[] = []
        let cursor: string | undefined
        do {
          const page = await client.listTools({ cursor }, { signal })
          result.push(...page.tools)
          cursor = page.nextCursor
        } while (cursor && result.length < 512)
        return result.flatMap((tool) => {
          const name = publicName(tool.name)
          if (aliases.has(name) && aliases.get(name) !== tool.name) {
            return []
          }
          aliases.set(name, tool.name)
          return [{ ...tool, name }]
        })
      },
      async call(alias, args, request) {
        const name = aliases.get(alias)
        if (!name) {
          throw new Error('Unknown tool')
        }
        const client = await get()
        return CallToolResultSchema.parse(
          await client.callTool({ name, arguments: args }, undefined, {
            signal: AbortSignal.any([signal, request])
          })
        )
      }
    })
  }
  return hosts
}

export function sdkToolServer(
  host: LiveToolHost,
  permissions: ReturnType<typeof livePermissions>,
  check: () => Promise<void>
) {
  const instance = new McpServer({ name: host.name, version: '1' }, { capabilities: { tools: {} } })
  instance.server.setRequestHandler(ListToolsRequestSchema, async () => ({
    tools: await host.list()
  }))
  instance.server.setRequestHandler(CallToolRequestSchema, async ({ params }, { signal }) => {
    try {
      const request = permissions.requestSignal(signal)
      const selection = permissions.selectionSignal()
      const args = await permissions.authorize(
        host.name,
        params.name,
        params.arguments ?? {},
        request
      )
      await check()
      request.throwIfAborted()
      if (selection.aborted) {
        throw new LivePermissionDenied()
      }
      return await host.call(params.name, args, request)
    } catch (error) {
      const text =
        error instanceof LivePermissionDenied
          ? 'Permission denied'
          : host.name === localServer && error instanceof Error
            ? error.message
            : 'Tool call failed'
      return { isError: true, content: [{ type: 'text', text }] }
    }
  })
  return { type: 'sdk' as const, name: host.name, instance }
}
