import { createHash } from 'node:crypto'
import { mkdir, readFile, writeFile, access } from 'node:fs/promises'
import { join } from 'node:path'
import { app } from 'electron'
import type { ChatSite, RoanAuthStatus } from '../../../shared/roan/auth-types'
import { translateMain } from '../../i18n/main-translate'

let notify: ((id: string, site: ChatSite) => void) | undefined
export function onChatSite(listener: typeof notify) {
  notify = listener
}

function folder() {
  return join(app.getPath('userData'), 'example-project')
}

function digest(value: string) {
  return createHash('sha256').update(value).digest('hex')
}

function bindingFile(sessionId: string) {
  return join(folder(), 'site-' + digest(sessionId))
}

export function liveMapping(owner: string, adapter: string, session: string) {
  return join(folder(), digest(JSON.stringify([owner, adapter, session])))
}

// Older releases indexed resume handles by the exact verified identity, including the display name.
const identities = new Map<string, { site: ChatSite; identity: string }>()
export function rememberLiveIdentity(status: RoanAuthStatus) {
  if (status.reviewOwner && status.me) {
    identities.set(status.reviewOwner, {
      site: { owner: status.reviewOwner, name: status.siteName || new URL(status.baseUrl).host },
      identity: JSON.stringify([status.baseUrl, status.me.email, status.me.name])
    })
  }
}

export async function liveChatSite(
  sessionId: string,
  providerId?: string
): Promise<ChatSite | null> {
  if (!sessionId || typeof sessionId !== 'string') return null
  const saved = await readSite(sessionId)
  if (saved) return saved
  for (const { site, identity } of identities.values()) {
    const paths = [liveMapping(identity, 'codex', sessionId)]
    if (providerId && typeof providerId === 'string')
      paths.push(liveMapping(identity, 'claude_code', providerId))
    for (const path of paths) {
      if (
        await access(path).then(
          () => true,
          () => false
        )
      ) {
        // Preserve a verified legacy match even if the next launch starts on another site.
        return await saveSite(sessionId, site)
      }
    }
  }
  return null
}

async function readSite(sessionId: string): Promise<ChatSite | null> {
  try {
    const site = JSON.parse(await readFile(bindingFile(sessionId), 'utf8'))
    if (typeof site?.owner === 'string' && site.owner && typeof site.name === 'string')
      return { owner: site.owner, name: site.name }
    throw new Error('Invalid chat site')
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== 'ENOENT') throw error
  }
  return null
}

async function saveSite(sessionId: string, site: ChatSite) {
  await mkdir(folder(), { recursive: true, mode: 0o700 })
  try {
    await writeFile(bindingFile(sessionId), JSON.stringify(site), { flag: 'wx', mode: 0o600 })
    return site
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== 'EEXIST') throw error
    const saved = await readSite(sessionId)
    if (!saved) throw error
    return saved
  }
}

function checkOwner(previous: ChatSite | null, owner: string | undefined) {
  if (previous && previous.owner !== owner) {
    throw new Error(
      translateMain('roan.chatOtherSite', 'Belongs to {{site}}. Switch back to continue.', {
        site: previous.name
      })
    )
  }
}

export async function bindLiveSite(
  sessionId: string,
  providerId: string | undefined,
  status: RoanAuthStatus
) {
  const previous = await liveChatSite(sessionId, providerId)
  checkOwner(previous, status.reviewOwner)
  if (!status.reviewOwner) return
  const site: ChatSite = {
    owner: status.reviewOwner,
    name: status.siteName || new URL(status.baseUrl).host
  }
  if (!previous) checkOwner(await saveSite(sessionId, site), status.reviewOwner)
  notify?.(sessionId, site)
}
