import { expect, it, vi } from 'vitest'
import { composeMarkupDataUrl } from './markup-screenshot-compose'

it('releases both canvases if drawing the downscaled preview fails', async () => {
  const canvases: { width: number; height: number }[] = []
  const drawImage = vi
    .fn()
    .mockImplementationOnce(() => {})
    .mockImplementationOnce(() => {
      throw new Error('preview failed')
    })
  vi.stubGlobal('Image', class {})
  vi.stubGlobal('document', {
    createElement: () => {
      const canvas = {
        width: 0,
        height: 0,
        getContext: () => ({ drawImage }),
        toBlob: (callback: BlobCallback) => callback(null),
        toDataURL: () => 'data:image/png;base64,AAAA'
      }
      canvases.push(canvas)
      return canvas
    }
  })
  try {
    await expect(
      composeMarkupDataUrl({
        image: new Image(),
        displayCssWidth: 200,
        displayCssHeight: 100,
        outputScale: 1,
        shapes: [],
        maxBytes: 1,
        maxPixels: 20000
      })
    ).rejects.toThrow('preview failed')
    expect(canvases).toHaveLength(2)
    for (const canvas of canvases) {
      expect([canvas.width, canvas.height]).toEqual([0, 0])
    }
  } finally {
    vi.unstubAllGlobals()
  }
})
