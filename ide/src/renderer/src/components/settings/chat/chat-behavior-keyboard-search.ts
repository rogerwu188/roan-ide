import { translate } from '@/i18n/i18n'
import { getNativeChatSendShortcutLabel } from '@/lib/keyboard/native-chat-send-shortcut-label'
import { searchKeywords } from '../search/settings-search-keywords'

export function getChatBehaviorKeyboardEntries() {
  return {
    sendShortcut: {
      targetSectionId: 'chat-send-shortcut',
      title: translate('components.settings.nativeChat.sendShortcutTitle', 'Send messages with'),
      description: translate(
        'components.settings.nativeChat.sendShortcutCopy',
        'Choose {{shortcut}} or {{shiftShortcut}} to add new lines with Enter.',
        {
          shortcut: getNativeChatSendShortcutLabel('mod-enter'),
          shiftShortcut: getNativeChatSendShortcutLabel('shift-enter')
        }
      ),
      keywords: searchKeywords([
        {
          key: 'components.settings.nativeChat.sendShortcutSearchNewLine',
          fallback: 'new line',
          aliases: ['newline', 'enter', 'return', 'cmd+enter', 'ctrl+enter', 'shift+enter']
        },
        {
          key: 'components.settings.nativeChat.sendShortcutSearchShortcut',
          fallback: 'keyboard shortcut'
        }
      ])
    },
    escapeToStop: {
      targetSectionId: 'chat-escape-to-stop',
      title: translate('components.settings.nativeChat.escapeToStopTitle', 'Stop with Esc'),
      description: translate(
        'components.settings.nativeChat.escapeToStopCopy',
        'How many times to press Esc in the message box to stop the agent. The Stop button always takes one click.'
      ),
      keywords: searchKeywords([
        {
          key: 'components.settings.nativeChat.escapeToStopSearchEscape',
          fallback: 'escape',
          aliases: ['esc']
        },
        {
          key: 'components.settings.nativeChat.escapeToStopSearchStop',
          fallback: 'stop',
          aliases: ['interrupt', 'cancel']
        },
        {
          key: 'components.settings.nativeChat.escapeToStopSearchTwice',
          fallback: 'press twice',
          aliases: ['double', 'confirm']
        },
        {
          key: 'components.settings.nativeChat.escapeToStopSearchNothing',
          fallback: 'do nothing',
          aliases: ['disable', 'ignore']
        }
      ])
    }
  }
}
