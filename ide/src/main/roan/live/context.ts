import { join } from 'node:path'
import { runProcess } from '@roan/process-host'
import { discoverSkills } from '../../skills/discovery/skill-native-discovery'
import { isNativeChatSkillForAgent } from '../../../shared/native-chat/input/commands/native-chat-skill-visibility'
import { LiveWorktree } from './worktree'
import type { PoolProvider } from '../../../shared/roan/pool-selection'

export async function projectContext(
  cwd: string,
  provider: PoolProvider,
  signal: AbortSignal,
  instructions: string | null,
  home: string
) {
  const root = new LiveWorktree(cwd)
  const [git, skills, ...files] = await Promise.all([
    runProcess({
      program: 'git',
      args: [
        '--no-optional-locks',
        '-c',
        'core.fsmonitor=false',
        'status',
        '--short',
        '--branch',
        '--',
        '.'
      ],
      cwd,
      timeoutMs: 4000,
      maxOutputBytes: 12000,
      signal
    })
      .then((result) => (result.code === 0 ? result.stdout : ''))
      .catch(() => ''),
    discoverSkills({
      cwd,
      repos: [],
      signal,
      providerRootOverrides: { [provider]: join(home, 'skills') }
    })
      .then((list) =>
        list.skills
          .filter((item) => isNativeChatSkillForAgent(provider, item, list))
          .map(({ name, description, skillFilePath }) => ({
            name,
            description,
            path: skillFilePath
          }))
      )
      .catch(() => []),
    ...['CLAUDE.md', 'AGENTS.md'].map(async (name) => {
      const content = await root.read(name).catch(() => '')
      return content && `${name}\n${content.slice(0, 16000)}`
    })
  ])
  signal.throwIfAborted()
  const system = [
    '<local_environment>',
    'The workspace is a folder on the user computer. It is not on the worker. Use the provided local tools directly, including LS, Read, Edit and Write. No clone, repository, remote or upload is needed.',
    `Working directory: ${cwd}`,
    `Platform: ${process.platform} ${process.arch}`,
    'Use the local Bash tool with the executable in ROAN_CLI_COMMAND for browser and computer commands. Load the guides with skills get roan-cli and skills get computer-use.',
    instructions,
    git
      ? `Git status:\n${git}`
      : 'Git status unavailable. Use LS on the working directory to inspect the folder.',
    ...files,
    skills.length > 0 &&
      `Available skills:\n${skills
        .map((s) => `${s.name}: ${s.description} (${s.path})`)
        .join('\n')
        .slice(0, 12000)}`,
    '</local_environment>'
  ]
    .filter(Boolean)
    .join('\n\n')
  return {
    instructions: system,
    prompts: { home, skills: skills.map(({ name, path }) => ({ name, path })) }
  }
}
