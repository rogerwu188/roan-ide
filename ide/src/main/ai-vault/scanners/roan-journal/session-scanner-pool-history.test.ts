import { discoverAiVaultSessionSources } from '../../discovery/session-scanner-source-discovery'
import { isolatedScanRoots } from '../../scanner-fixtures/session-scanner-test-fixtures'
import { importOrcaJournal } from '../../../roan/live/orca-history'
import SyncDatabase from '../../../sqlite/sync-database'
import { mkdtemp, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { afterAll, expect, it, vi } from 'vitest'
import { buildRoanJournalSessionPath } from '../../../../shared/ai-vault/session-display/roan-journal-session-path'
import { disposeRealRoanJournalWorker } from './session-scanner-roan-journal-worker.test-fixture'
import { makeRecord, seedJournalDb } from './session-scanner-roan-journal-seed.test-fixture'
import { roanJournalDiscoveries } from './session-scanner-roan-journal-sources'

vi.mock('./session-scanner-roan-journal-worker', async (importOriginal) =>
  (await import('./session-scanner-roan-journal-worker.test-fixture')).realRoanJournalWorker(
    await importOriginal()
  )
)
afterAll(disposeRealRoanJournalWorker)

it.each(['claude', 'codex'] as const)(
  'keeps %s pool replies searchable when the earlier CLI file also exists',
  async (agent) => {
    const root = await mkdtemp(join(tmpdir(), 'pool-history-'))
    try {
      const dbPath = join(root, 'agent-session-domain.db')
      const sessionId = '832199e5-dead-4eef-b001-000000000004'
      const nativeId = '832199e5-dead-4eef-b001-000000000003'
      const record = makeRecord({
        provider: agent,
        sessionId,
        workspaceId: 'folder:opened',
        workspaceKind: 'folder',
        launchDirectory: root,
        handle: {
          agent,
          transport: agent === 'claude' ? 'claude-sdk' : 'codex-app-server',
          nativeId
        }
      })
      seedJournalDb(dbPath, [
        {
          record,
          lastActivityAt: 1000,
          lastSequence: 1,
          messages: [{ itemId: 'answer', ordinal: 1, role: 'assistant', text: 'new pool answer' }]
        }
      ])
      const matches = async (includePoolHistory: boolean) => {
        const rows = await roanJournalDiscoveries(
          { roanJournalDbPath: dbPath, includePoolHistory },
          1,
          [],
          [
            {
              agent,
              rootDir: root,
              files: [
                {
                  path: join(root, `${nativeId}.jsonl`),
                  mtimeMs: 500,
                  modifiedAt: new Date(500).toISOString()
                }
              ]
            }
          ]
        )
        return rows.flatMap((row) => row.files.map((file) => file.path))
      }
      expect(await matches(false)).toEqual([])
      expect(await matches(true)).toEqual([buildRoanJournalSessionPath(dbPath, sessionId)])
    } finally {
      await rm(root, { recursive: true, force: true })
    }
  }
)

it('discovers an embedded Orca conversation and imports only the selected visible dialogue for a site chat', async () => {
  const root = await mkdtemp(join(tmpdir(), 'orca-history-'))
  try {
    const dbPath = join(root, 'orca.db')
    const sessionId = '832199e5-dead-4eef-b001-000000000003'
    const record = makeRecord({
      provider: 'devin',
      sessionId,
      workspaceId: 'garden',
      launchDirectory: root
    })
    seedJournalDb(dbPath, [
      {
        record,
        lastActivityAt: 1000,
        lastSequence: 2,
        messages: [
          { itemId: 'user', ordinal: 1, role: 'user', text: '花圃代号' },
          { itemId: 'answer', ordinal: 2, role: 'assistant', text: '紫藤381' }
        ]
      }
    ])
    const sources = await discoverAiVaultSessionSources({
      options: {
        ...isolatedScanRoots(root),
        orcaJournalDbPaths: [dbPath],
        includePoolHistory: true
      },
      limitPerAgent: 10,
      issues: []
    })
    expect(sources.flatMap((row) => row.files.map((file) => file.path))).toContain(
      buildRoanJournalSessionPath(dbPath, sessionId)
    )
    const db = new SyncDatabase(dbPath, { readonly: true })
    try {
      expect(() => importOrcaJournal(db, 'claude', 'native-' + sessionId, sessionId)).toThrow()
      for (const agent of ['claude', 'codex'] as const) {
        const items = importOrcaJournal(db, agent, 'orca-devin-native-' + sessionId, sessionId)
        expect(items.map((item) => item.body)).toMatchObject([
          { role: 'user', blocks: [{ text: '花圃代号' }] },
          { role: 'assistant', blocks: [{ text: '紫藤381' }] }
        ])
      }
    } finally {
      db.close()
    }
  } finally {
    await rm(root, { recursive: true, force: true })
  }
})
