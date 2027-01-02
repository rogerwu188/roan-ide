import { expect, it } from 'vitest'
import { nativeChatEnterAction, nativeChatSendShortcut } from './native-chat-send-shortcut'

it('keeps alternate delivery distinct from new lines and steering the queue on either platform', () => {
  const enter = { key: 'Enter', metaKey: false, ctrlKey: false, altKey: false, shiftKey: false }
  expect(nativeChatSendShortcut({ nativeChatSendShortcut: 'unknown' })).toBe('enter')
  for (const mac of [true, false]) {
    const mod = { ...enter, metaKey: mac, ctrlKey: !mac }
    for (const mode of ['shift-enter', 'mod-enter', 'enter'] as const) {
      expect(nativeChatEnterAction(enter, mode, mac)).toBe(mode === 'enter' ? 'send' : 'newline')
      expect(nativeChatEnterAction({ ...enter, altKey: true }, mode, mac)).toBe('newline')
      expect(nativeChatEnterAction({ ...enter, shiftKey: true }, mode, mac)).toBe(
        mode === 'shift-enter' ? 'send' : 'newline'
      )
      expect(nativeChatEnterAction(mod, mode, mac)).toBe(
        mode === 'mod-enter' ? 'send' : 'alternate'
      )
      expect(nativeChatEnterAction({ ...mod, altKey: true }, mode, mac)).toBe('alternate')
      expect(nativeChatEnterAction({ ...mod, shiftKey: true }, mode, mac)).toBe('steer-head')
    }
  }
})
