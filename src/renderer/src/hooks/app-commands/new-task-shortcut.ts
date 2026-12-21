import { keybindingMatchesAction } from '../../../../shared/keybindings/matching'
import {
  textInputOwnsComposition,
  type TextShortcutInput
} from '../../../../shared/keybindings/text-input-shortcut-policy'
import type {
  KeybindingMatchOptions,
  KeybindingOverrides
} from '../../../../shared/keybindings/types'
import { INPUT_PROXY_SELECTOR, isEditableTarget } from '../../lib/text-input/focus/editable-target'
import { isWebClientLocation } from '../../app-shell/platform/web-client-location'

const INPUT_OWNER = [
  INPUT_PROXY_SELECTOR,
  '.xterm',
  '.monaco-editor',
  '.cm-editor',
  '.rich-markdown-editor',
  '[role="textbox"]',
  '[role="combobox"]',
  '[contenteditable="plaintext-only"]',
  '[data-native-chat-prompt-editor]',
  '[data-shortcut-recorder-active]'
].join(', ')

export function matchesNewTaskShortcut(
  input: TextShortcutInput & { target: EventTarget | null; defaultPrevented: boolean },
  platform: NodeJS.Platform,
  keybindings: KeybindingOverrides | undefined,
  options: KeybindingMatchOptions
): boolean {
  if (
    input.defaultPrevented ||
    options.context !== 'app' ||
    textInputOwnsComposition(input) ||
    !keybindingMatchesAction('roan.newTask', input, platform, keybindings, options) ||
    isWebClientLocation()
  ) {
    return false
  }
  const target = input.target
  return !isEditableTarget(target) && !(target instanceof Element && target.closest(INPUT_OWNER))
}
