import type { AutomationApi } from '../../shared/roan/automations'
import { taskRepositoryFields } from '../../shared/roan/task-repository'
import { currentReviewOwner, roanBaseUrl, roanRequest } from './roan-http'
import { loadRoanKey } from './roan-keychain'

const root = '/v1/automations'

export const requestAutomation: AutomationApi = async (request) => {
  const baseUrl = roanBaseUrl()
  const credentials = await loadRoanKey(baseUrl)
  if (!credentials.key) {
    return { ok: false, status: 401, errorCode: 'ROAN_NOT_LOGGED_IN' }
  }
  const options = { baseUrl, key: credentials.key }
  if (
    'expectedOwner' in request &&
    request.expectedOwner &&
    request.expectedOwner !== (await currentReviewOwner(baseUrl, credentials))
  ) {
    return { ok: false, status: 401, errorCode: 'ROAN_ACCOUNT_CHANGED' }
  }
  if (
    'body' in request &&
    request.body.repo &&
    !taskRepositoryFields({ prompt: '', repo: request.body.repo })
  ) {
    return { ok: false, status: 422, errorCode: 'BAD_REPO' }
  }
  if (request.action === 'list') {
    return roanRequest('GET', root, { ...options, query: { project: request.project } })
  }
  if (request.action === 'create') {
    return roanRequest('POST', root, { ...options, body: request.body })
  }
  if (typeof request.id !== 'string' || !/^[\w-]+$/.test(request.id)) {
    return { ok: false, status: 400, errorCode: 'BAD_REQUEST' }
  }
  const path = `${root}/${request.id}`
  switch (request.action) {
    case 'get':
      return roanRequest('GET', path, options)
    case 'update':
      return roanRequest('PATCH', path, { ...options, body: request.body })
    case 'delete':
      return roanRequest('DELETE', path, options)
    case 'pause':
    case 'resume':
    case 'run':
      return roanRequest('POST', `${path}/${request.action}`, options)
    case 'runs':
      return roanRequest('GET', `${path}/runs`, {
        ...options,
        query: { limit: request.limit, offset: request.offset }
      })
    default:
      return { ok: false, status: 400, errorCode: 'BAD_REQUEST' }
  }
}
