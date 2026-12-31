import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { runProcess } from '@roan/process-host'
import { expect, it, vi } from 'vitest'
import { projectContext } from './context'
import { localTools } from './local-tools'

// Do not pick up the developer's personal skills in these local workspace fixtures.
vi.mock('../../skills/discovery/skill-native-discovery', () => ({
  discoverSkills: async () => ({ skills: [] })
}))

it.each(['folder', 'repository', 'remote'] as const)(
  'keeps %s files local and readable without a provider install or a repository association',
  async (kind) => {
    const cwd = await mkdtemp(join(tmpdir(), '本机 项目 '))
    const signal = new AbortController().signal
    const git = async (...args: string[]) => {
      const result = await runProcess({
        program: 'git',
        args,
        cwd,
        signal,
        timeoutMs: 4000,
        maxOutputBytes: 12000
      })
      expect(result.code).toBe(0)
    }
    try {
      if (kind !== 'folder') {
        await git('init', '--quiet')
      }
      if (kind === 'remote') {
        await git('remote', 'add', 'origin', 'https://fictional.example.invalid/project.git')
      }
      const file = join(cwd, '说明 文档.txt')
      await writeFile(file, 'local-only-value')
      await writeFile(join(cwd, 'AGENTS.md'), 'project rules')
      await writeFile(join(cwd, 'CLAUDE.md'), 'workspace rules')
      const tools = localTools(
        cwd,
        {},
        (spec) => runProcess(spec),
        () => 'rg',
        signal
      )
      for (const provider of ['claude', 'codex'] as const) {
        const context = await projectContext(cwd, provider, signal, null, cwd)
        expect(context.instructions).toContain(cwd)
        expect(context.instructions).toContain('project rules')
        expect(context.instructions).toContain('workspace rules')
        expect(context.instructions).not.toContain('local-only-value')
        expect(context.instructions).not.toContain('fictional.example.invalid')
        expect(await tools('LS', {}, signal)).toContain('说明 文档.txt')
        expect(await tools('Read', { file_path: file }, signal)).toContain('local-only-value')
        await tools('Write', { file_path: `${provider} 结果.txt`, content: provider }, signal)
        expect(await readFile(join(cwd, `${provider} 结果.txt`), 'utf8')).toBe(provider)
      }
    } finally {
      await rm(cwd, { recursive: true, force: true })
    }
  }
)
