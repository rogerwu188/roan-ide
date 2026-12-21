import { execFile } from 'node:child_process'
import { promisify } from 'node:util'

const execute = promisify(execFile)

async function inspect(tool: string, args: string[]): Promise<string> {
  const { stderr } = await execute(tool, args, {
    encoding: 'utf8',
    timeout: 5000,
    maxBuffer: 64 * 1024,
    env: { LC_ALL: 'C' }
  })
  return stderr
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
  try {
    const info = await probe('/usr/bin/codesign', ['--display', '--verbose=4', bundle])
    if (
      !/^Authority=Developer ID Application: .+$/m.test(info) ||
      !/^TeamIdentifier=[A-Z0-9]{10}$/m.test(info) ||
      /^Signature=adhoc$/m.test(info)
    ) {
      return true
    }
    const assessment = await probe('/usr/sbin/spctl', [
      '--assess',
      '--type',
      'execute',
      '--verbose=4',
      bundle
    ])
    return !/^source=Notarized Developer ID$/m.test(assessment)
  } catch {
    return true
  }
}
