import type { SkillInstallDestination } from '../../../shared/skills/installation/skill-install-contract'
import type { RoanRuntimeService } from '../../runtime/roan-runtime'

export async function classifySkillCloudInstallTarget(
  runtime: RoanRuntimeService,
  input: { environmentId?: string; destination: SkillInstallDestination }
): Promise<'local' | 'remote'> {
  return input.environmentId || (await runtime.skillInstallDestinationUsesSsh(input.destination))
    ? 'remote'
    : 'local'
}
