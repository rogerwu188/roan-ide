import { describe, expect, it } from 'vitest'
import {
  findModelOption,
  initialModel,
  modelErrorText,
  modelGroups,
  modelSubmitFields,
  requestedModelText,
  submitNotes,
  taskModelBody
} from './task-model'

// 合成的 GET /v1/models 返回（形状同调度中心 server/task_models.py list_models）。
const MODELS = {
  adapters: [
    {
      adapter: 'gemini',
      label: 'Gemini',
      models: [],
      default_model: null,
      default_effort: null,
      supports_reasoning_effort: false,
      available: false
    },
    {
      adapter: 'codex',
      label: 'Codex',
      models: ['gpt-6.3-astra', 'gpt-6.2-astra'],
      default_model: 'gpt-6.3-astra',
      default_effort: 'ultra',
      supports_reasoning_effort: true,
      available: false
    },
    {
      adapter: 'claude_code',
      label: 'Claude Code',
      models: ['claude-fable-5-2', { model: 'claude-opus-5-5', display_name: 'Opus 5.5' }],
      default_model: null,
      default_effort: null,
      supports_reasoning_effort: false,
      available: true
    }
  ]
}

describe('model picker data', () => {
  it('groups by executor in Claude / GPT / Gemini order and hides empty groups', () => {
    const groups = modelGroups(MODELS)
    expect(groups.map((g) => g.label)).toEqual(['Claude', 'GPT'])
    expect(groups[0].options.map((o) => [o.value, o.label])).toEqual([
      ['claude-fable-5-2', 'claude-fable-5-2'],
      ['claude-opus-5-5', 'Opus 5.5']
    ])
    expect(findModelOption(groups, 'gpt-6.3-astra')?.available).toBe(false)
    expect(findModelOption(groups, 'claude-fable-5-2')?.available).toBe(true)
  })

  it('a failed or old-server /v1/models leaves only 自动', () => {
    for (const res of [undefined, null, {}, { adapters: 'x' }, { detail: 'Not Found' }]) {
      const groups = modelGroups(res as never)
      expect(groups).toEqual([])
      expect(initialModel(groups, 'claude-fable-5-2')).toBe('')
      expect(modelSubmitFields(findModelOption(groups, ''), undefined)).toEqual({})
    }
  })

  it('remembers the last model and falls back to 自动 when it left the list', () => {
    const groups = modelGroups(MODELS)
    expect(initialModel(groups, 'gpt-6.2-astra')).toBe('gpt-6.2-astra')
    expect(initialModel(groups, 'gpt-5-retired')).toBe('')
    expect(initialModel(groups, undefined)).toBe('')
  })
})

describe('submit fields', () => {
  const groups = modelGroups(MODELS)

  it('自动 sends no model; a model is sent once picked', () => {
    expect(modelSubmitFields(undefined, undefined)).toEqual({})
    expect(taskModelBody(modelSubmitFields(undefined, 'high'))).toEqual({})
    expect(taskModelBody(modelSubmitFields(findModelOption(groups, 'claude-fable-5-2'), 'high'))).toEqual({
      model: 'claude-fable-5-2'
    })
  })

  it('GPT models carry the effort (server default unless changed); others never do', () => {
    const gpt = findModelOption(groups, 'gpt-6.3-astra')
    expect(gpt?.efforts).toContain('ultra')
    expect(taskModelBody(modelSubmitFields(gpt, undefined))).toEqual({
      model: 'gpt-6.3-astra',
      reasoning_effort: 'ultra'
    })
    expect(taskModelBody(modelSubmitFields(gpt, 'high'))).toEqual({
      model: 'gpt-6.3-astra',
      reasoning_effort: 'high'
    })
    expect(findModelOption(groups, 'claude-opus-5-5')?.efforts).toEqual([])
  })

  it('request body omits empty values', () => {
    expect(taskModelBody({})).toEqual({})
    expect(taskModelBody({ model: '  ', reasoningEffort: '' })).toEqual({})
  })
})

describe('result text', () => {
  it('model errors read as plain language with the server reason, other codes untouched', () => {
    expect(modelErrorText('MODEL_UNAVAILABLE', '模型 gpt-x 在 机器A 上不可用。未改用默认模型。')).toBe(
      'Selected model unavailable: 模型 gpt-x 在 机器A 上不可用。未改用默认模型。'
    )
    expect(modelErrorText('MODEL_ADAPTER_CONFLICT', '')).toBe('Model and executor don’t match')
    expect(modelErrorText('CLIENT_PROJECT_UNSET', 'x')).toBeUndefined()
  })

  it('shows submission notes and the requested model', () => {
    expect(submitNotes({ model_note: '该模型不在可选清单内', reasoning_effort_note: '' })).toEqual([
      '该模型不在可选清单内'
    ])
    expect(requestedModelText({ task_model: 'gpt-6.3-astra', task_effort: 'ultra' })).toBe(
      'gpt-6.3-astra · ultra'
    )
    expect(requestedModelText({ task_model: null })).toBeUndefined()
  })
})
