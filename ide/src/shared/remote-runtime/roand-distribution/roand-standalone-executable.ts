/** Standalone compiled `roand` executable names used by zero-Node distribution slots. */
export const ROAND_STANDALONE_POSIX_EXECUTABLE = 'roand'
export const ROAND_STANDALONE_WINDOWS_EXECUTABLE = 'roand.exe'

export function roandStandaloneExecutable(target: string): string {
  return target === 'win32' || target.startsWith('win32-')
    ? ROAND_STANDALONE_WINDOWS_EXECUTABLE
    : ROAND_STANDALONE_POSIX_EXECUTABLE
}
