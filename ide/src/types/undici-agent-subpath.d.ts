declare module 'undici/lib/dispatcher/agent.js' {
  import type { Agent } from 'undici'
  const AgentCtor: typeof Agent
  export default AgentCtor
}

declare module 'undici/lib/dispatcher/env-http-proxy-agent.js' {
  import type { EnvHttpProxyAgent } from 'undici'
  const EnvHttpProxyAgentCtor: typeof EnvHttpProxyAgent
  export default EnvHttpProxyAgentCtor
}

declare module 'undici/lib/global.js' {
  import type { Dispatcher } from 'undici'
  export function getGlobalDispatcher(): Dispatcher | undefined
  export function setGlobalDispatcher(dispatcher: Dispatcher): void
}

declare module 'undici/lib/dispatcher/dispatcher.js' {
  import type { Dispatcher } from 'undici'
  const DispatcherCtor: typeof Dispatcher
  export default DispatcherCtor
}

declare module 'undici/lib/api/index.js' {
  import type { Dispatcher } from 'undici'
  const api: Pick<Dispatcher, 'connect' | 'pipeline' | 'request' | 'stream' | 'upgrade'>
  export default api
}
