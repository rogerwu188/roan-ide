import { quotaResponse } from '../../shared/roan/member-quota'
import type { PoolDefinition } from '../../shared/roan/automations'
import { ROAN_DEFAULT_SCHEDULER_URL, schedulerOrigin } from '../../shared/roan/scheduler-url'
import { taskModelBody } from '../../shared/roan/task-model'
import { taskRepositoryFields } from '../../shared/roan/task-repository'
import {
  getPresentNonBlankStringFlag,
  getPromptFlag,
  getRequiredStringFlag
} from '../arguments/flags'
import { RuntimeClientError } from '../runtime/connection/types'

type Flags = Map<string, string | boolean>
const hostFlags = [
  'worktree',
  'workspace',
  'project-host-setup',
  'parent-worktree',
  'bot',
  'retry-launch',
  'retry-request',
  'surface',
  'focus',
  'activate'
]

function invalid(message: string): never {
  throw new RuntimeClientError('invalid_argument', message)
}

// A new prompt can run without the desktop. Existing tabs, host-bound operations,
// and replays must stay on the runtime that owns them.
function targetsComputePool(command: string, flags: Flags): boolean {
  const environment = getPresentNonBlankStringFlag(flags, 'environment')
  const host = getPresentNonBlankStringFlag(flags, 'host')
  const explicitPool = environment === 'pool' || host === 'pool'
  if (
    (environment && environment !== 'pool') ||
    (host && host !== 'pool') ||
    flags.has('pairing-code') ||
    hostFlags.some((name) => flags.has(name))
  ) {
    if (explicitPool) {
      invalid('A compute pool task cannot also target an IDE host or interactive session.')
    }
    return false
  }
  if (explicitPool) {
    return true
  }
  const inherited = process.env.ROAN_ENVIRONMENT?.trim()
  if (process.env.ROAN_PAIRING_CODE?.trim() || (inherited && inherited !== 'pool')) {
    return false
  }
  if (command === 'automations run') {
    // IDE automation IDs are UUIDs, pool IDs start with a_.
    return getRequiredStringFlag(flags, 'id').startsWith('a_')
  }
  return command === 'automations create' || flags.has('prompt')
}

async function poolRequest(command: string, flags: Flags) {
  if (command === 'automations run') {
    const id = getRequiredStringFlag(flags, 'id')
    if (!/^[\w-]+$/.test(id)) {
      invalid('Invalid compute pool automation ID.')
    }
    return { path: `/v1/automations/${id}/run`, body: undefined }
  }
  const automation = command === 'automations create'
  const supported = new Set([
    'environment',
    'host',
    'json',
    'project',
    'repo',
    'base-branch',
    'name',
    'prompt',
    ...(automation ? ['trigger', 'schedule', 'day', 'time'] : ['agent', 'model', 'effort'])
  ])
  for (const flag of flags.keys()) {
    if (!supported.has(flag)) {
      invalid(
        `--${flag} is not supported by the compute pool. Remove it or select an IDE environment explicitly.`
      )
    }
  }
  const prompt = getPromptFlag(flags)
  const project = getPresentNonBlankStringFlag(flags, 'project') ?? process.env.AR_PROJECT?.trim()
  if (!project) {
    invalid('Set --project or AR_PROJECT for the compute pool.')
  }
  const repo = getPresentNonBlankStringFlag(flags, 'repo')
  const baseRef = getPresentNonBlankStringFlag(flags, 'base-branch')
  const repository = taskRepositoryFields({ prompt, repo, baseRef, push: false })
  if (!repository || (baseRef && !repo)) {
    invalid(
      'Provide --repo owner/name or a credential-free clone URL with an optional --base-branch.'
    )
  }
  const name = getPresentNonBlankStringFlag(flags, 'name')
  if (command === 'worktree create' && !name) {
    invalid('Missing --name')
  }
  if (automation) {
    const { getPoolSchedule } = await import('../automations/automation-handler-flags.js')
    const body: PoolDefinition = {
      name: name ?? invalid('Missing --name'),
      project,
      prompt,
      task_type: null,
      repo: repo ?? null,
      base_ref: baseRef ?? null,
      schedule: getPoolSchedule(flags)
    }
    return { path: '/v1/automations', body }
  }
  const agent = getRequiredStringFlag(flags, 'agent')
  if (!['codex', 'claude', 'claude_code', 'gemini', 'auto'].includes(agent)) {
    invalid('Choose --agent auto, codex, claude or gemini for the compute pool.')
  }
  const model = getPresentNonBlankStringFlag(flags, 'model')
  const reasoningEffort = getPresentNonBlankStringFlag(flags, 'effort')
  if (!model && reasoningEffort) {
    invalid('--effort requires --model.')
  }
  return {
    path: '/v1/tasks',
    body: {
      project,
      prompt,
      title: name,
      source: 'cli',
      client: 'cli',
      client_app: 'ROAN IDE',
      adapter: agent === 'auto' ? undefined : agent === 'claude' ? 'claude_code' : agent,
      ...repository,
      ...taskModelBody({ model, reasoningEffort })
    }
  }
}

export async function tryComputePool(
  commandPath: readonly string[],
  flags: Flags
): Promise<boolean> {
  const command = commandPath.join(' ')
  if (
    !['agent launch', 'worktree create', 'automations create', 'automations run'].includes(command)
  ) {
    return false
  }
  if (!targetsComputePool(command, flags)) {
    if (command === 'agent launch' && flags.has('project')) {
      invalid('--project on agent launch requires a compute pool prompt.')
    }
    return false
  }
  const { path, body } = await poolRequest(command, flags)
  const base = schedulerOrigin(process.env.ROAN_SCHEDULER_URL?.trim() || ROAN_DEFAULT_SCHEDULER_URL)
  if (!base) {
    invalid('ROAN_SCHEDULER_URL must be an HTTPS origin. HTTP is allowed only on loopback.')
  }
  const key = process.env.AR_KEY?.trim()
  if (!key) {
    throw new RuntimeClientError('unauthorized', 'Set AR_KEY for the ROAN compute pool.')
  }
  // A lost reply may still mean a successful submission. Never retry on another host.
  const response = await fetch(base + path, {
    method: 'POST',
    headers: { Authorization: `Bearer ${key}`, 'Content-Type': 'application/json' },
    redirect: 'error',
    signal: AbortSignal.timeout(20_000),
    body: JSON.stringify(body)
  })
  if (!response.ok) {
    if (response.status === 402) {
      const message = quotaResponse(response.status, await response.json().catch(() => null))
      if (message) {
        throw new RuntimeClientError('pool_error', message.replaceAll(key, '[redacted]'))
      }
    }
    throw new RuntimeClientError(
      'pool_error',
      `Compute pool request failed (HTTP ${response.status}).`
    )
  }
  const data = await response.json()
  const id = command === 'automations run' ? data?.task_id : data?.id
  if (typeof id !== 'string' || !/^[\w-]+$/.test(id)) {
    throw new RuntimeClientError(
      'pool_error',
      'The compute pool returned no task or automation ID.'
    )
  }
  const result = { id, environment: 'pool' }
  console.log(flags.has('json') ? JSON.stringify({ ok: true, result }) : `ROAN compute pool: ${id}`)
  return true
}
