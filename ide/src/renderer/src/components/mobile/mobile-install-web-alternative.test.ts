import { describe, expect, it } from 'vitest'
import { decideWebPairingStartup, parseWebPairingInput } from '../../web/pairing/web-pairing'

// The official browser web client only accepts runtime-scope access links; the mobile pairing QR
// (`scope: 'mobile'`) must never be auto-paired there. The mobile unavailable notice states this limit.
function encodeOffer(scope?: 'mobile' | 'runtime'): string {
  const offer = {
    v: 2,
    endpoint: 'ws://127.0.0.1:6768',
    deviceToken: 'synthetic-device-token',
    publicKeyB64: 'c3ludGhldGljLXB1YmxpYy1rZXk',
    ...(scope ? { scope } : {})
  }
  return Buffer.from(JSON.stringify(offer), 'utf-8')
    .toString('base64')
    .replace(/\+/g, '-')
    .replace(/\//g, '_')
    .replace(/=+$/, '')
}

describe('browser web client pairing boundary', () => {
  it('never auto-saves a mobile-scope pairing QR and only auto-pairs runtime access links', () => {
    const mobileOffer = encodeOffer('mobile')
    const runtimeOffer = encodeOffer('runtime')

    expect(parseWebPairingInput(mobileOffer)).toMatchObject({ scope: 'mobile' })
    expect(decideWebPairingStartup({ initialPairingInput: mobileOffer, storedEnvironment: null })).toEqual({
      kind: 'show-connect',
      initialPairingInput: mobileOffer
    })
    expect(parseWebPairingInput(runtimeOffer)).toMatchObject({ scope: 'runtime' })
    expect(
      decideWebPairingStartup({ initialPairingInput: runtimeOffer, storedEnvironment: null })
    ).toMatchObject({ kind: 'auto-save-runtime-offer' })
  })
})
