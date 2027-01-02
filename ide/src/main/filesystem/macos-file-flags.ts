import { runProcess } from '@roan/process-host'

/** macOS: applies a `chflags` flag list such as `nohidden`; false when it could not. */
export async function changeMacosFileFlags(path: string, flags: string): Promise<boolean> {
  try {
    const result = await runProcess({
      program: '/usr/bin/chflags',
      args: ['-h', flags, path],
      timeoutMs: 2000,
      maxOutputBytes: 8192
    })
    return result.code === 0
  } catch {
    return false
  }
}

export async function showSavedFileInFinder(filePath: string): Promise<void> {
  if (process.platform === 'darwin') {
    await changeMacosFileFlags(filePath, 'nohidden')
  }
}
