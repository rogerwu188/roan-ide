import { safeStorage } from 'electron'
import { createHash } from 'node:crypto'
import { mkdirSync } from 'node:fs'
import { join } from 'node:path'
import { z } from 'zod'
import type { RoanRuntimeService } from '../runtime/roan-runtime'
import { getMeWithKey, roanRequest } from '../roan/roan-client'
import { siteAccount, type SiteAccount } from '../roan/site-account'
import { readRoanSettings } from '../roan/roan-settings'
import { onSystemResume } from '../power/system-power-lifecycle'
import { hookIdOfRule } from '../../shared/connector-webhook-contract'
import { WebhookHostService, type WebhookHostServiceDeps } from './webhook-host-service'
import { collectSiteEvents } from './site-hook-inbox'
import { SiteHookRoutes } from './site-hook-routes'

async function selectedProject(account: SiteAccount) {
  const response = await roanRequest<{ projects: { name: string }[] }>(
    'GET',
    '/v1/projects',
    account
  )
  const projects = response.data?.projects ?? []
  const selected = readRoanSettings().lastProject
  const project =
    projects.find((p) => p.name === selected) ?? (projects.length === 1 ? projects[0] : undefined)
  if (!project || !account.current()) throw new Error('No current project')
  return project.name
}

export function installSiteHooks(
  runtime: RoanRuntimeService,
  deps: WebhookHostServiceDeps,
  fenced: () => boolean
) {
  let stopped = false
  let active: { host: WebhookHostService; site: SiteHookRoutes } | undefined
  let timer: ReturnType<typeof setTimeout> | undefined
  let running = false
  let delay = 1000
  let nextPrune = 0

  function detach() {
    if (!active) return
    active.host.stop()
    if (runtime.getWebhooks() === active.host) runtime.setWebhooks(null)
    active = undefined
  }

  async function attach() {
    const login = await siteAccount()
    if (!login || !safeStorage.isEncryptionAvailable()) return
    const account = { ...login, current: () => !stopped && !fenced() && login.current() }
    const me = await getMeWithKey(login.key, login.baseUrl)
    if (!me.ok || !me.data?.email || !account.current()) return
    const owner = createHash('sha256')
      .update(JSON.stringify([login.baseUrl, me.data.email, me.data.name]))
      .digest('hex')
    const directory = join(deps.userDataPath, 'site-hooks', owner)
    const site = new SiteHookRoutes(directory, account, safeStorage, () => selectedProject(account))
    if (!(await site.discover()) || !account.current()) return
    mkdirSync(directory, { recursive: true, mode: 0o700 })
    const host = new WebhookHostService({
      ...deps,
      userDataPath: directory,
      cloud: () => null,
      account: () => (account.current() ? owner : null),
      routes: site.routes,
      site: {
        current: account.current,
        reveal: (id) => site.reveal(id),
        adapters: () => site.adapters()
      },
      runForEvent: (id, event, gate) =>
        account.current() ? deps.runForEvent(id, event, gate) : Promise.resolve(null)
    })
    active = { site, host }
    runtime.setWebhooks(host)
    await host.start()
    runtime.notifyBotsChanged({ kinds: ['settings'] })
  }

  async function sync() {
    if (active && !active.site.account.current()) detach()
    if (!active) await attach()
    if (!active) return false
    const { host, site } = active
    if (Date.now() > nextPrune) {
      site.prune()
      nextPrune = Date.now() + 3600000
    }
    const { deliveries } = z
      .object({ deliveries: z.array(z.unknown()).max(16) })
      .parse(await site.request('/v1/connector/poll', 'POST', {}))
    let saved = 0
    await collectSiteEvents({
      deliveries,
      automations: deps.automations.list,
      binding: (id) => site.binding(id),
      current: site.account.current,
      save: (event, envelope, matched) => {
        const hookId = hookIdOfRule(event.triggerId)
        if (!hookId || !site.account.current()) return false
        const accepted = site.persist(event.callId, hookId, envelope, matched)
        return !accepted || host.receiveSiteEvent(event)
      },
      acknowledge: async (callIds) => {
        await site.request('/v1/connector/acks', 'POST', { callIds })
        saved = callIds.length
      }
    })
    return saved > 0
  }

  async function tick() {
    if (running || stopped || fenced()) return
    running = true
    try {
      delay = (await sync()) ? 1000 : Math.min(delay * 2, 30000)
    } catch {
      delay = Math.min(delay * 2, 30000)
    } finally {
      running = false
      if (!stopped && !fenced()) timer = setTimeout(() => void tick(), delay)
      timer?.unref()
    }
  }
  const resume = onSystemResume(() => {
    clearTimeout(timer)
    void tick()
  })
  runtime.onClientEvent(
    (event) => {
      if (event.type === 'automationsChanged' || event.type === 'reposChanged')
        active?.host.changed()
    },
    { consumesTerminalSideEffects: false }
  )
  runtime.onBotsWritten(() => active?.host.botsWritten())
  void tick()
  return () => {
    stopped = true
    clearTimeout(timer)
    resume()
    detach()
  }
}
