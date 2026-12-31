import { expect, it, vi } from 'vitest'
import { DesktopPushService } from './desktop-push-service'
import { resolvePushGatewayOrigin } from './push-gateway-origin'

it('does not access pairing credentials or register a gateway on desktop or daemon startup', () => {
  const getE2EEKeypair = vi.fn()
  for (const packaged of [true, false]) {
    const gatewayUrl = resolvePushGatewayOrigin(
      { ROAN_PUSH_GATEWAY_URL: 'https://example.test' },
      packaged
    )
    expect(gatewayUrl).toBe('')
    const service = DesktopPushService.create({
      gatewayUrl,
      runtime: {} as never,
      runtimeRpc: { getE2EEKeypair } as never
    })
    expect(service).toBeNull()
  }
  expect(getE2EEKeypair).not.toHaveBeenCalled()
})
