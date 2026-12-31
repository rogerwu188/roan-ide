import { describe, expect, it } from 'vitest'
import {
  isRoanLoginDeepLinkUrl,
  isRoanSchemeUrl,
  normalizeLoginServer,
  parseRoanLoginServer
} from './roan-login-link'

const login = (server: string): string => `roan://login?server=${encodeURIComponent(server)}`

describe('roan://login link parsing', () => {
  it('recognizes only the login host', () => {
    expect(isRoanLoginDeepLinkUrl('roan://login')).toBe(true)
    expect(isRoanLoginDeepLinkUrl('roan://login/')).toBe(true)
    expect(isRoanLoginDeepLinkUrl(login('https://agents.roan.example.com'))).toBe(true)
    for (const other of [
      'roan://auth?code=x&state=y',
      'roan://login/extra',
      'roan://loginx',
      'https://login?server=agents.roan.example.com',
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
    expect(isRoanSchemeUrl('https://agents.roan.example.com')).toBe(false)
    expect(isRoanSchemeUrl('')).toBe(false)
  })

  it('extracts the server origin the dispatch page sends', () => {
    expect(parseRoanLoginServer(login('https://agents.roan.example.com'))).toBe('https://agents.roan.example.com')
    expect(parseRoanLoginServer(login('https://agents.roan.example.com/'))).toBe(
      'https://agents.roan.example.com'
    )
    expect(parseRoanLoginServer(login('https://Mirror.roan.example.com:8443'))).toBe(
      'https://mirror.roan.example.com:8443'
    )
    expect(parseRoanLoginServer('roan://login?server=agents.roan.example.com')).toBeNull()
    expect(parseRoanLoginServer('roan://login?site=https%3A%2F%2Fcorp.example')).toBe(
      'https://corp.example'
    )
    expect(
      parseRoanLoginServer('roan://login?server=https://a.example&site=https://b.example')
    ).toBeNull()
  })

  it('returns no server when absent or not a plain https origin', () => {
    expect(parseRoanLoginServer('roan://login')).toBeNull()
    expect(parseRoanLoginServer('roan://login?server=')).toBeNull()
    expect(parseRoanLoginServer('roan://auth?server=https://agents.roan.example.com')).toBeNull()
    for (const server of [
      'http://agents.roan.example.com',
      'http://127.0.0.1:8787',
      'ftp://agents.roan.example.com',
      'javascript:alert(1)',
      'https://user:pw@agents.roan.example.com',
      'https://agents.roan.example.com/admin',
      'https://agents.roan.example.com/?a=b',
      'https://agents.roan.example.com/#x'
    ]) {
      expect(parseRoanLoginServer(login(server))).toBeNull()
      expect(normalizeLoginServer(server)).toBeNull()
    }
  })
})
