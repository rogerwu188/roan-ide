import type { AgentOptions } from 'node:http'
import { delimiter, isAbsolute } from 'node:path'
import process from 'node:process'
import * as tls from 'node:tls'
import type { Dispatcher as UndiciDispatcher } from 'undici'

// Keep in sync with src/shared/network/os-ca-policy.ts.
const ROAN_OS_CA_POLICY_SET_ENV = 'ROAN_OS_CA_POLICY_SET'
const CA_POLICY_FLAG_RE =
  /(?:^|[\s"'])--(?:(?:no[-_])?use[-_](?:system|bundled|openssl)[-_]ca|experimental[-_](?:default[-_])?config[-_]file)(?=$|[\s="'])/
const UNDICI_GLOBAL_DISPATCHER_SYMBOLS = [
  Symbol.for('undici.globalDispatcher.2'),
  Symbol.for('undici.globalDispatcher.1')
] as const

let initialization: Promise<void> | undefined
let enabled = false
let startupGlobalDispatchers: readonly unknown[] = []
let sysCerts: readonly string[] | null = null
let sysFailed = false
let mergedCa: readonly string[] | undefined
let dispatcherP: Promise<UndiciDispatcher> | null = null
let dispatcherCa: readonly string[] | null = null

function hasExplicitCaPolicy(env: NodeJS.ProcessEnv): boolean {
  if (
    env.NODE_USE_SYSTEM_CA !== undefined ||
    Boolean(env.NODE_EXTRA_CA_CERTS) ||
    env[ROAN_OS_CA_POLICY_SET_ENV] === '1'
  ) {
    return true
  }
  if (
    [env.NODE_OPTIONS, env.ROAN_NODE_OPTIONS, env.BUN_OPTIONS].some((v) =>
      Boolean(v && CA_POLICY_FLAG_RE.test(v.replaceAll('"', '')))
    )
  ) {
    return true
  }
  if (
    process.execArgv.some((a) => CA_POLICY_FLAG_RE.test(a)) ||
    process.argv.slice(2).some((a) => CA_POLICY_FLAG_RE.test(a))
  ) {
    return true
  }
  const { SSL_CERT_FILE: f, SSL_CERT_DIR: d } = env
  return Boolean(
    (f && !isAbsolute(f)) || (d && d.split(delimiter).some((p) => p && !isAbsolute(p)))
  )
}

function isSameCertSet(a: readonly string[], b: readonly string[]): boolean {
  const s = new Set(b)
  return new Set(a).size === s.size && a.every((c) => s.has(c))
}

function readGlobalDispatchers(): readonly unknown[] {
  return UNDICI_GLOBAL_DISPATCHER_SYMBOLS.map((sym) => Reflect.get(globalThis, sym))
}

function hasCustomGlobalDispatcher(): boolean {
  const current = readGlobalDispatchers()
  return current.some((value, index) => value !== startupGlobalDispatchers[index])
}

function resolveOsTrustCa(): readonly string[] | undefined {
  if (hasExplicitCaPolicy(process.env) || typeof tls.getCACertificates !== 'function') {
    return undefined
  }
  try {
    const defaultCerts = tls.getCACertificates('default')
    if (defaultCerts.length === 0) {
      return undefined
    }
    const bundledCerts = tls.getCACertificates('bundled')
    if (!isSameCertSet(defaultCerts, bundledCerts)) {
      return undefined
    }
    if (sysFailed) {
      return undefined
    }
    sysCerts ??= tls.getCACertificates('system')
    if (sysCerts.length === 0) {
      return undefined
    }
    mergedCa ??= Array.from(new Set([...bundledCerts, ...sysCerts]))
    return mergedCa
  } catch (error) {
    if (!sysFailed) {
      sysFailed = true
      console.warn('[network] Failed to load OS CA certificates', error)
    }
    return undefined
  }
}

// Importing undici/lib/global installs an Agent. Check for a preload before importing it,
// then record our own dispatcher so later custom trust policies still take precedence.
async function initializeRoandFetch(): Promise<void> {
  if ('bun' in process.versions) {
    enabled = true
    return
  }

  const existing = readGlobalDispatchers()
  // --use-env-proxy configures both Node HTTP and fetch before user modules run.
  // A preload can also install an EnvHttpProxyAgent with its own trust settings.
  // An ESM import of node:http itself initializes Node's lazy fetch dispatcher.
  const { globalAgent } = process.getBuiltinModule('node:http')
  const httpOptions: AgentOptions | undefined = Reflect.get(globalAgent, 'options')
  const envProxy =
    httpOptions?.proxyEnv === process.env &&
    existing.every((value) => value?.constructor?.name === 'EnvHttpProxyAgent')
  if (!envProxy && existing.some((value) => value !== undefined)) {
    return
  }
  try {
    const ready = globalThis.fetch('data:,')
    startupGlobalDispatchers = readGlobalDispatchers()
    await ready
  } catch {
    return
  }
  const { installFetchDispatcher } = await import('./fetch-dispatcher.ts')
  if (hasCustomGlobalDispatcher()) {
    return
  }
  installFetchDispatcher()
  startupGlobalDispatchers = readGlobalDispatchers()
  enabled = true
}

/** Opt roand into per-request OS CA trust without changing Node's TLS defaults. */
export function enableOsTrustForRoanRequests(): Promise<void> {
  return (initialization ??= initializeRoandFetch())
}

/** Check policy on every call and return the memoized default+system CA list for ROAN IDE's own HTTPS requests. */
export function getOsTrustCa(): Promise<readonly string[] | undefined> {
  return enabled ? Promise.resolve(resolveOsTrustCa()) : Promise.resolve(undefined)
}

function isHttpsUrl(input: string | URL): boolean {
  return input instanceof URL ? input.protocol === 'https:' : /^https:/i.test(input.trim())
}

function getNodeOsTrustDispatcher(ca: readonly string[]): Promise<UndiciDispatcher> {
  if (!dispatcherP || dispatcherCa !== ca) {
    const previous = dispatcherP
    dispatcherCa = ca
    dispatcherP = import('./fetch-dispatcher.ts')
      .then(({ createFetchDispatcher }) => createFetchDispatcher(ca))
      .catch((error) => {
        dispatcherP = null
        dispatcherCa = null
        throw error
      })
    if (previous) {
      void previous.then((agent) => agent.close()).catch(() => undefined)
    }
  }
  return dispatcherP
}

/** Direct fetch that attaches per-request OS CA trust on HTTPS calls when enabled for roand. */
export async function directFetchWithOsTrust(
  input: string | URL,
  init?: RequestInit,
  beforeSend?: () => void
): Promise<Response> {
  let requestInit = init
  if (
    isHttpsUrl(input) &&
    !(
      init &&
      (('dispatcher' in init && init.dispatcher !== undefined) ||
        ('tls' in init && init.tls !== undefined))
    ) &&
    ('bun' in process.versions || !hasCustomGlobalDispatcher())
  ) {
    const ca = await getOsTrustCa()
    if (ca) {
      const trust =
        'bun' in process.versions
          ? { tls: { ca: [...ca] } }
          : { dispatcher: await getNodeOsTrustDispatcher(ca) }
      requestInit = { ...init, ...trust }
    }
  }
  beforeSend?.()
  return globalThis.fetch(input, requestInit)
}
