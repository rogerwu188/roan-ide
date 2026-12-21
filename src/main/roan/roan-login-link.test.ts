import { describe, expect, it } from 'vitest'
import {
  isRoanLoginDeepLinkUrl,
  isRoanSchemeUrl,
  isTrustedLoginServer,
  normalizeLoginServer,
  parseRoanLoginServer,
  sameServerOrigin
} from './roan-login-link'

const login = (server: string): string => `roan://login?server=${encodeURIComponent(server)}`

describe('roan://login link parsing', () => {
  it('recognizes only the login host', () => {
    expect(isRoanLoginDeepLinkUrl('roan://login')).toBe(true)
    expect(isRoanLoginDeepLinkUrl('roan://login/')).toBe(true)
    expect(isRoanLoginDeepLinkUrl(login('https://agents.roan.life'))).toBe(true)
    for (const other of [
      'roan://auth?code=x&state=y',
      'roan://login/extra',
      'roan://loginx',
      'https://login?server=agents.roan.life',
      'roan://whatever',
      '',
      'not a url'
    ]) {
      expect(isRoanLoginDeepLinkUrl(other)).toBe(false)
    }
  })

  it('treats every roan:// link as ours and nothing else', () => {
    expect(isRoanSchemeUrl('roan://unknown-host/path?x=1')).toBe(true)
    expect(isRoanSchemeUrl('roan://login')).toBe(true)
    expect(isRoanSchemeUrl('https://agents.roan.life')).toBe(false)
    expect(isRoanSchemeUrl('')).toBe(false)
  })

  it('extracts the server origin the dispatch page sends', () => {
    expect(parseRoanLoginServer(login('https://agents.roan.life'))).toBe('https://agents.roan.life')
    expect(parseRoanLoginServer(login('https://agents.roan.life/'))).toBe(
      'https://agents.roan.life'
    )
    expect(parseRoanLoginServer(login('https://Mirror.ROAN.life:8443'))).toBe(
      'https://mirror.roan.life:8443'
    )
    expect(parseRoanLoginServer('roan://login?server=agents.roan.life')).toBe(
      'https://agents.roan.life'
    )
  })

  it('returns no server when absent or not a plain https origin', () => {
    expect(parseRoanLoginServer('roan://login')).toBeNull()
    expect(parseRoanLoginServer('roan://login?server=')).toBeNull()
    expect(parseRoanLoginServer('roan://auth?server=https://agents.roan.life')).toBeNull()
    for (const server of [
      'http://agents.roan.life',
      'http://127.0.0.1:8787',
      'ftp://agents.roan.life',
      'javascript:alert(1)',
      'https://user:pw@agents.roan.life',
      'https://agents.roan.life/admin',
      'https://agents.roan.life/?a=b',
      'https://agents.roan.life/#x'
    ]) {
      expect(parseRoanLoginServer(login(server))).toBeNull()
      expect(normalizeLoginServer(server)).toBeNull()
    }
  })
})

describe('login server allow-list', () => {
  it('trusts roan.life and its subdomains over https', () => {
    for (const server of [
      'https://roan.life',
      'https://agents.roan.life',
      'https://mirror.cn.roan.life',
      'https://agents.roan.life:8443'
    ]) {
      expect(isTrustedLoginServer(server, [])).toBe(true)
    }
  })

  it('rejects look-alike and cleartext hosts', () => {
    for (const server of [
      'https://evilroan.life',
      'https://roan.life.evil.example',
      'https://agents.roan.lifex',
      'https://roan-life.example',
      'http://agents.roan.life',
      'https://example.com',
      'not a url'
    ]) {
      expect(isTrustedLoginServer(server, [])).toBe(false)
    }
  })

  it('trusts other hosts only when already saved in the IDE, over https', () => {
    expect(isTrustedLoginServer('https://ar.corp.example', ['https://ar.corp.example'])).toBe(true)
    expect(isTrustedLoginServer('https://ar.corp.example', ['https://ar.corp.example/'])).toBe(true)
    expect(isTrustedLoginServer('https://ar.corp.example', ['https://other.example'])).toBe(false)
    expect(isTrustedLoginServer('https://ar.corp.example:8443', ['https://ar.corp.example'])).toBe(
      false
    )
    // A saved local debug server never makes a cleartext deep link acceptable.
    expect(isTrustedLoginServer('http://127.0.0.1:8787', ['http://127.0.0.1:8787'])).toBe(false)
    expect(isTrustedLoginServer('https://127.0.0.1:8787', ['http://127.0.0.1:8787'])).toBe(false)
  })

  it('compares servers by origin', () => {
    expect(sameServerOrigin('https://agents.roan.life/', 'https://agents.roan.life')).toBe(true)
    expect(sameServerOrigin('https://agents.roan.life:443', 'https://agents.roan.life')).toBe(true)
    expect(sameServerOrigin('https://a.roan.life', 'https://b.roan.life')).toBe(false)
  })
})
