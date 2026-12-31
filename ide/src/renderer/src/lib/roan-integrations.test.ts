import { expect, it } from 'vitest'
import { BOT_TEMPLATES } from '../../../shared/bots/bot-templates'
import { curatedComposioApps, DIRECT_APPS } from '@/components/bots/apps/bot-app-catalog'
import { offersBotTemplate, offersIntegration } from './roan-integrations'

it('excludes the unavailable services and their aliases from direct and third-party catalogs', () => {
  const direct = DIRECT_APPS.flatMap((item) => (item.route === 'connector' ? [item.connector] : []))
  expect(direct).toEqual(expect.arrayContaining(['github', 'linear', 'telegram', 'lark']))
  const curated = curatedComposioApps(new Set()).map(({ slug }) => slug)
  for (const app of [
    'slack',
    'discord',
    'google',
    'slackbot',
    'discordbot',
    'gmail',
    'googledrive',
    'googlecalendar',
    'google_sheets',
    'google-docs'
  ]) {
    expect(direct).not.toContain(app)
    expect(curated).not.toContain(app)
    expect(offersIntegration(app)).toBe(false)
  }
  expect(
    ['Slack', 'Discord', 'Google', 'github', 'linear', 'webhooks'].filter(offersIntegration)
  ).toEqual(['github', 'linear', 'webhooks'])
})

it('only offers templates whose required services are available, including ones with no connector', () => {
  const offered = BOT_TEMPLATES.filter(offersBotTemplate).map(({ id }) => id)
  expect(offered).toEqual(expect.arrayContaining(['pr-review', 'briefing', 'unreviewed-work']))
  expect(offered).not.toContain('meeting-prep')
  expect(offered).not.toContain('bug-intake')
  expect(offered).not.toContain('spec-drafts')
})
