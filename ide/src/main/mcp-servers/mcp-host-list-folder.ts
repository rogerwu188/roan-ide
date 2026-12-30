import { join } from 'node:path'
import { getProfileUserDataPath } from '../roan-profiles/profile-storage-paths'

/** `<userData>/mcp-servers`; the host's MCP list is `.roan/bot-tools.json` inside, as in a bot's home. */
export const mcpHostListFolder = (): string => join(getProfileUserDataPath(), 'mcp-servers')
