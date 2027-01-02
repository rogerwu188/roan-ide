import api from 'undici/lib/api/index.js'
import Agent from 'undici/lib/dispatcher/agent.js'
import Dispatcher from 'undici/lib/dispatcher/dispatcher.js'
import EnvHttpProxyAgent from 'undici/lib/dispatcher/env-http-proxy-agent.js'
import { getGlobalDispatcher, setGlobalDispatcher } from 'undici/lib/global.js'

/** Electron 45's bundled undici (7.30.2) asserts in a socket event, which no caller can catch, when a
 * `Connection: close` response ends while its reader is paused. Route fetch through the fixed package. */
export function installFetchDispatcher(): void {
  // Node installs its own proxy dispatcher for NODE_USE_ENV_PROXY / --use-env-proxy.
  if (getGlobalDispatcher()?.constructor.name !== 'EnvHttpProxyAgent') {
    setGlobalDispatcher(new Agent())
    return
  }
  // Proxy tunnels call Dispatcher#connect, which only undici's slower root entry attaches.
  Object.assign(Dispatcher.prototype, api)
  setGlobalDispatcher(new EnvHttpProxyAgent())
}
