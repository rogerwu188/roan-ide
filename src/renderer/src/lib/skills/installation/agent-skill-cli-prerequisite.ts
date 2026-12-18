import { toast } from 'sonner'
import type { CliInstallStatus } from '../../../../../shared/cli/cli-install-types'
import { translate } from '@/i18n/i18n'
import { formatCliUserFacingDetail } from '@/lib/cli/cli-user-facing-detail'

type EnsureRoanCliAvailableOptions = {
  onStatusChange?: (status: CliInstallStatus) => void
  registrationPromptDelayMs?: number
}

export function isRoanCliAvailableOnPath(status: CliInstallStatus | null | undefined): boolean {
  return status?.state === 'installed' && status.pathConfigured === true
}

export async function ensureRoanCliAvailableForAgentSkillTerminal({
  onStatusChange,
  registrationPromptDelayMs = 700
}: EnsureRoanCliAvailableOptions = {}): Promise<CliInstallStatus | null> {
  try {
    const status = await window.api.cli.getInstallStatus()
    onStatusChange?.(status)

    if (!status.supported) {
      showCliPrerequisiteWarning(status)
      return status
    }

    if (status.pathConfigured === null) {
      showCliPrerequisiteWarning(status)
      return status
    }

    if (status.state !== 'installed' || status.pathConfigured === false) {
      // Show app context before macOS can immediately present its native authorization prompt.
      await showRoanCliRegistrationPromptToast(registrationPromptDelayMs)
      const next = await window.api.cli.install()
      onStatusChange?.(next)
      showCliPrerequisiteWarning(next)
      return next
    }

    return status
  } catch (error) {
    toast.error(
      error instanceof Error
        ? formatCliUserFacingDetail(error.message) || error.message
        : translate(
            'auto.lib.agent.skill.cli.prerequisite.8d6eedf97e',
            'Failed to register the ROAN IDE CLI in PATH.'
          )
    )
    return null
  }
}

async function showRoanCliRegistrationPromptToast(delayMs = 700): Promise<void> {
  toast.message(
    translate(
      'auto.lib.agentSkillCliPrerequisite.registrationToastTitle',
      'ROAN IDE needs to register its CLI on PATH.'
    ),
    {
      description: translate(
        'auto.lib.agentSkillCliPrerequisite.registrationToastDescription',
        'Approve the system prompt so skill setup can use the ROAN IDE CLI command.'
      )
    }
  )
  await delay(delayMs)
}

function delay(ms: number): Promise<void> {
  if (ms <= 0) {
    return Promise.resolve()
  }
  return new Promise((resolve) => window.setTimeout(resolve, ms))
}

function showCliPrerequisiteWarning(status: CliInstallStatus): void {
  if (!status.supported) {
    toast.warning(
      translate(
        'auto.lib.agent.skill.cli.prerequisite.2db0bd7515',
        'ROAN IDE CLI registration is unavailable'
      ),
      {
        description:
          formatCliUserFacingDetail(status.detail) ||
          translate(
            'auto.lib.agent.skill.cli.prerequisite.15cbedc3e3',
            'Install the ROAN IDE CLI before running agent skill setup.'
          )
      }
    )
    return
  }

  if (status.state !== 'installed') {
    toast.warning(
      translate(
        'auto.lib.agent.skill.cli.prerequisite.e99d7dc36f',
        'ROAN IDE CLI registration needs attention'
      ),
      {
        description:
          formatCliUserFacingDetail(status.detail) ||
          translate(
            'auto.lib.agent.skill.cli.prerequisite.15cbedc3e3',
            'Install the ROAN IDE CLI before running agent skill setup.'
          )
      }
    )
    return
  }

  if (status.pathConfigured === null) {
    toast.warning(
      translate(
        'auto.lib.agent.skill.cli.prerequisite.windowsPathUnknown',
        'ROAN IDE could not check your Windows user PATH'
      ),
      {
        description:
          formatCliUserFacingDetail(status.detail) ||
          translate(
            'auto.lib.agent.skill.cli.prerequisite.refreshCliRegistration',
            'Refresh CLI registration status and try again.'
          )
      }
    )
    return
  }

  if (status.pathConfigured === false) {
    // Installer shells must resolve the ROAN IDE CLI for agent skill affordances to work.
    toast.warning(
      translate(
        'auto.lib.agent.skill.cli.prerequisite.79371593b0',
        'ROAN IDE CLI is not visible on PATH yet'
      ),
      {
        description:
          formatCliUserFacingDetail(status.detail) ||
          translate(
            'auto.lib.agent.skill.cli.prerequisite.0f116999f1',
            'Restart your shell or add the ROAN IDE CLI directory to PATH before setup.'
          )
      }
    )
  }
}
