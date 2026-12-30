import { roanUi } from '../../roan/roan-ui-state'

// Only use a visible chat. A split pane needs an explicit scope to avoid copying its neighbour.
const actions = new Map<string, () => Promise<void>>()

export function registerNativePoolAction(scope: string, action: () => Promise<void>) {
  actions.set(scope, action)
  return () => {
    if (actions.get(scope) === action) actions.delete(scope)
  }
}

export function openPoolFromAccount(scope?: string) {
  const action = scope
    ? actions.get(scope)
    : actions.size === 1
      ? actions.values().next().value
      : undefined
  if (action) void action()
  else roanUi.openPool()
}
