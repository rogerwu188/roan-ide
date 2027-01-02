// @vitest-environment happy-dom
import { cleanup, fireEvent, render } from '@testing-library/react'
import { afterEach, expect, it } from 'vitest'
import { ConversationList } from './ConversationList'
import { changeMark, markKey, useMarks } from './dispositions'

const key = markKey('completion-test')
const row = { id: 'chat', title: 'Review the draft', updated: 100, open: () => {} }

afterEach(() => {
  cleanup()
  localStorage.removeItem(key)
})

// Vitest compiles the imported hook with the renderer's REACT_COMPILER_OPTIONS.
function Conversations() {
  const marks = useMarks(key)
  return (
    <ConversationList
      rows={[row]}
      marks={marks}
      change={({ id, updated }, wake) =>
        changeMark(key, id, wake === undefined ? undefined : { updated, wake })
      }
      refresh={() => {}}
      busy={false}
      failed={false}
    />
  )
}

it('shows a completed conversation without remounting the compiled marks hook', () => {
  const view = render(<Conversations />)
  fireEvent.click(view.getByRole('button', { name: 'Mark as complete' }))
  fireEvent.click(view.getByRole('button', { name: 'Completed' }))
  expect(view.queryByText(row.title)).not.toBeNull()
})
