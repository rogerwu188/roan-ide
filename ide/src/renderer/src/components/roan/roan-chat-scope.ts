import type { Scope } from './project-chat'
import { getRoanAuthState } from './roan-auth-state'
import { getRoanProjectState, projectOptionValue } from './roan-project-state'

export function authorized(scope: Scope, allowAllProjects = false): boolean {
  const auth = getRoanAuthState().status
  const projects = getRoanProjectState()
  return Boolean(
    auth?.configured &&
    auth.me &&
    auth.reviewOwner === scope.expectedOwner &&
    scope.project &&
    (scope.inTab ||
      projects.current === scope.project ||
      (allowAllProjects && !projects.current)) &&
    projects.loaded &&
    !projects.error &&
    projects.projects.some((p) => projectOptionValue(p) === scope.project)
  )
}
