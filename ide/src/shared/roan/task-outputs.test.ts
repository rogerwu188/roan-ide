import { expect, it } from 'vitest'
import { outputGroups, outputRecords } from './task-outputs'
import type { RoanRecoveredResult, RoanTaskDetail } from './types'

const file = { id: 'old', name: 'report.pdf', status: 'ready', task_id: 'task', role: 'output' }
const run: RoanRecoveredResult = {
  worker_id: 'w2',
  attempt: 1,
  leased_at: '2026-12-24T01:00:00Z',
  recovered_at: '2026-12-24T01:20:00Z',
  adopted: false,
  result: { final_text: 'Report ready', branch: 'reports', commit_sha: '123abcd' },
  outputs: [file]
}
const task: RoanTaskDetail = {
  id: 'task',
  status: 'running',
  attachments: [{ ...file, download_url: 'https://example.test/signed' }],
  outputs: [{ ...file, previous_attempt: 1 }],
  recovery_message: '上一轮已做完，结果已找回',
  recovered_results: [run],
  outputs_note: null
}

it('deduplicates an adopted result while keeping the fresh download signature', () => {
  const adopted = {
    ...task,
    status: 'succeeded',
    result: run.result,
    recovered_results: [{ ...run, adopted: true }]
  }
  const { files, previous } = outputGroups(adopted)
  expect(files).toEqual([
    { ...file, previous_attempt: 1, download_url: 'https://example.test/signed' }
  ])
  expect(previous).toEqual([])
  expect(outputRecords(adopted)).toEqual(files)
})

it('separates previous files by attempt or ID, preserving newest-first order and current files with the same name', () => {
  const current = { ...file, id: 'new' }
  const second = { ...file, id: 'second' }
  const { files, previous } = outputGroups({
    ...task,
    outputs: [current, { ...file, previous_attempt: 1 }, second],
    result: { outputs: [file.name] },
    recovered_results: [
      { ...run, attempt: 2, result: { final_text: 'Revised report' }, outputs: [second] },
      { ...run, outputs: [] }
    ]
  })
  expect(files).toEqual([current])
  expect(previous).toEqual([
    { attempt: 2, reply: 'Revised report', files: [second] },
    { attempt: 1, reply: 'Report ready', files: [expect.objectContaining({ id: 'old' })] }
  ])
})

it('keeps an in-progress file separate from previous downloads until its own record arrives', () => {
  const finishing = { stage: 'upload', file: file.name, size: 1024, pct: 0 } as const
  const uploading = { ...task, finishing }
  const { files, previous } = outputGroups(uploading)
  expect(files).toEqual([{ name: 'report.pdf', size: 1024, status: 'uploading' }])
  expect(previous[0].files[0].id).toBe('old')
  expect(outputRecords(uploading).map((record) => record.id)).toEqual(['old'])
  const current = { ...file, id: 'new', status: 'uploading' }
  expect(outputGroups({ ...uploading, outputs: [current] }).files).toEqual([current])
})

it('allows recovered attachment records alone but excludes input, foreign and worker-supplied download links', () => {
  const records = outputRecords({
    id: 'task',
    status: 'running',
    recovered_results: [
      {
        ...run,
        outputs: [
          file,
          { ...file, id: 'input', role: 'input' },
          { ...file, id: 'foreign', task_id: 'other' }
        ],
        result: { outputs: [{ ...file, id: 'untrusted' }] }
      }
    ],
    result: { outputs: [{ ...file, id: 'untrusted' }] }
  })
  expect(records).toEqual([file])
})
