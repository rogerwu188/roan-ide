import type {
  RoanDiffFile,
  RoanDiffHunk,
  RoanDiffInput,
  RoanDiffResponse,
  RoanRepoInfo
} from '../../shared/roan/types'
import {
  currentHead,
  fetchRef,
  resolveLocalRef,
  runGit,
  parseRepoFromRemote,
  sanitizeRemote
} from './roan-git-review'
export {
  fetchRef,
  mergeRef,
  runGit,
  parseRepoFromRemote,
  type GitRunResult
} from './roan-git-review'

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
      if (url.ok) {
        remoteUrl = url.stdout.trim()
      }
    }
  }
  remoteUrl = sanitizeRemote(remoteUrl)
  const repo = parseRepoFromRemote(remoteUrl)
  return { ok: true, cwd, repo, branch: branch || undefined, remoteUrl: remoteUrl || undefined }
}

type NameStatusEntry = {
  status: string
  oldPath?: string
  path: string
}

async function readNameStatus(
  cwd: string,
  base: string,
  target: string
): Promise<Map<string, NameStatusEntry>> {
  const res = await runGit(cwd, ['diff', '--name-status', '-z', base, target, '--'])
  const map = new Map<string, NameStatusEntry>()
  if (!res.ok) {
    return map
  }
  const tokens = res.stdout.split('\0').filter((t) => t.length > 0)
  let i = 0
  while (i < tokens.length) {
    const status = tokens[i++] ?? ''
    if (status.startsWith('R') || status.startsWith('C')) {
      const oldPath = tokens[i++] ?? ''
      const path = tokens[i++] ?? ''
      if (path) {
        map.set(path, { status, oldPath, path })
      }
    } else {
      const path = tokens[i++] ?? ''
      if (path) {
        map.set(path, { status, path })
      }
    }
  }
  return map
}

function normalizeStatus(letter: string): 'modified' | 'added' | 'deleted' | 'renamed' {
  const c = letter.charAt(0).toUpperCase()
  if (c === 'A') {
    return 'added'
  }
  if (c === 'D') {
    return 'deleted'
  }
  if (c === 'R' || c === 'C') {
    return 'renamed'
  }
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
    if (!file) {
      continue
    }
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
    if (!hunk) {
      continue
    }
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
export async function getDiff(input: RoanDiffInput): Promise<RoanDiffResponse> {
  const remote = input.remote?.trim() || 'origin'
  if (!input.cwd || !input.ref) {
    return { ok: false, errorCode: 'BAD_INPUT', error: '缺少仓库目录或回执分支' }
  }
  const fetched = input.fetch !== false
  let target: string | null
  if (fetched) {
    const res = await fetchRef({ cwd: input.cwd, ref: input.ref, remote, repo: input.repo })
    if (!res.ok || !res.ref) {
      return {
        ok: false,
        errorCode: 'FETCH_FAILED',
        fetched: false,
        error: res.error,
        fetchError: res.error
      }
    }
    target = res.ref
  } else {
    target = await resolveLocalRef(input.cwd, input.ref, remote)
    if (!target) {
      return { ok: false, errorCode: 'REF_NOT_FOUND', error: '找不到指定的回执分支或提交', fetched }
    }
  }
  const current = await currentHead(input.cwd)
  if (!current) {
    return { ok: false, errorCode: 'REF_NOT_FOUND', error: '找不到当前工作区的提交', fetched }
  }
  let baseSha: string | null
  if (input.baseRef) {
    baseSha = await resolveLocalRef(input.cwd, input.baseRef, remote)
    if (!baseSha) {
      return { ok: false, errorCode: 'REF_NOT_FOUND', error: '找不到对比分支或提交', fetched }
    }
  } else {
    const mb = await runGit(input.cwd, ['merge-base', current.headSha, target])
    if (!mb.ok || !mb.stdout.trim()) {
      return {
        ok: false,
        errorCode: 'NO_MERGE_BASE',
        error: '找不到共同祖先，请检查工作区和仓库',
        fetched
      }
    }
    baseSha = mb.stdout.trim()
  }
  const diffRes = await runGit(input.cwd, [
    '-c',
    'core.quotePath=false',
    'diff',
    '--src-prefix=a/',
    '--dst-prefix=b/',
    '--no-color',
    '--no-ext-diff',
    '--no-textconv',
    '--unified=3',
    baseSha,
    target,
    '--'
  ])
  if (!diffRes.ok) {
    return { ok: false, errorCode: 'GIT_DIFF_FAILED', error: 'git diff 失败', fetched }
  }
  const files = parseUnifiedDiff(diffRes.stdout)
  const statusMap = await readNameStatus(input.cwd, baseSha, target)
  for (const f of files) {
    const entry = statusMap.get(f.path) ?? statusMap.get(f.oldPath ?? '')
    if (entry) {
      f.status = normalizeStatus(entry.status)
      if (entry.oldPath) {
        f.oldPath = entry.oldPath
      }
    }
  }
  return {
    ok: true,
    ref: input.ref,
    baseRef: input.baseRef,
    currentBranch: current.branch || undefined,
    targetSha: target,
    headSha:
      current.branch && fetched && remote === 'origin' && !input.baseRef
        ? current.headSha
        : undefined,
    mergeBase: baseSha,
    files,
    fetched
  }
}
