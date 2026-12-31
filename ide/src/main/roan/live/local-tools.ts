import { randomUUID } from 'node:crypto'
import type { ProcessSpec, ProcessResult } from '@roan/process-host/process-spec'
import { LiveWorktree, integer, text, type Arguments, type ChangePreview } from './worktree.ts'

export type ToolRunner = (
  spec: ProcessSpec,
  output?: (chunk: string) => void
) => Promise<ProcessResult>

type ShellJob = {
  stop: AbortController
  output: string
  done?: boolean
  result?: Promise<string>
}

export function localTools(
  cwd: string,
  env: NodeJS.ProcessEnv,
  run: ToolRunner,
  rg: () => string,
  signal: AbortSignal
) {
  const tree = new LiveWorktree(cwd)
  const jobs = new Map<string, ShellJob>()
  const windows = process.platform === 'win32'
  const shell = windows ? (process.env.ComSpec ?? 'cmd.exe') : '/bin/bash'
  const bash = async (args: Arguments, turn: AbortSignal) => {
    const command = text(args, 'command')
    const id = randomUUID()
    const background = args.run_in_background === true
    const job: ShellJob = { stop: new AbortController(), output: '' }
    const cancellation = AbortSignal.any([signal, job.stop.signal, ...(background ? [] : [turn])])
    if (background) {
      for (const [key, existing] of jobs) {
        if (jobs.size < 32) {
          break
        }
        if (existing.done) {
          jobs.delete(key)
        }
      }
      if (jobs.size >= 32) {
        throw new Error('Too many running commands')
      }
      jobs.set(id, job)
    }
    const result = run(
      {
        program: shell,
        args: windows ? ['/d', '/s', '/c', command] : ['-c', command],
        cwd,
        env,
        signal: cancellation,
        detached: !windows,
        terminationBarrier: 'wait-for-posix-group',
        timeoutMs: Math.max(1, integer(args.timeout, background ? 600000 : 120000, 600000)),
        maxOutputBytes: 128000
      },
      (chunk) => {
        job.output = (job.output + chunk).slice(-128000)
      }
    )
      .then(({ stdout, stderr, code, timedOut }) => {
        job.output = [stdout, stderr, timedOut ? 'Timed out' : code ? `Exit code ${code}` : '']
          .filter(Boolean)
          .join('\n')
        if (!background && (timedOut || code !== 0)) {
          throw new Error(job.output || 'Command interrupted')
        }
        return job.output
      })
      .finally(() => {
        job.done = true
      })
    if (!background) {
      return result
    }
    job.result = result.catch((error: unknown) => (job.output = String(error)))
    return `Command running in background with ID: ${id}`
  }

  const search = async (name: string, args: Arguments, turn: AbortSignal) => {
    const root = await tree.path(typeof args.path === 'string' ? args.path : '.')
    const flags = ['--no-config', '--hidden', '--glob', '!.git', '--no-follow']
    const pattern = text(args, 'pattern')
    if (name === 'Glob') {
      flags.push('--files', '--glob', pattern)
    } else {
      if (args.output_mode === 'content') {
        if (args['-n'] !== false) {
          flags.push('-n')
        }
        for (const flag of ['-A', '-B', '-C']) {
          const count = integer(args[flag] ?? (flag === '-C' ? args.context : undefined), 0, 100)
          if (count) {
            flags.push(flag, String(count))
          }
        }
      } else {
        flags.push(args.output_mode === 'count' ? '--count' : '--files-with-matches')
      }
      if (args['-i']) {
        flags.push('-i')
      }
      if (args.multiline) {
        flags.push('-U', '--multiline-dotall')
      }
      if (args.glob) {
        flags.push('--glob', text(args, 'glob'))
      }
      if (args.type) {
        flags.push('--type', text(args, 'type'))
      }
      flags.push('-e', pattern)
    }
    const result = await run({
      program: rg(),
      args: [...flags, '--', root],
      cwd,
      signal: turn,
      maxOutputBytes: 256000,
      timeoutMs: 15000,
      killOnOutputLimit: false
    })
    if (result.code !== 0 && result.code !== 1) {
      throw new Error(result.stderr || 'Search failed')
    }
    const offset = integer(args.offset, 0)
    return (
      result.stdout
        .split('\n')
        .slice(offset, offset + (integer(args.head_limit, 250) || 10000))
        .join('\n') || 'No matches found'
    )
  }

  return async (
    tool: string,
    args: Arguments,
    request: AbortSignal,
    preview?: ChangePreview
  ): Promise<string> => {
    const turn = AbortSignal.any([signal, request])
    turn.throwIfAborted()
    switch (tool) {
      case 'Read':
        return tree.lines(args)
      case 'LS':
        return tree.list(args)
      case 'Write':
      case 'Edit':
      case 'MultiEdit':
      case 'NotebookEdit':
        return tree.write(tool, args, turn, preview)
      case 'Glob':
      case 'Grep':
        return search(tool, args, turn)
      case 'TodoWrite':
        return 'Todos have been modified successfully.'
      case 'Bash':
        return bash(args, turn)
      case 'BashOutput':
      case 'TaskOutput':
      case 'TaskStop':
      case 'KillShell': {
        const job = jobs.get(
          text(args, args.task_id ? 'task_id' : args.bash_id ? 'bash_id' : 'shell_id')
        )
        if (!job) {
          throw new Error('Unknown task ID')
        }
        if (tool === 'TaskStop' || tool === 'KillShell') {
          job.stop.abort()
          await job.result
          return 'Stopped'
        }
        if (tool === 'TaskOutput' && args.block !== false && !job.done) {
          let timer: NodeJS.Timeout | undefined
          await Promise.race([
            job.result,
            new Promise<void>((resolve) => {
              timer = setTimeout(resolve, integer(args.timeout, 30000, 600000))
            })
          ]).finally(() => clearTimeout(timer))
        }
        return `${job.done ? 'Completed' : 'Running'}\n${job.output}`
      }
      default:
        throw new Error('Unknown local tool')
    }
  }
}
