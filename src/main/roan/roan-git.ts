import { execFile } from 'node:child_process'
import { promisify } from 'node:util'
import type {
  RoanDiffFile,
  RoanDiffHunk,
  RoanDiffResponse,
  RoanFetchResult,
  RoanMergeResult,
  RoanRepoInfo
} from '../../shared/roan/types'

const execFileAsync = promisify(execFile)
const GIT_TIMEOUT_MS = 60_000

export interface GitRunResult {
  ok: boolean
  code: number
  stdout: string
  stderr: string
}

/** 在指定仓库目录运行 git；不经过 shell，参数数组传入，避免注入。 */
export async function runGit(cwd: string, args: string[], timeoutMs = GIT_TIMEOUT_MS): Promise<GitRunResult> {
  try {
    const { stdout, stderr } = await execFileAsync('git', ['-C', cwd, ...args], {
      timeout: timeoutMs,
      maxBuffer: 32 * 1024 * 1024,
      env: { ...process.env, GIT_TERMINAL_PROMPT: '0', LC_ALL: 'C' }
    })
    return { ok: true, code: 0, stdout, stderr }
  } catch (error) {
    const e = error as { code?: number | string; stdout?: string; stderr?: string; message?: string }
    return {
      ok: false,
      code: typeof e.code === 'number' ? e.code : 1,
      stdout: e.stdout ?? '',
      stderr: e.stderr ?? e.message ?? 'git failed'
    }
  }
}

/** 从 remote URL 解析 owner/name；非标准地址时原样返回（STD-76 也接受 clone URL）。 */
export function parseRepoFromRemote(remoteUrl: string | undefined | null): string | undefined {
  const raw = (remoteUrl ?? '').trim()
  if (!raw) return undefined
  // git@host:owner/name.git  |  ssh://git@host/owner/name.git  |  https://host/owner/name.git
  const cleaned = raw.replace(/\.git$/i, '').replace(/\/+$/, '')
  const patterns = [
    /^[a-zA-Z0-9._-]+@[^:]+:(.+)$/,
    /^[a-z][a-z0-9+.-]*:\/\/[^/]+\/(.+)$/
  ]
  for (const re of patterns) {
    const m = cleaned.match(re)
    if (m?.[1]) {
      const parts = m[1].split('/').filter(Boolean)
      if (parts.length >= 2) {
        return parts.slice(-2).join('/')
      }
      return m[1]
    }
  }
  // 本地路径 / 未知格式：作为 clone URL 传给服务端匹配
  return raw
}

export async function readRepoInfo(cwd: string): Promise<RoanRepoInfo> {
  if (!cwd) {
    return { ok: false, error: '未找到当前工作区目录' }
  }
  const inside = await runGit(cwd, ['rev-parse', '--is-inside-work-tree'])
  if (!inside.ok || inside.stdout.trim() !== 'true') {
    return { ok: false, cwd, error: '当前工作区不是 Git 仓库' }
  }
  const branchRes = await runGit(cwd, ['rev-parse', '--abbrev-ref', 'HEAD'])
  let branch = branchRes.ok ? branchRes.stdout.trim() : ''
  if (!branch || branch === 'HEAD') {
    const sha = await runGit(cwd, ['rev-parse', '--short', 'HEAD'])
    branch = sha.ok ? sha.stdout.trim() : ''
  }
  let remoteUrl = ''
  // Read the configured URL so url.*.insteadOf rewrites do not leak local mirror paths into owner/name.
  const origin = await runGit(cwd, ['config', '--get', 'remote.origin.url'])
  if (origin.ok && origin.stdout.trim()) {
    remoteUrl = origin.stdout.trim()
  } else {
    const remotes = await runGit(cwd, ['remote'])
    const first = remotes.ok ? remotes.stdout.split(/\r?\n/).find((r) => r.trim()) : undefined
    if (first) {
      const url = await runGit(cwd, ['config', '--get', `remote.${first.trim()}.url`])
      if (url.ok) remoteUrl = url.stdout.trim()
    }
  }
  const repo = parseRepoFromRemote(remoteUrl)
  return { ok: true, cwd, repo, branch: branch || undefined, remoteUrl: remoteUrl || undefined }
}

async function refExists(cwd: string, ref: string): Promise<boolean> {
  const res = await runGit(cwd, ['rev-parse', '--verify', '--quiet', `${ref}^{commit}`])
  return res.ok && res.stdout.trim().length > 0
}

async function resolveRef(cwd: string, ref: string, remote: string): Promise<string | null> {
  const trimmed = ref.trim()
  const candidates = [
    trimmed,
    `refs/remotes/${remote}/${trimmed}`,
    `${remote}/${trimmed}`,
    `refs/heads/${trimmed}`,
    'FETCH_HEAD'
  ]
  for (const c of candidates) {
    if (await refExists(cwd, c)) {
      const sha = await runGit(cwd, ['rev-parse', `${c}^{commit}`])
      if (sha.ok) return sha.stdout.trim()
    }
  }
  return null
}

/**
 * 按回执分支/提交在本地 fetch。先尝试 `<remote> <ref>`，失败再尝试显式 refspec。
 * 不修改工作区、不自动 merge/push。
 */
export async function fetchRef(input: { cwd: string; ref: string; remote?: string }): Promise<RoanFetchResult> {
  const remote = input.remote?.trim() || 'origin'
  const ref = input.ref.trim()
  if (!input.cwd || !ref) {
    return { ok: false, error: '缺少仓库目录或回执分支' }
  }
  const attempts: string[][] = [
    ['fetch', '--no-tags', remote, ref],
    ['fetch', '--no-tags', remote, `refs/heads/${ref}:refs/remotes/${remote}/${ref}`],
    ['fetch', '--no-tags', remote, ref.replace(/^refs\/heads\//, '')]
  ]
  let lastError = ''
  for (const args of attempts) {
    const res = await runGit(input.cwd, args)
    if (res.ok) {
      const resolved = await resolveRef(input.cwd, ref, remote)
      return { ok: true, ref: resolved ?? ref, remote, output: (res.stderr || res.stdout).trim() }
    }
    lastError = (res.stderr || res.stdout || '').trim()
  }
  return { ok: false, ref, remote, error: lastError || 'git fetch 失败' }
}

interface NameStatusEntry {
  status: string
  oldPath?: string
  path: string
}

async function readNameStatus(cwd: string, base: string, target: string): Promise<Map<string, NameStatusEntry>> {
  const res = await runGit(cwd, ['diff', '--name-status', '-z', base, target])
  const map = new Map<string, NameStatusEntry>()
  if (!res.ok) return map
  const tokens = res.stdout.split('\0').filter((t) => t.length > 0)
  let i = 0
  while (i < tokens.length) {
    const status = tokens[i++] ?? ''
    if (status.startsWith('R') || status.startsWith('C')) {
      const oldPath = tokens[i++] ?? ''
      const path = tokens[i++] ?? ''
      if (path) map.set(path, { status, oldPath, path })
    } else {
      const path = tokens[i++] ?? ''
      if (path) map.set(path, { status, path })
    }
  }
  return map
}

function normalizeStatus(letter: string): 'modified' | 'added' | 'deleted' | 'renamed' {
  const c = letter.charAt(0).toUpperCase()
  if (c === 'A') return 'added'
  if (c === 'D') return 'deleted'
  if (c === 'R' || c === 'C') return 'renamed'
  return 'modified'
}

/** 解析 git unified diff 为文件/块/行结构，供逐行评论。 */
export function parseUnifiedDiff(text: string): RoanDiffFile[] {
  const files: RoanDiffFile[] = []
  const lines = text.split(/\r?\n/)
  let file: RoanDiffFile | null = null
  let hunk: RoanDiffHunk | null = null
  let oldLine = 0
  let newLine = 0

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i] ?? ''
    if (line.startsWith('diff --git ')) {
      const m = line.match(/^diff --git a\/(.+) b\/(.+)$/)
      const path = m?.[2] ?? m?.[1] ?? 'unknown'
      const oldPath = m?.[1]
      file = {
        path,
        oldPath: oldPath && oldPath !== path ? oldPath : undefined,
        status: 'modified',
        additions: 0,
        deletions: 0,
        hunks: []
      }
      files.push(file)
      hunk = null
      continue
    }
    if (!file) continue
    if (line.startsWith('new file mode')) {
      file.status = 'added'
      continue
    }
    if (line.startsWith('deleted file mode')) {
      file.status = 'deleted'
      continue
    }
    if (line.startsWith('rename from ')) {
      file.oldPath = line.slice('rename from '.length)
      file.status = 'renamed'
      continue
    }
    if (line.startsWith('rename to ')) {
      file.path = line.slice('rename to '.length)
      continue
    }
    if (line.startsWith('Binary files ') || line.startsWith('GIT binary patch')) {
      file.binary = true
      continue
    }
    if (line.startsWith('--- ') || line.startsWith('+++ ')) continue
    if (line.startsWith('@@ ')) {
      const m = line.match(/^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$/)
      if (m) {
        const oldStart = Number(m[1])
        const oldLines = m[2] === undefined ? 1 : Number(m[2])
        const newStart = Number(m[3])
        const newLines = m[4] === undefined ? 1 : Number(m[4])
        hunk = { header: line, oldStart, oldLines, newStart, newLines, lines: [] }
        file.hunks.push(hunk)
        oldLine = oldStart
        newLine = newStart
      }
      continue
    }
    if (!hunk) continue
    const tag = line.charAt(0)
    if (tag === '+') {
      hunk.lines.push({ type: 'add', oldLine: null, newLine, text: line.slice(1) })
      newLine++
      file.additions++
    } else if (tag === '-') {
      hunk.lines.push({ type: 'del', oldLine, newLine: null, text: line.slice(1) })
      oldLine++
      file.deletions++
    } else if (tag === ' ') {
      hunk.lines.push({ type: 'context', oldLine, newLine, text: line.slice(1) })
      oldLine++
      newLine++
    } else if (tag === '\\') {
      // "\ No newline at end of file" — 忽略
    } else if (line === '') {
      // 忽略空行
    }
  }
  return files
}

/**
 * 计算回执分支/提交相对当前分支的改动。先按回执在本地 fetch（可选），再取 merge-base 做 diff。
 */
export async function getDiff(input: {
  cwd: string
  ref: string
  baseRef?: string
  fetch?: boolean
  remote?: string
}): Promise<RoanDiffResponse> {
  const remote = input.remote?.trim() || 'origin'
  if (!input.cwd || !input.ref) {
    return { ok: false, errorCode: 'BAD_INPUT', error: '缺少仓库目录或回执分支' }
  }
  let fetched = false
  let fetchError: string | undefined
  if (input.fetch !== false) {
    const fetchRes = await fetchRef({ cwd: input.cwd, ref: input.ref, remote })
    fetched = fetchRes.ok
    if (!fetchRes.ok) fetchError = fetchRes.error
  }
  const target = await resolveRef(input.cwd, input.ref, remote)
  if (!target) {
    return {
      ok: false,
      errorCode: 'REF_NOT_FOUND',
      error: `本地找不到回执引用 ${input.ref}${fetchError ? `（fetch 失败：${fetchError}）` : ''}`,
      fetched,
      fetchError
    }
  }
  const branchRes = await runGit(input.cwd, ['rev-parse', '--abbrev-ref', 'HEAD'])
  const currentBranch = branchRes.ok ? branchRes.stdout.trim() : ''
  let baseSha: string | null = null
  if (input.baseRef) {
    const baseRes = await resolveRef(input.cwd, input.baseRef, remote)
    if (baseRes) baseSha = baseRes
  }
  if (!baseSha) {
    const mb = await runGit(input.cwd, ['merge-base', 'HEAD', target])
    if (mb.ok && mb.stdout.trim()) {
      baseSha = mb.stdout.trim()
    } else {
      // 无共同祖先时退回到当前 HEAD
      const head = await runGit(input.cwd, ['rev-parse', 'HEAD'])
      baseSha = head.ok ? head.stdout.trim() : target
    }
  }
  const diffRes = await runGit(input.cwd, [
    'diff',
    '--no-color',
    '--no-ext-diff',
    '--unified=3',
    baseSha,
    target
  ])
  if (!diffRes.ok) {
    return { ok: false, errorCode: 'GIT_DIFF_FAILED', error: diffRes.stderr.trim() || 'git diff 失败', fetched, fetchError }
  }
  const files = parseUnifiedDiff(diffRes.stdout)
  const statusMap = await readNameStatus(input.cwd, baseSha, target)
  for (const f of files) {
    const entry = statusMap.get(f.path) ?? statusMap.get(f.oldPath ?? '')
    if (entry) {
      f.status = normalizeStatus(entry.status)
      if (entry.oldPath) f.oldPath = entry.oldPath
    }
  }
  return {
    ok: true,
    ref: input.ref,
    baseRef: input.baseRef,
    currentBranch,
    mergeBase: baseSha,
    files,
    fetched,
    fetchError
  }
}

/** 「合并到当前分支」：只做本地 git merge，不 push；冲突时 abort 并报告冲突文件。 */
export async function mergeRef(input: { cwd: string; ref: string }): Promise<RoanMergeResult> {
  if (!input.cwd || !input.ref) {
    return { ok: false, error: '缺少仓库目录或回执分支' }
  }
  const branchRes = await runGit(input.cwd, ['rev-parse', '--abbrev-ref', 'HEAD'])
  const branch = branchRes.ok ? branchRes.stdout.trim() : undefined
  const target = (await resolveRef(input.cwd, input.ref, 'origin')) ?? input.ref
  const result = await runGit(input.cwd, ['merge', '--no-edit', '--no-ff', target])
  if (result.ok) {
    return { ok: true, merged: true, branch, output: (result.stdout || result.stderr).trim() }
  }
  const unmerged = await runGit(input.cwd, ['diff', '--name-only', '--diff-filter=U'])
  const conflicts = unmerged.ok ? unmerged.stdout.split(/\r?\n/).filter(Boolean) : []
  const mergeInProgress = await runGit(input.cwd, ['rev-parse', '--verify', '--quiet', 'MERGE_HEAD'])
  if (mergeInProgress.ok) {
    await runGit(input.cwd, ['merge', '--abort'])
  }
  const output = (result.stdout || '') + (result.stderr || '')
  return {
    ok: false,
    merged: false,
    conflict: conflicts.length > 0 || /CONFLICT/i.test(output),
    branch,
    output: output.trim(),
    error: conflicts.length > 0 ? `合并冲突：${conflicts.join(', ')}` : result.stderr.trim() || 'git merge 失败'
  }
}
