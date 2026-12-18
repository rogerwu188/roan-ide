import {
  ROAN_ACCOUNT_APPROVE_IN_BROWSER_RUNTIME_CAPABILITY,
  ROAN_ACCOUNT_SERVER_SIGN_IN_RUNTIME_CAPABILITY
} from '../../shared/roan-account-runtime-capabilities'
import type { RoanServerSignIn } from './roan-server-sign-in'

export type RoanServerSignInSource = RoanServerSignIn | (() => Promise<RoanServerSignIn>)

let installedSource: RoanServerSignInSource | null = null
let resolvedInstance: RoanServerSignIn | null = null
let loadingPromise: Promise<RoanServerSignIn | null> | null = null
let generation = 0

/** One account per host process; the runtime advertises the capability only once installed. */
export function installRoanServerSignIn(server: RoanServerSignInSource | null): void {
  generation += 1
  resolvedInstance?.dispose()
  resolvedInstance = typeof server === 'function' ? null : server
  installedSource = server
  loadingPromise = null
}

export function getRoanServerSignIn(): RoanServerSignIn | null {
  return resolvedInstance
}

export function resolveRoanServerSignIn(): Promise<RoanServerSignIn | null> {
  if (resolvedInstance) {
    return Promise.resolve(resolvedInstance)
  }
  const source = installedSource
  if (!source) {
    return Promise.resolve(null)
  }
  if (typeof source !== 'function') {
    resolvedInstance = source
    return Promise.resolve(source)
  }
  if (!loadingPromise) {
    const loadGeneration = generation
    const loading = source()
      .then((instance) => {
        if (generation !== loadGeneration) {
          instance.dispose()
          return resolvedInstance
        }
        resolvedInstance = instance
        return instance
      })
      .catch((error) => {
        if (loadingPromise === loading) {
          loadingPromise = null
        }
        throw error
      })
    loadingPromise = loading
  }
  return loadingPromise
}

export function hasRoanServerSignInInstalled(): boolean {
  return installedSource !== null
}

/** Only a host that installed its account sign-in can be signed in by a client. */
export function roanAccountRuntimeCapabilities(): string[] {
  return installedSource
    ? [
        ROAN_ACCOUNT_SERVER_SIGN_IN_RUNTIME_CAPABILITY,
        ROAN_ACCOUNT_APPROVE_IN_BROWSER_RUNTIME_CAPABILITY
      ]
    : []
}
