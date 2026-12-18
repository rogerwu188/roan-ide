import type { RoanRuntimeService } from '../../roan-runtime'

export const availableRevealWorkspace: RoanRuntimeService['prepareStructuredAgentSessionRevealWorkspace'] =
  async () => ({
    current: () => true,
    check: () => {},
    release: Object.assign(() => {}, { isCurrent: () => true })
  })
