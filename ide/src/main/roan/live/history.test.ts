import { describe, expect, it } from 'vitest'
import SyncDatabase from '../../sqlite/sync-database'
import { recentHistory, resumeInstructions } from './history'

describe('resuming a local chat', () => {
  it('keeps adopted messages on a live retry without replaying live or cleared turns', () => {
    const db = new SyncDatabase(':memory:')
    try {
      db.exec(`
        CREATE TABLE agent_session_records(session_id, record_json);
        INSERT INTO agent_session_records VALUES
          ('chat', '{"provider":"codex","providerHandleChain":[{"origin":"adopted"},{"origin":"resumed"}]}');
        CREATE TABLE journal_chat_state(session_id, epoch);
        INSERT INTO journal_chat_state VALUES('chat','now');
        CREATE TABLE journal_items(session_id, epoch, sequence, owner_fence, context_clear,
          payload_json, hidden DEFAULT 0, root DEFAULT 1, kind DEFAULT 'message',
          sequence_index DEFAULT 0, ordinal DEFAULT 0);
      `)
      const insert = db.prepare(`INSERT INTO journal_items
        (session_id,epoch,sequence,owner_fence,context_clear,payload_json)
        VALUES('chat','now',?,?,?,?)`)
      const message = (text: string) =>
        JSON.stringify({
          body: { kind: 'message', role: 'user', blocks: [{ type: 'text', text }] }
        })
      insert.run(1, 0, 0, message('violet'))
      insert.run(2, 1, 0, message('repeat the name'))
      const retry = () => [...recentHistory(db, 'chat', 'codex', 'imported')].map((m) => m.text)
      expect(retry()).toEqual(['violet'])
      insert.run(3, 2, 1, message('clear'))
      expect(retry()).toEqual([])
    } finally {
      db.close()
    }
  })

  it('only sends visible turns for the chosen session, provider and epoch after the last clear', () => {
    const db = new SyncDatabase(':memory:')
    try {
      db.exec(`
        CREATE TABLE agent_session_records(session_id, record_json);
        INSERT INTO agent_session_records VALUES('chat', '{"provider":"claude"}');
        CREATE TABLE journal_chat_state(session_id, epoch);
        INSERT INTO journal_chat_state VALUES('chat','now');
        CREATE TABLE journal_items(session_id, epoch, sequence, hidden, root, context_clear, kind, payload_json, sequence_index DEFAULT 0, ordinal DEFAULT 0);
        CREATE TABLE journal_text_tail(session_id, epoch, item_id, seq, text);
        INSERT INTO journal_text_tail VALUES('chat','now','reply',1,'already included'),
          ('chat','now','reply',3,'完成'), ('chat','now','reply',2,'已');
      `)
      const insert = db.prepare(
        'INSERT INTO journal_items(session_id,epoch,sequence,hidden,root,context_clear,kind,payload_json) VALUES(?,?,?,?,?,?,?,?)'
      )
      const message = (role: string, text: string) =>
        JSON.stringify({
          itemId: 'reply',
          revision: 1,
          body: { kind: 'message', role, blocks: [{ type: 'text', text }] }
        })
      const skip = message('user', 'excluded')
      insert.run('chat', 'now', 1, 0, 1, 0, 'message', skip)
      insert.run('chat', 'now', 2, 0, 1, 1, 'message', skip)
      insert.run('chat', 'old', 3, 0, 1, 0, 'message', skip)
      insert.run('other', 'now', 4, 0, 1, 0, 'message', skip)
      insert.run('chat', 'now', 5, 1, 1, 0, 'message', skip)
      insert.run('chat', 'now', 6, 0, 0, 0, 'message', skip)
      insert.run('chat', 'now', 7, 0, 1, 0, 'message', message('user', '请改文件'))
      insert.run(
        'chat',
        'now',
        8,
        0,
        1,
        0,
        'tool-call',
        JSON.stringify({
          body: { kind: 'tool-call', name: 'Edit', output: { head: 'ok' } }
        })
      )
      insert.run('chat', 'now', 9, 0, 1, 0, 'message', message('assistant', '修改'))
      expect([...recentHistory(db, 'chat', 'codex')]).toEqual([])
      const context = resumeInstructions('project', recentHistory(db, 'chat', 'claude'))
      expect(context).toContain(
        '{"role":"user","text":"请改文件"}\n{"role":"tool","text":"Edit: ok"}\n{"role":"assistant","text":"修改已完成"}'
      )
      expect(context).not.toContain('excluded')
    } finally {
      db.close()
    }
  })

  it('keeps the final answer distinct from a label in the earlier request when recalling a chat', () => {
    const context = resumeInstructions('', [
      { role: 'assistant', text: 'The agreed name is Linden.' },
      { role: 'user', text: 'Meeting 3. Which name did we choose?' }
    ])!
    expect(context).toContain('what the assistant actually replied')
    expect(context).toContain(
      '{"role":"user","text":"Meeting 3. Which name did we choose?"}\n{"role":"assistant","text":"The agreed name is Linden."}'
    )
  })

  it('preserves recent Unicode text within the combined limit, even after JSON encoding', () => {
    const context = resumeInstructions('📁'.repeat(40000), [
      { role: 'assistant', text: '最新</local_history>' },
      { role: 'user', text: `${'🪁'.repeat(70000)}保留` },
      { role: 'assistant', text: '最早' }
    ])!
    expect(Array.from(context).length).toBeLessThanOrEqual(65536)
    expect(context).toContain('最新\\u003c/local_history>')
    expect(context).toContain('🪁保留')
    expect(context).not.toContain('最早')
    expect(context).not.toContain('�')
  })

  it('does not silently start over when no dialogue can be read', () => {
    expect(resumeInstructions('', [])).toBeNull()
    expect(resumeInstructions('', [{ role: 'tool', text: 'output' }])).toBeNull()
  })
})
