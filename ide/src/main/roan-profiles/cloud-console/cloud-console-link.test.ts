import { expect, it } from 'vitest'
import { consoleLink } from './cloud-console-link'

it('opens the console only on a valid site without passing credentials or accepting an arbitrary target', () => {
  expect(consoleLink('https://example.test:8443/', 'home')).toBe('https://example.test:8443/admin')
  expect(consoleLink('http://127.0.0.1:9000', 'home')).toBe('http://127.0.0.1:9000/admin')
  for (const value of [
    'https://user:pw@example.test',
    'http://example.test',
    'javascript:alert(1)',
    'https://example.test?token=test',
    'https://example.test/other'
  ]) {
    expect(consoleLink(value, 'home')).toBeNull()
  }
})
