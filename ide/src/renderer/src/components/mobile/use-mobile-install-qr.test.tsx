// @vitest-environment happy-dom
import { act, renderHook, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { useMobileInstallQr } from './use-mobile-install-qr'
import { getInstallCopy, type InstallCopy } from './mobile-platform-copy'
import type { MobilePageStage } from './mobile-page-stage'
import type { Translate } from '@/i18n/use-translate'
import type { VerifiedRoanMobileRelease } from '../../../../shared/mobile-app/roan-mobile-app-distribution'

const { toDataURLMock } = vi.hoisted(() => ({ toDataURLMock: vi.fn() }))
vi.mock('qrcode/lib/browser', () => ({ default: { toDataURL: toDataURLMock } }))

const fallbackTranslate: Translate = (_key, fallback) => fallback

const verifiedAndroid: VerifiedRoanMobileRelease = {
  platform: 'android',
  kind: 'direct-apk',
  url: 'https://ide.roan.example.com/downloads/roan-ide-mobile-0.2.0.apk',
  publisher: 'ROAN',
  verifiedAt: '2026-01-15T00:00:00.000Z'
}

const unavailableAndroid = getInstallCopy('android', fallbackTranslate)
const availableAndroid = getInstallCopy('android', fallbackTranslate, [verifiedAndroid])

beforeEach(() => {
  toDataURLMock.mockReset()
})

describe('useMobileInstallQr', () => {
  it('never renders or loads the QR renderer while a platform is unavailable', async () => {
    const { result } = renderHook(() => useMobileInstallQr('flow', unavailableAndroid))
    await act(async () => {
      await Promise.resolve()
    })
    expect(toDataURLMock).not.toHaveBeenCalled()
    expect(result.current).toBeNull()
  })

  it('renders the QR only for the verified install URL from the trusted source', async () => {
    toDataURLMock.mockResolvedValue('data:image/png;base64,install-qr')
    const { result } = renderHook(() => useMobileInstallQr('flow', availableAndroid))
    await waitFor(() => expect(result.current).toBe('data:image/png;base64,install-qr'))
    expect(toDataURLMock).toHaveBeenCalledTimes(1)
    expect(toDataURLMock).toHaveBeenCalledWith(verifiedAndroid.url, {
      errorCorrectionLevel: 'M',
      margin: 2,
      width: 232
    })
  })

  it('recovers when the copy becomes available and clears when the stage leaves the flow', async () => {
    toDataURLMock.mockResolvedValue('data:image/png;base64,install-qr')
    const { result, rerender } = renderHook(
      ({ stage, copy }: { stage: MobilePageStage | null; copy: InstallCopy }) =>
        useMobileInstallQr(stage, copy),
      { initialProps: { stage: 'flow' as MobilePageStage, copy: unavailableAndroid } }
    )
    await act(async () => {
      await Promise.resolve()
    })
    expect(toDataURLMock).not.toHaveBeenCalled()

    rerender({ stage: 'flow', copy: availableAndroid })
    await waitFor(() => expect(result.current).toBe('data:image/png;base64,install-qr'))

    rerender({ stage: 'intro', copy: availableAndroid })
    await waitFor(() => expect(result.current).toBeNull())
    rerender({ stage: 'paired', copy: availableAndroid })
    expect(result.current).toBeNull()
    expect(toDataURLMock).toHaveBeenCalledTimes(1)
  })

  it('keeps the QR empty when the renderer fails', async () => {
    toDataURLMock.mockRejectedValue(new Error('render failed'))
    const { result } = renderHook(() => useMobileInstallQr('flow', availableAndroid))
    await waitFor(() => expect(toDataURLMock).toHaveBeenCalledTimes(1))
    await act(async () => {
      await Promise.resolve()
    })
    expect(result.current).toBeNull()
  })
})
