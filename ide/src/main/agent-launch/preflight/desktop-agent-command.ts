/** A live transport can use the app as Node, but running it as a CLI opens a second desktop. */
export function isDesktopAgentCommand(
  command: string,
  env: NodeJS.ProcessEnv = process.env
): boolean {
  return (
    process.versions.electron !== undefined &&
    command === process.execPath &&
    env.ELECTRON_RUN_AS_NODE !== '1'
  )
}
