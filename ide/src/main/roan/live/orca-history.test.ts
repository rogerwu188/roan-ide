import { expect, it } from 'vitest'
import SyncDatabase from '../../sqlite/sync-database'
import { importOrcaJournal } from './orca-history'

it('imports only the selected local Orca conversation and keeps messages from one commit in order', () => {
  const db = new SyncDatabase(':memory:')
  try {
    db.exec(`
      CREATE TABLE agent_session_records(session_id, adopted_native_id, record_json);
      INSERT INTO agent_session_records VALUES('local-id','old-id',
        '{"provider":"codex","location":{"executionHostId":"local"},"launchDirectory":"/项目 A"}');
      CREATE TABLE agent_session_store_meta(key);
      CREATE TABLE journal_chat_state(session_id, epoch, last_sequence, last_activity_at);
      INSERT INTO journal_chat_state VALUES('local-id','epoch',7,1000);
      CREATE TABLE journal_items(session_id, epoch, sequence, sequence_index, ordinal, hidden,
        root, context_clear, kind, message_role, payload_json);
    `)
    const add = db.prepare(`INSERT INTO journal_items VALUES(
      'local-id','epoch',7,?,?,0,1,0,'message',?,?)`)
    for (const [i, role, text] of [
      [3, 'assistant', '蓝色'],
      [1, 'user', '是什么颜色'],
      [2, 'tool', 'blue']
    ] as const) {
      add.run(
        i,
        i,
        role,
        JSON.stringify({ body: { kind: 'message', role, blocks: [{ type: 'text', text }] } })
      )
    }
    const read = () => importOrcaJournal(db, 'codex', 'old-id', 'local-id')
    const items = read()
    expect(items.map((item) => item.body)).toMatchObject([
      { role: 'user', blocks: [{ text: '是什么颜色' }] },
      { role: 'tool', blocks: [{ type: 'tool-result', output: 'blue' }] },
      { role: 'assistant', blocks: [{ text: '蓝色' }] }
    ])
    expect(new Set(items.map((item) => JSON.stringify(item.identity))).size).toBe(3)
    expect(() => importOrcaJournal(db, 'claude', 'old-id', 'local-id')).toThrow()
    expect(() => importOrcaJournal(db, 'codex', 'old-id', 'different')).toThrow()
    db.exec("INSERT INTO agent_session_store_meta VALUES('journal.forgotten-chat:local-id')")
    expect(read).toThrow()
    db.exec(`DELETE FROM agent_session_store_meta;
      UPDATE agent_session_records SET record_json = '{"provider":"codex","location":{"executionHostId":"remote"}}'`)
    expect(read).toThrow()
  } finally {
    db.close()
  }
})
