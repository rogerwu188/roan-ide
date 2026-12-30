import type { RoanSubmitInput, RoanTaskDetail } from './types'

function isRoanRepoSlug(repo: string): boolean {
  return (
    /^[a-z\d][a-z\d._-]{0,99}\/[a-z\d._-]{1,100}$/i.test(repo) &&
    !repo.includes('..') &&
    !repo.endsWith('/.')
  )
}

// 调度中心会保存原始仓库地址，不能把带凭据的 URL 放入任务。
function parseCloneAddress(repo: string): URL | null {
  if (/[\s?#\\]/.test(repo)) {
    return null
  }
  const address = repo.replace(/^[\w.-]+@([a-z\d.-]+):/i, 'ssh://$1/')
  if (!/^(https|git|ssh):\/\//.test(address)) {
    return null
  }
  try {
    const url = new URL(address)
    if (!url.hostname || url.pathname.length < 2 || url.password) {
      return null
    }
    if (url.username && url.protocol !== 'ssh:') {
      return null
    }
    return url
  } catch {
    return null
  }
}

export function taskRepositoryFields(input: RoanSubmitInput): {
  repo?: string
  base_ref?: string
  push?: boolean
} | null {
  const repo = input.repo?.trim()
  if (!repo) {
    return {}
  }
  if (!isRoanRepoSlug(repo) && !parseCloneAddress(repo)) {
    return null
  }
  const base = input.baseRef?.trim()
  return { repo, push: input.push !== false, ...(base ? { base_ref: base } : {}) }
}

function branchUrl(repo: string | null | undefined, branch: string): string | null {
  if (!repo || !/^[a-z\d][a-z\d._/-]{0,199}$/i.test(branch)) {
    return null
  }
  if (branch.split('/').some((part) => !part || part === '.' || part === '..')) {
    return null
  }
  const remote = isRoanRepoSlug(repo)
    ? new URL(`https://github.com/${repo}`)
    : parseCloneAddress(repo)
  if (!remote) {
    return null
  }
  const path = remote.pathname.replace(/\/+$/, '').replace(/\.git$/i, '')
  if (!/^\/[\w.-]+(?:\/[\w.-]+)+$/.test(path)) {
    return null
  }
  const host = remote.hostname.toLowerCase()
  const authority = remote.protocol === 'https:' ? remote.host : host
  const base = `https://${authority}${path}`
  if (host === 'gitlab.com' || host.startsWith('gitlab.')) {
    return `${base}/-/tree/${branch}`
  }
  if (host === 'bitbucket.org') {
    return `${base}/src/${branch}`
  }
  if (host === 'github.com' || host.startsWith('github.')) {
    return `${base}/tree/${branch}`
  }
  return null
}

export function taskResultBranch(detail: RoanTaskDetail | null | undefined): {
  name: string
  url: string | null
  unpublished: boolean
} | null {
  if (!detail) {
    return null
  }
  const receipt = detail.receipts?.findLast(
    (item) => typeof item.branch === 'string' && item.branch
  )
  const result = detail.result as {
    branch?: string
    push?: { branch?: string; pushed?: boolean }
  } | null
  const name = receipt?.branch || result?.push?.branch || result?.branch || detail.branch
  if (typeof name !== 'string' || !name) {
    return null
  }
  // Worker 也会在取消推送、推送失败和无新提交时返回本地分支。
  const unpublished =
    !receipt && (result?.push?.pushed === false || (!result?.push && detail.push === null))
  return { name, url: unpublished ? null : branchUrl(detail.repo, name), unpublished }
}

// owner/name 仅代表 GitHub。其他服务的主机、子组和路径大小写均保留，避免合错项目。
export function repositoryId(value: string): string | null {
  const address = value.trim().replace(/^git@([a-z0-9.-]+):/i, 'ssh://$1/')
  const slug = /^[\w.-]+\/[\w.-]+$/.test(address)
  if (!slug && !/^(https?|git|ssh):\/\//i.test(address)) {
    return null
  }
  try {
    const url = new URL(slug ? `https://github.com/${address}` : address)
    const path = url.pathname.replace(/\/+$/, '').replace(/\.git$/i, '')
    const host = url.host.toLowerCase()
    if (!host || !path) {
      return null
    }
    return host + (host === 'github.com' ? path.toLowerCase() : path)
  } catch {
    return null
  }
}
