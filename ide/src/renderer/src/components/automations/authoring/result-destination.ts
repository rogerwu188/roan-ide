import { botResultsPlace } from '../../../../../shared/automation-bot-target'
import type { AutomationBotTarget } from '../../../../../shared/automations/automation-definition'
import { parseLinearIssueInput } from '../../../../../shared/linear/links'

export function linearDestination(text: string, saved: AutomationBotTarget['resultsTo']) {
  const value = text.trim()
  if (!value) {
    return null
  }
  if (typeof saved === 'object' && 'linearIssue' in saved && botResultsPlace(saved) === value) {
    return saved
  }
  // Keep the full URL: its workspace disambiguates identical issue keys.
  return parseLinearIssueInput(value) ? { linearIssue: value } : null
}
