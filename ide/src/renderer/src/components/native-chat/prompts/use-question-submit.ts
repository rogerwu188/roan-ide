import { useLayoutEffect, useRef, useState } from 'react'
import type { AskAnswerSelection } from '../../../../../shared/native-chat/input/questions/native-chat-ask-answer'
import type { NativeChatQuestionCardProps } from './NativeChatQuestionCardParts'
export function useQuestionSubmit(
  blocked: boolean,
  waitsOnFiles: boolean,
  canSkip: boolean,
  onAnswer: NativeChatQuestionCardProps['onAnswer']
) {
  const latchRef = useRef(false)
  const blockedRef = useRef(blocked)
  const [attempt, setAttempt] = useState(0)
  useLayoutEffect(() => {
    latchRef.current = false
  }, [attempt])
  useLayoutEffect(() => {
    blockedRef.current = blocked || waitsOnFiles
  }, [blocked, waitsOnFiles])
  return (
    resolved: AskAnswerSelection[],
    acceptsEmpty: (i: number) => boolean,
    goTo: (i: number) => void
  ) => {
    if (latchRef.current || blockedRef.current) {
      return
    }
    const answeredSteps = resolved.map(
      (s, i) => s.indices.length > 0 || !!s.other || !!s.attachments?.length || acceptsEmpty(i)
    )
    // With nothing to dismiss, or a caller that needs every answer, only a whole answer goes, from
    // any path (pick, Enter, Submit): an empty step is shown instead.
    const firstEmpty = canSkip ? -1 : answeredSteps.indexOf(false)
    if (firstEmpty !== -1) {
      goTo(firstEmpty)
    } else if (answeredSteps.some(Boolean)) {
      latchRef.current = true
      // Queued before onAnswer, so even a throwing send commits and releases the latch.
      setAttempt((value) => value + 1)
      onAnswer(resolved)
    }
  }
}
