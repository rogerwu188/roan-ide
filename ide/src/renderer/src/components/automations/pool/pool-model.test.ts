import { expect, it } from 'vitest'
import { getAutomationTemplates } from '../authoring/automation-templates'
import { definitionChanges, newDefinition } from './pool-model'

it('converts template presets to UTC rules without copying native execution settings', () => {
  const templates = getAutomationTemplates()
  const defs = templates.map((template) => newDefinition('studio', template))
  expect(defs.map((d) => d.schedule)).toEqual([
    { type: 'weekdays', time: '09:00' },
    { type: 'weekly', time: '14:00', weekday: 4 },
    { type: 'daily', time: '16:30' },
    { type: 'hourly', minute: 15 }
  ])
  expect(defs[0]).toEqual({
    project: 'studio',
    name: templates[0].name,
    prompt: templates[0].prompt,
    task_type: 'coding',
    repo: null,
    base_ref: null,
    schedule: { type: 'weekdays', time: '09:00' }
  })
})

it('editing an expired one-off keeps its original instant and pause state out of the patch', () => {
  const plan = {
    ...newDefinition('studio'),
    id: 'a_1',
    name: 'Review',
    prompt: 'Check build',
    repo: 'studio/app',
    base_ref: 'next',
    enabled: false,
    can_edit: true,
    schedule: { type: 'once', at: '2020-12-02T08:00:00.123456Z' } as const,
    owner_id: 'm_1',
    owner_name: 'Tester',
    pause_reason: null,
    pause_reason_text: null,
    next_run_at: null,
    created_at: '',
    updated_at: ''
  }
  expect(
    definitionChanges(plan, {
      ...plan,
      schedule: { ...plan.schedule },
      name: 'Build',
      repo: null,
      base_ref: null
    })
  ).toEqual({
    name: 'Build',
    repo: null,
    base_ref: null
  })
})
