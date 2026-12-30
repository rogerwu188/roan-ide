import { describe, expect, it } from 'vitest'
import { normalizePrivilegedExternalUrl } from './privileged-window-navigation'

describe('normalizePrivilegedExternalUrl', () => {
  it('allows exact ROAN IDE support mailto and safe http(s) URLs', () => {
    expect(normalizePrivilegedExternalUrl('mailto:help@roan.example.com')).toBe('mailto:help@roan.example.com')
    expect(normalizePrivilegedExternalUrl('  MAILTO:Help@roan.example.com  ')).toBe(
      'MAILTO:Help@roan.example.com'
    )
    expect(normalizePrivilegedExternalUrl('https://console.agents.roan.example.com')).toBe(
      'https://console.agents.roan.example.com/'
    )
  })

  it('rejects arbitrary mailto recipients, query headers, and non-http schemes', () => {
    const unownedDomain = ['roan', 'ai'].join('.')
    expect(normalizePrivilegedExternalUrl(`mailto:help@${unownedDomain}`)).toBeNull()
    expect(normalizePrivilegedExternalUrl('mailto:someone-else@roan.example.com')).toBeNull()
    expect(
      normalizePrivilegedExternalUrl('mailto:help@roan.example.com?body=hello&attach=/etc/passwd')
    ).toBeNull()
    expect(
      normalizePrivilegedExternalUrl('mailto:help@roan.example.com?bcc=attacker@example.com')
    ).toBeNull()
    expect(normalizePrivilegedExternalUrl('mailto:someone-else@example.com')).toBeNull()
    expect(
      normalizePrivilegedExternalUrl('mailto:help@roan.example.com%0Abcc:attacker@example.com')
    ).toBeNull()
    expect(normalizePrivilegedExternalUrl('javascript:alert(1)')).toBeNull()
    expect(normalizePrivilegedExternalUrl('file:///etc/passwd')).toBeNull()
  })
})
