import process from 'node:process'
import {
  isRoanInternalChildName,
  ROAN_INTERNAL_CHILD_FLAG
} from '../../../../src/shared/runtime/roand-internal-child'

async function bootRoandBunBinary(): Promise<void> {
  if (process.argv[2] === ROAN_INTERNAL_CHILD_FLAG) {
    const childName = process.argv[3] ?? ''
    const remainingArgs = process.argv.slice(4)
    if (!isRoanInternalChildName(childName)) {
      process.stderr.write(`Unknown internal ROAN IDE child target: ${childName}\n`)
      process.exit(1)
    }
    if (childName === 'cli') {
      process.argv = [process.argv[0] ?? process.execPath, process.execPath, ...remainingArgs]
      const cliCwd =
        typeof process.env.ROAN_CLI_CWD === 'string' && process.env.ROAN_CLI_CWD.length > 0
          ? process.env.ROAN_CLI_CWD
          : process.cwd()
      if (remainingArgs[0] === 'mcp' && remainingArgs[1] === 'stdio-bridge') {
        const { main } = await import('../../../../src/cli/index')
        await main(remainingArgs, cliCwd)
      } else {
        await import('../../../../src/cli/runtime/app-launch/packaged-cli-interpreter')
        const { runCliExecutable } = await import('../../../../src/cli/cli-main')
        await runCliExecutable(remainingArgs, cliCwd)
      }
      return
    }
    const { dispatchRoandInternalMainChild } = await import('./roand-internal-child-dispatch')
    await dispatchRoandInternalMainChild(childName, remainingArgs)
    return
  }

  await import('../../../../src/main/roand/main')
}

void bootRoandBunBinary().catch((error: unknown) => {
  console.error('[roand-bun] Fatal startup error:', error)
  process.exit(1)
})
