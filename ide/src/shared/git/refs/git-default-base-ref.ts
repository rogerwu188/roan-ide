import { iterateProcessOutputLines } from '../../process-observation/process-output-field-scanner'
import { readGitConfigSnapshot } from '../commands/git-config-snapshot-runner'

export const DEFAULT_BASE_REF_PROBES: readonly { ref: string; returnAs: string }[] = [
  { ref: 'refs/remotes/origin/main', returnAs: 'origin/main' },
  { ref: 'refs/remotes/origin/master', returnAs: 'origin/master' },
  { ref: 'refs/heads/main', returnAs: 'main' },
  { ref: 'refs/heads/master', returnAs: 'master' }
]

export type GitExec = (argv: string[]) => Promise<{ stdout: string }>

/** Where a new task starts: the repo's known default, else the best branch it has; a failed read rejects. */
export async function readDefaultBaseRefViaExec(exec: GitExec): Promise<string | null> {
  return (await readKnownDefaultBaseRefViaExec(exec)) ?? readFallbackBaseRefViaExec(exec)
}

/** The default the repo itself declares, never a guess; a failed read rejects. */
export async function readKnownDefaultBaseRefViaExec(exec: GitExec): Promise<string | null> {
  const originHeadRef = 'refs/remotes/origin/HEAD'
  const refs = [originHeadRef, ...DEFAULT_BASE_REF_PROBES.map(({ ref }) => ref)]
  // A character class forces exact matching instead of including descendants such as main/topic.
  const patterns = refs.map((ref) => `${ref.slice(0, -1)}[${ref.slice(-1)}]`)
  const { stdout } = await exec(['for-each-ref', '--format=%(refname)%00%(symref)', ...patterns])
  const presentRefs = new Set<string>()
  for (const line of iterateProcessOutputLines(stdout)) {
    const separator = line.indexOf('\0')
    if (separator === -1) {
      continue
    }
    const ref = line.slice(0, separator)
    const target = line.slice(separator + 1)
    if (ref === originHeadRef && target) {
      return target.replace(/^refs\/remotes\//, '')
    }
    presentRefs.add(ref)
  }
  return (
    DEFAULT_BASE_REF_PROBES.find(({ ref }) => presentRefs.has(ref))?.returnAs ??
    readRemotelessDefaultBranchViaExec(exec)
  )
}

/**
 * With no remote, the repo's own default: init.defaultBranch if that branch exists, else HEAD's branch.
 * HEAD is the cwd's worktree, so run this from the primary checkout, not a linked worktree.
 * Qualified because clients read a bare name other than main/master as a remote ref.
 */
async function readRemotelessDefaultBranchViaExec(exec: GitExec): Promise<string | null> {
  const config = await readGitConfigSnapshot(exec)
  for (const key of config.keys()) {
    if (/^remote\..+\.url$/.test(key)) {
      return null
    }
  }
  const initDefaultBranch = config.get('init.defaultbranch')?.at(-1)
  const initDefaultRef = initDefaultBranch ? `refs/heads/${initDefaultBranch}` : null
  const candidateHeadRef = await readHeadBranchRef(exec)
  const candidates = [
    ...(initDefaultRef ? [initDefaultRef] : []),
    ...(candidateHeadRef && candidateHeadRef !== initDefaultRef ? [candidateHeadRef] : [])
  ]
  if (candidates.length === 0) {
    return null
  }
  const present = await readPresentRefs(exec, candidates)
  if (initDefaultRef && present.has(initDefaultRef)) {
    return initDefaultRef
  }
  return candidateHeadRef && present.has(candidateHeadRef) ? candidateHeadRef : null
}

async function readHeadBranchRef(exec: GitExec): Promise<string | null> {
  const ref = await exec(['symbolic-ref', '--quiet', 'HEAD'])
    .then(({ stdout }) => stdout.trim())
    .catch(() => '')
  return ref.startsWith('refs/heads/') ? ref : null
}

/** Existing refs among `refs`, each with its upstream ref ('' when it has none). */
async function readPresentRefs(
  exec: GitExec,
  refs: readonly string[]
): Promise<Map<string, string>> {
  // The character class forces an exact match, so main never matches main/topic.
  const patterns = refs.map((ref) =>
    ref.replace(/([*?[\]\\])/g, '\\$1').replace(/^refs\/(head|remote)s\//, 'refs/$1[s]/')
  )
  const { stdout } = await exec(['for-each-ref', '--format=%(refname)%00%(upstream)', ...patterns])
  const present = new Map<string, string>()
  for (const line of iterateProcessOutputLines(stdout)) {
    const [ref = '', upstream = ''] = line.trim().split('\0')
    present.set(ref, upstream)
  }
  return present
}

const REMOTE_REF_PREFIX = 'refs/remotes/'

/**
 * For a repo that declares no default, such as a single-branch clone: the current branch's
 * remote-tracking ref, then the current branch, then the only remote branch.
 */
export async function readFallbackBaseRefViaExec(exec: GitExec): Promise<string | null> {
  const headRef = await readHeadBranchRef(exec)
  if (headRef) {
    const sameNameRef = `${REMOTE_REF_PREFIX}origin/${headRef.slice('refs/heads/'.length)}`
    const present = await readPresentRefs(exec, [headRef, sameNameRef])
    const upstream = present.get(headRef)
    // A configured upstream can name a remote branch that was never fetched or is gone.
    if (
      upstream?.startsWith(REMOTE_REF_PREFIX) &&
      (upstream === sameNameRef
        ? present.has(upstream)
        : (await readPresentRefs(exec, [upstream])).has(upstream))
    ) {
      return upstream.slice(REMOTE_REF_PREFIX.length)
    }
    if (present.has(sameNameRef)) {
      return sameNameRef.slice(REMOTE_REF_PREFIX.length)
    }
    if (present.has(headRef)) {
      return headRef
    }
  }
  // Only uniqueness matters, so the cap just bounds a repo with thousands of remote branches.
  const { stdout } = await exec([
    'for-each-ref',
    '--count=64',
    '--format=%(refname)%00%(symref)',
    'refs/remotes'
  ])
  const remoteRefs: string[] = []
  for (const line of iterateProcessOutputLines(stdout)) {
    const [ref = '', symref = ''] = line.trim().split('\0')
    if (ref.startsWith(REMOTE_REF_PREFIX) && !symref) {
      remoteRefs.push(ref)
    }
  }
  return remoteRefs.length === 1 ? remoteRefs[0].slice(REMOTE_REF_PREFIX.length) : null
}

/**
 * The declared default only; a failed read counts as none. Merge, cleanup and review checks use this:
 * a guessed base can be the work branch itself, which would make unmerged work look merged.
 */
export async function resolveDefaultBaseRefViaExec(exec: GitExec): Promise<string | null> {
  try {
    return await readKnownDefaultBaseRefViaExec(exec)
  } catch {
    return null
  }
}

/** Branch a remote's `refs/remotes/<remote>/HEAD` points at, or null when git never recorded it. */
export async function resolveRemoteHeadBranchViaExec(
  exec: GitExec,
  remoteName: string
): Promise<string | null> {
  const headRef = `refs/remotes/${remoteName}/HEAD`
  const branchPrefix = `refs/remotes/${remoteName}/`
  try {
    const { stdout } = await exec([
      'for-each-ref',
      '--format=%(refname)%00%(symref)',
      `${headRef.slice(0, -1)}[${headRef.slice(-1)}]`
    ])
    for (const line of iterateProcessOutputLines(stdout)) {
      const [ref, target] = line.split('\0')
      if (ref === headRef && target?.startsWith(branchPrefix)) {
        return target.slice(branchPrefix.length)
      }
    }
    return null
  } catch {
    return null
  }
}
