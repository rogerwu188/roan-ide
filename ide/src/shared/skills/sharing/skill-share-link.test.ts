import { expect, it } from 'vitest'
import { parseSkillShareLink, skillShareIdFromArguments } from './skill-share-link'

it('binds a share to its approved origin, including the port, without trusting a deep link to select a server', () => {
  const site = 'https://lab.example:8443'
  expect(parseSkillShareLink('roan://skills/share/Atlas_7', site)).toEqual({
    id: 'Atlas_7',
    origin: site
  })
  const main = 'https://agents.roan.example.com/skills/share/Atlas_7'
  expect(parseSkillShareLink(main, site)).toBeNull()
  expect(skillShareIdFromArguments([main], site)).toBeNull()
  expect(skillShareIdFromArguments([main], 'https://agents.roan.example.com')).toBe('Atlas_7')
  expect(skillShareIdFromArguments(['https://lab.example:8443/skills/share/Atlas_7'], site)).toBe(
    'Atlas_7'
  )
  expect(parseSkillShareLink('https://lab.example:8443/skills/share/Atlas_7', site)?.origin).toBe(
    site
  )
  for (const value of [
    'https://lab.example',
    'https://lab.example.bad:8443',
    'https://lab.example:8443@bad.example',
    'https://user@lab.example:8443',
    'http://localhost:9999',
    'https://agents.roan.example.com:8000'
  ]) {
    expect(parseSkillShareLink(`${value}/skills/share/ref`, site)).toBeNull()
  }
  expect(parseSkillShareLink('roan://skills/share/ref?server=https://bad.example', site)).toBeNull()
})
