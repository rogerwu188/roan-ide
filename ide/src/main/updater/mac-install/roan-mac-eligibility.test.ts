import { describe, expect, it } from 'vitest'
import { needsManualMacUpdate } from './roan-mac-eligibility'

const RUNNING = '/Applications/ROAN IDE.app/Contents/MacOS/ROAN IDE'
const SIGNED = [
  'Authority=Developer ID Application: Example Corporation (AB12CD34EF)',
  'Authority=Developer ID Certification Authority',
  'Authority=Apple Root CA',
  'TeamIdentifier=AB12CD34EF'
].join('\n')
const NOTARIZED = `${RUNNING}: accepted\nsource=Notarized Developer ID`

function probe(codesign: string | Error, spctl: string | Error) {
  return async (tool: string): Promise<string> => {
    const answer = tool.endsWith('codesign') ? codesign : spctl
    if (answer instanceof Error) {
      throw answer
    }
    return answer
  }
}

describe('needsManualMacUpdate', () => {
  it('updates a signed and notarized copy in the app', async () => {
    expect(await needsManualMacUpdate('darwin', RUNNING, probe(SIGNED, NOTARIZED))).toBe(false)
  })

  it('does not fall back to a manual install when Gatekeeper is too slow to answer', async () => {
    const killed = Object.assign(new Error('timed out'), { killed: true, signal: 'SIGTERM', code: null })
    expect(await needsManualMacUpdate('darwin', RUNNING, probe(SIGNED, killed))).toBe(false)
  })

  it('needs a manual install when Gatekeeper rejects the copy', async () => {
    const rejected = Object.assign(new Error('rejected'), { code: 3 })
    expect(await needsManualMacUpdate('darwin', RUNNING, probe(SIGNED, rejected))).toBe(true)
  })

  it('needs a manual install for a temporary signature', async () => {
    const adhoc = 'Signature=adhoc\nTeamIdentifier=not set'
    expect(await needsManualMacUpdate('darwin', RUNNING, probe(adhoc, NOTARIZED))).toBe(true)
  })

  it.each([
    '/Volumes/ROAN IDE/ROAN IDE.app/Contents/MacOS/ROAN IDE',
    '/private/var/folders/x/AppTranslocation/1/d/ROAN IDE.app/Contents/MacOS/ROAN IDE'
  ])('needs a manual install when running from %s', async (executable) => {
    expect(await needsManualMacUpdate('darwin', executable, probe(SIGNED, NOTARIZED))).toBe(true)
  })

  it('leaves other platforms alone', async () => {
    expect(await needsManualMacUpdate('win32', 'C:\\ROAN IDE.exe')).toBe(false)
  })
})
