export type RoandTunnelTransport = 'tcp_forward' | 'stdio_bridge'

const transports = new Map<string, RoandTunnelTransport>()

export function rememberRoandTunnelTransport(
  targetId: string,
  transport: RoandTunnelTransport
): void {
  transports.set(targetId, transport)
}

export function knownRoandTunnelTransport(targetId: string): RoandTunnelTransport | null {
  return transports.get(targetId) ?? null
}
