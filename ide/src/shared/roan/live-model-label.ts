import {
  CLAUDE_SESSION_OPTION_CATALOG,
  CODEX_SESSION_OPTION_CATALOG
} from '../agent-session/options/catalog-providers/agent-session-option-catalog-claude-codex'
import { labelFromModelId } from '../agent-session/options/model-catalog/model-id-label'
import type { PoolProvider } from './pool-selection'

/** A site can offer models newer than the desktop's catalog. Only format display text. */
export function liveModelLabel(provider: PoolProvider, id: string): string {
  const catalog =
    provider === 'claude' ? CLAUDE_SESSION_OPTION_CATALOG : CODEX_SESSION_OPTION_CATALOG
  const known = catalog.models.find((entry) => entry.id === id)
  return known?.label ?? labelFromModelId(id).replace(/^GPT (?=\d)/, 'GPT-')
}
