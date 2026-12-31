import { expect, it } from 'vitest'
import { roanConnectorVisible } from './roan-connector-visibility'
import { botConnectorEntries } from './bot-connector-entries'

it('keeps local and project integrations visible without offering excluded services', () => {
  expect(
    [
      'slack',
      'discord',
      'google',
      'gmail',
      'googlecalendar',
      'googledrive',
      'Google Sheets',
      'SLACK_BOT',
      'discord-bot',
      'Discord Bot',
      'g-mail',
      'gdocs',
      'youtube',
      'gdrive',
      'gsheets',
      'gcal',
      'slack_workspace',
      'github',
      'webhooks',
      'telegram',
      'lark'
    ].filter(roanConnectorVisible)
  ).toEqual(['github', 'webhooks', 'telegram', 'lark'])
})

it('filters saved connections and tools before rendering rows without changing the saved data', () => {
  const connections = ['Slack Bot', 'Discord', 'google_docs', 'gmail', 'notion'].map((app) => ({
    app,
    label: null,
    status: 'active'
  }))
  const entries = botConnectorEntries(
    {
      slack: null,
      linear: null,
      github: null,
      google: true,
      members: [{ id: 'one', name: 'Sample', source: 'slack' }]
    },
    {
      slack: () => ({ workspace: null, needsOwner: false, updateNeeded: false }),
      linearNeedsOwner: () => false,
      github: { installations: [], needsOwner: false },
      google: { emails: ['example@example.test'] },
      composio: { key: 'ok', added: true, unread: false, connections },
      tools: {
        own: ['google-drive', 'discordbot', 'linear'].map((name) => ({
          name,
          detail: 'https://app.example.test/mcp',
          remote: false
        })),
        problems: {}
      },
      words: {
        webhooks: 'Webhooks',
        viaComposio: 'via Composio',
        composioApps: 'Apps',
        titleSeparator: ' · '
      }
    }
  )
  expect(entries.map(({ key }) => key)).toEqual(['webhooks', 'composio:notion:', 'app:linear'])
  expect(connections).toHaveLength(5)
})
