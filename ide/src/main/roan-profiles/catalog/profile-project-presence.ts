import type {
  FindRoanProfileProjectsByPathArgs,
  FindRoanProfileProjectsByPathResult
} from '../../../shared/roan-profiles/roan-profiles'
import { getRoanProfileListState } from '../profile-index-store'
import { readProfileState } from '../project-transfer/profile-project-state-file'
import { repoPhysicalKey } from '../project-transfer/profile-project-worktree-identity'

function cleanOptionalString(value: string | null | undefined): string | null {
  const trimmed = value?.trim()
  return trimmed ? trimmed : null
}

export function findRoanProfileProjectsByPath(
  args: FindRoanProfileProjectsByPathArgs,
  userDataPath: string
): FindRoanProfileProjectsByPathResult {
  const path = args.path.trim()
  if (!path) {
    throw new Error('invalid_roan_profile_project_path')
  }

  const excludeProfileId = cleanOptionalString(args.excludeProfileId)
  const candidateKey = repoPhysicalKey({
    path,
    connectionId: cleanOptionalString(args.connectionId),
    executionHostId: args.executionHostId ?? undefined
  })
  const projects: FindRoanProfileProjectsByPathResult['projects'] = []

  for (const profile of getRoanProfileListState(userDataPath).profiles) {
    if (profile.id === excludeProfileId) {
      continue
    }
    const state = readProfileState(profile.id, userDataPath)
    for (const repo of state.repos) {
      if (repoPhysicalKey(repo) !== candidateKey) {
        continue
      }
      projects.push({
        profileId: profile.id,
        profileName: profile.name,
        profileKind: profile.kind,
        repoId: repo.id,
        repoName: repo.displayName || repo.path
      })
    }
  }

  return { projects }
}
