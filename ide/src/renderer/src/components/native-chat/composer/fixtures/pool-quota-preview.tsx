import { useEffect, useSyncExternalStore } from 'react'
import { defineFixture } from '../../../../component-fixtures/component-fixture'
import { setRendererUiLanguage } from '@/i18n/i18n'
import {
  installQuotaPreview,
  clearQuotaPreview,
  checkPreviewDetails
} from '../../../roan/fixtures/member-quota-preview'
import { QuotaResendContext } from '../../../roan/PoolQuota'
import { agentSessionFailureFact } from '../../../../../../shared/agent-session/failures/agent-session-failure'
import { agentSessionFailureWords } from '../../../../../../shared/agent-session/failures/agent-session-failure-words'
import { agentJournalSubmissionKey } from '../../../../../../shared/agent-session/journal/agent-session-journal-item-key'
import { structuredAgentSessionDraftScopeKey } from '../../drafts/native-chat-draft-scope'
import {
  readNativeChatComposerDraft,
  updateNativeChatComposerDraft,
  subscribeToNativeChatComposerDraft
} from '../../drafts/native-chat-composer-draft-store'
import { rememberPoolDraft, useLiveQuotaReturn } from '../../host-access/use-live-quota-return'
import { nativeChatAppearanceStyle } from '../../appearance/native-chat-appearance-style'
import { MessageRow } from '../../messages/rows/NativeChatMessageRow'
import { NativeChatComposerField } from '../editor/NativeChatComposerField'
import { NativeChatComposerWorkspace } from '../controls/NativeChatComposerWorkspace'

const noop = () => {}
const ime = { isComposing: () => false, ownsKeyDown: () => false, reset: noop, setComposing: noop }
const session = 'quota-preview'
const scope = structuredAgentSessionDraftScopeKey(session)
const prompt = '再补一份英文版。'
const detail = '额度已用完。总额度 $50.00（官方计价），请联系管理员增加额度。'
const rejection = agentSessionFailureFact('providerRejected', {
  memberQuota: true,
  detail: { text: detail, audience: 'person' },
  startFinal: true,
  neverReachedAgent: true
})
const id = agentJournalSubmissionKey('sample')
const user = {
  kind: 'message' as const,
  role: 'user' as const,
  blocks: [{ type: 'text' as const, text: prompt }]
}
const row = { kind: 'status' as const, ...agentSessionFailureWords(rejection, { surface: 'row' }) }

function Preview({ width, refused }: { width: number; refused: boolean }) {
  useEffect(() => clearQuotaPreview, [])
  const resend = useLiveQuotaReturn(
    session,
    'claude',
    true,
    refused
      ? [
          { itemId: id, sequence: 1, revision: 0, observedAt: 1, body: user },
          { itemId: 'quota', sequence: 2, revision: 0, observedAt: 2, body: row }
        ]
      : [],
    refused
      ? [
          {
            clientMessageId: 'sample',
            fence: 1,
            payloadFingerprint: 'preview',
            dispatchState: 'rejected',
            submittedAt: 1,
            resolvedAt: 2,
            providerItemId: null,
            reason: detail,
            rejection
          }
        ]
      : []
  )
  const draft = useSyncExternalStore(
    (listener) => subscribeToNativeChatComposerDraft(scope, listener),
    () => readNativeChatComposerDraft(scope)
  )
  return (
    <div
      data-native-chat-root=""
      className="native-chat-appearance flex flex-col bg-chat-canvas text-chat-foreground"
      style={{ ...nativeChatAppearanceStyle({}), width, minHeight: 560 }}
    >
      <div className="flex justify-between border-b px-5 py-3 text-sm">
        <strong>退款流程说明</strong>
        <span className="text-muted-foreground">客服资料</span>
      </div>
      <div className="mx-auto flex w-full max-w-3xl flex-1 flex-col gap-5 px-4 py-6">
        <MessageRow
          message={{
            id: 'request',
            role: 'user',
            timestamp: null,
            source: 'transcript',
            blocks: [{ type: 'text', text: '把退款流程整理成一页说明，写进「退款说明.md」。' }]
          }}
          expandSignal={false}
          onScrollMessageToTop={noop}
        />
        <MessageRow
          message={{
            id: 'answer',
            role: 'assistant',
            timestamp: null,
            source: 'transcript',
            blocks: [
              { type: 'text', text: '已写好，分成申请、审核、到账三步，保存在「退款说明.md」。' }
            ]
          }}
          expandSignal={false}
          onScrollMessageToTop={noop}
        />
        {refused && (
          <>
            <MessageRow
              message={{
                id,
                role: 'user',
                timestamp: null,
                source: 'transcript',
                blocks: user.blocks
              }}
              expandSignal={false}
              onScrollMessageToTop={noop}
            />
            <MessageRow
              message={{
                id: 'quota',
                role: 'system',
                timestamp: null,
                source: 'transcript',
                blocks: [{ type: 'text', text: row.text, failure: row.failure, tone: 'error' }]
              }}
              expandSignal={false}
              onScrollMessageToTop={noop}
            />
          </>
        )}
      </div>
      <div className="mx-auto w-full max-w-3xl">
        <QuotaResendContext.Provider value={resend}>
          <NativeChatComposerField
            draftScopeKey={scope}
            textareaRef={{ current: null }}
            draft={draft.text}
            disabled={false}
            hasPty
            canSend
            agent="claude"
            autocomplete={{ mode: 'none' }}
            mentionFiles={{ files: [], loading: false, failed: false }}
            activeSuggestion={0}
            notices={[]}
            imageAttachments={[]}
            sendButtonDisabled={!draft.text}
            isWorking={false}
            hasDraft={!!draft.text}
            attachDisabled={false}
            dictationDisabled={false}
            isDictating={false}
            isDictationHoldMode={false}
            imeEnterGesture={ime}
            onDraftChange={noop}
            onTextareaSelect={noop}
            onKeyDown={noop}
            onImeSettled={noop}
            onPaste={noop}
            pickerListboxId="quota-picker"
            onChoosePickerItem={noop}
            onRetrySkills={noop}
            onChooseMentionFile={noop}
            onRemoveImageAttachment={noop}
            onAttach={noop}
            onDictationToggle={noop}
            onDictationHoldStart={noop}
            onDictationHoldEnd={noop}
            onSend={noop}
            sessionOptionsSurface={null}
            sessionOptionsSnapshot={[]}
            workspaceFooter={
              <NativeChatComposerWorkspace
                terminalTabId="sample"
                agent="claude"
                structuredTransport={{ runtimeEnvironmentId: null }}
              />
            }
          />
        </QuotaResendContext.Provider>
      </div>
    </div>
  )
}

export function poolQuotaScene(width: number, refused: boolean, option?: 'details' | 'low') {
  return defineFixture({
    setup() {
      installQuotaPreview(refused ? 'exhausted' : option === 'low' ? 'low' : 'ok')
      updateNativeChatComposerDraft(scope, { text: prompt }, 'immediate')
      if (refused) {
        rememberPoolDraft(session, 'claude', 'sample')
        updateNativeChatComposerDraft(scope, { text: '' }, 'immediate')
      }
    },
    render: () => <Preview width={width} refused={refused} />,
    interact: async (frame) => {
      await setRendererUiLanguage('zh')
      await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)))
      if (
        !frame.innerText.includes(
          refused ? '剩余 $0.00' : option === 'low' ? '剩余 $5.00' : '剩余 $18.58'
        )
      ) {
        throw new Error('Missing balance')
      }
      if (option === 'details') {
        frame.querySelector<HTMLElement>('[data-member-quota]')?.click()
        await checkPreviewDetails()
      }
      if (refused && !frame.innerText.includes('重新发送')) {
        throw new Error('Missing resend action')
      }
    }
  })
}
