const ROAN_JOURNAL_SESSION_MARKER = '#roan-journal:'

export function buildRoanJournalSessionPath(dbPath: string, roanSessionId: string): string {
  return `${dbPath}${ROAN_JOURNAL_SESSION_MARKER}${roanSessionId}`
}

export function splitRoanJournalSessionPath(
  filePath: string
): { dbPath: string; roanSessionId: string } | null {
  const index = filePath.lastIndexOf(ROAN_JOURNAL_SESSION_MARKER)
  if (index <= 0) {
    return null
  }
  const dbPath = filePath.slice(0, index)
  const roanSessionId = filePath.slice(index + ROAN_JOURNAL_SESSION_MARKER.length)
  if (
    !roanSessionId ||
    roanSessionId.includes('/') ||
    roanSessionId.includes('\\') ||
    roanSessionId.includes('#')
  ) {
    return null
  }
  return { dbPath, roanSessionId }
}

export function isRoanJournalSessionPath(filePath: string): boolean {
  return splitRoanJournalSessionPath(filePath) !== null
}

export const ORCA_DEVIN_PREFIX = 'orca-devin-'
