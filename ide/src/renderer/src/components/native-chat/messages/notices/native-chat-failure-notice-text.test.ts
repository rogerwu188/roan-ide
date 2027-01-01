import { expect, it, vi } from 'vitest'
import { setRendererUiLanguage, translate } from '@/i18n/i18n'
import { agentSessionFailureFact } from '../../../../../../shared/agent-session/failures/agent-session-failure'
import { nativeChatFailureNoticeText } from './native-chat-failure-notice-text'

vi.mock('../../pane/ownership/use-structured-agent-session-host-label', () => ({}))

it('translates a stored Claude exit notice when the reader switches language and preserves custom advice', async () => {
  const text =
    'Claude stopped while this response was in progress. You can continue in this conversation.'
  const notice = {
    text,
    failure: agentSessionFailureFact('providerExited', {
      detail: { text: '(code 0)', audience: 'log' }
    }),
    agentName: 'Claude',
    hostLabel: null,
    remoteHost: false,
    t: translate
  }
  try {
    for (const [locale, phrase] of [
      ['zh', '继续'],
      ['ko', '계속'],
      ['es', 'continuar'],
      ['ja', '続ける'],
      ['en', text]
    ] as const) {
      await setRendererUiLanguage(locale)
      const result = nativeChatFailureNoticeText(notice)
      expect(result).toContain(phrase)
      expect(result).toContain('Claude')
      expect(result).not.toMatch(/[—–]/)
      const custom = `${text} Check the log.`
      expect(nativeChatFailureNoticeText({ ...notice, text: custom })).toBe(custom)
    }
  } finally {
    await setRendererUiLanguage('en')
  }
})
