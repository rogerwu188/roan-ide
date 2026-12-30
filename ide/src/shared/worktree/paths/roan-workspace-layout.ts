export type RoanWorkspaceLayout = {
  path: string
  nestWorkspaces: boolean
}

export function normalizeWorkspaceDirHistory(value: unknown): RoanWorkspaceLayout[] {
  return Array.isArray(value) ? value.filter(isRoanWorkspaceLayout) : []
}

function isRoanWorkspaceLayout(value: unknown): value is RoanWorkspaceLayout {
  return (
    typeof value === 'object' &&
    value !== null &&
    'path' in value &&
    typeof value.path === 'string' &&
    'nestWorkspaces' in value &&
    typeof value.nestWorkspaces === 'boolean'
  )
}
