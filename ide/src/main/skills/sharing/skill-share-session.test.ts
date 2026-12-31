import { expect, it } from 'vitest'
import { SkillShareSession } from './skill-share-session'

it('allows only the same site and member to resume a rejected upload', async () => {
  let generation = 1
  let account = 'site-a/member-a'
  const session = await SkillShareSession.capture({
    session: () => generation,
    owner: async () => account
  })
  generation++
  await expect(session.authorize()).rejects.toThrow('skill-share-account-changed')
  session.requireReconnect()
  account = 'site-b/member-a'
  await expect(session.authorize()).rejects.toThrow('skill-share-account-changed')
  account = 'site-a/member-a'
  await session.authorize()
  expect(session.current()).toBe(true)
  generation++
  await expect(session.authorize()).rejects.toThrow('skill-share-account-changed')
})
