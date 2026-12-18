import { describe, expect, it } from 'vitest'
import { getInheritedAgentSessionStampEnvKeysToDelete } from './pi-agent'

const EXPECTED_HOST_CREDENTIAL_KEYS = [
  'ROAN_AZURE_DEVOPS_TOKEN',
  'ROAN_AZURE_DEVOPS_PAT',
  'ROAN_AZURE_DEVOPS_ACCESS_TOKEN',
  'ROAN_GITEA_TOKEN',
  'ROAN_BITBUCKET_ACCESS_TOKEN',
  'ROAN_BITBUCKET_API_TOKEN'
] as const

describe('getInheritedAgentSessionStampEnvKeysToDelete', () => {
  it('includes all ROAN IDE host credential keys unless overridden in spawnEnv', () => {
    const defaultDeletions = getInheritedAgentSessionStampEnvKeysToDelete(undefined)
    for (const key of EXPECTED_HOST_CREDENTIAL_KEYS) {
      expect(defaultDeletions).toContain(key)
    }

    const withOverride = getInheritedAgentSessionStampEnvKeysToDelete({
      ROAN_AZURE_DEVOPS_TOKEN: 'explicit-value'
    })
    expect(withOverride).not.toContain('ROAN_AZURE_DEVOPS_TOKEN')
    expect(withOverride).toContain('ROAN_AZURE_DEVOPS_PAT')
    expect(withOverride).toContain('ROAN_GITEA_TOKEN')
  })
})
