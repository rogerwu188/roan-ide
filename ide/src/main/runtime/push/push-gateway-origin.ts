/** Completion alerts stay on the desktop. Neither desktop nor daemon uses a push gateway. */
export function resolvePushGatewayOrigin(_env: NodeJS.ProcessEnv, _packaged: boolean): string {
  return ''
}
