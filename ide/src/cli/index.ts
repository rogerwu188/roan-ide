#!/usr/bin/env node
import './runtime/app-launch/packaged-cli-interpreter'

// The SSH bridge runs here, but ROAN_CLI_CWD carries the remote caller's directory.
function resolveInvocationCwd(): string {
  const override = process.env.ROAN_CLI_CWD
  return typeof override === 'string' && override.length > 0 ? override : process.cwd()
}

export async function main(
  argv = process.argv.slice(2),
  cwd = resolveInvocationCwd(),
  configureExecutable?: (commandPath: readonly string[]) => void
): Promise<void> {
  if (argv[0] === 'acp' || argv[0] === 'muse') {
    const { terminalChat } = await import('./terminal-chat/terminal-chat.js')
    await terminalChat(argv.slice(1), cwd, argv[0])
    return
  }
  if (argv[0] === 'mcp' && argv[1] === 'stdio-bridge') {
    const { runMcpStdioBridge } = await import('./mcp/mcp-stdio-bridge.js')
    await runMcpStdioBridge(argv.slice(2), cwd)
    return
  }
  const { runCliMain } = await import('./cli-main.js')
  await runCliMain(argv, cwd, configureExecutable)
}

if (require.main === module) {
  const argv = process.argv.slice(2)
  const cwd = resolveInvocationCwd()
  if (
    argv[0] === 'acp' ||
    argv[0] === 'muse' ||
    (argv[0] === 'mcp' && argv[1] === 'stdio-bridge')
  ) {
    void main(argv, cwd).catch((error: unknown) => {
      console.error(error instanceof Error ? error.message : String(error))
      process.exitCode = 1
    })
  } else {
    void import('./cli-main.js').then(({ runCliExecutable }) => runCliExecutable(argv, cwd))
  }
}
