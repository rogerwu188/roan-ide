import { expect, it } from 'vitest'
import { readNativeChatApprovalChange } from './native-chat-approval-change'

it('only abbreviates an unambiguous single-file edit before approval', () => {
  const edit = 'update src/book.ts\n@@ -1,1 +1,1 @@\n-const a = 2\n+const a = 4'
  expect(readNativeChatApprovalChange(edit)).toMatchObject({
    path: 'src/book.ts',
    added: 1,
    removed: 1
  })
  expect(readNativeChatApprovalChange(`${edit}\n${edit}`)).toBeNull()
  expect(readNativeChatApprovalChange(edit.replace('update', 'delete'))).toBeNull()
})
