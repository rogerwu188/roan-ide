import { execFile } from 'node:child_process'
import { promisify } from 'node:util'

const execute = promisify(execFile)

// Gatekeeper takes 3 s on an idle laptop and far longer on one that is running tasks.
const TIMEOUT_MS = 60_000

async function inspect(tool: string, args: string[]): Promise<string> {
  const { stderr } = await execute(tool, args, {
    encoding: 'utf8',
    timeout: TIMEOUT_MS,
    maxBuffer: 64 * 1024,
    env: { LC_ALL: 'C' }
  })
  return stderr
}

// A tool that answered "no" exits with a numeric status. One that was killed, or could not start, said nothing.
function refused(error: unknown): boolean {
  return typeof (error as { code?: unknown } | null)?.code === 'number'
}

// Assess the running copy before letting Squirrel stage anything. Never sign or change it.
export async function needsManualMacUpdate(
  platform: string,
  executable: string,
  probe = inspect
): Promise<boolean> {
  if (platform !== 'darwin') {
    return false
  }
  const bundle = /^(\/.+\.app)\/Contents\/MacOS\/[^/]+$/.exec(executable)?.[1]
  if (!bundle || bundle.startsWith('/Volumes/') || bundle.includes('/AppTranslocation/')) {
    return true
  }
  let info: string
  try {
    info = await probe('/usr/bin/codesign', ['--display', '--verbose=4', bundle])
  } catch {
    return true
  }
  if (
    !/^Authority=Developer ID Application: .+$/m.test(info) ||
    !/^TeamIdentifier=[A-Z0-9]{10}$/m.test(info) ||
    /^Signature=adhoc$/m.test(info)
  ) {
    return true
  }
  try {
    const assessment = await probe('/usr/sbin/spctl', [
      '--assess',
      '--type',
      'execute',
      '--verbose=4',
      bundle
    ])
    return !/^source=Notarized Developer ID$/m.test(assessment)
  } catch (error) {
    // No answer in time must not send a correctly signed copy to a manual install.
    // Squirrel still verifies the downloaded app against this copy's signature.
    return refused(error)
  }
}
