import api from 'undici/lib/api/index.js'
import Agent from 'undici/lib/dispatcher/agent.js'
import Dispatcher from 'undici/lib/dispatcher/dispatcher.js'
import EnvHttpProxyAgent from 'undici/lib/dispatcher/env-http-proxy-agent.js'
import { getGlobalDispatcher, setGlobalDispatcher } from 'undici/lib/global.js'

/** Node 24.22.3 and Electron 45 bundle undici 7.30.2, which asserts when a
 * Connection: close response ends while its reader is paused. */
export function createFetchDispatcher(ca?: readonly string[]) {
  const current = getGlobalDispatcher()
  const tls = ca ? { ca: [...ca] } : undefined
  // Node installs its own proxy dispatcher for NODE_USE_ENV_PROXY / --use-env-proxy.
  if (
    !(current instanceof EnvHttpProxyAgent) &&
    current?.constructor.name !== 'EnvHttpProxyAgent'
  ) {
    return new Agent({ connect: tls })
  }
  // Proxy tunnels call Dispatcher#connect, which only undici's slower root entry attaches.
  Object.assign(Dispatcher.prototype, api)
  return new EnvHttpProxyAgent({ connect: tls, proxyTls: tls })
}

export function installFetchDispatcher(): void {
  setGlobalDispatcher(createFetchDispatcher())
}
