import type { Editor } from '@tiptap/core'
import { NodeSelection } from '@tiptap/pm/state'

/** Copy the complete GFM table, leaving the selection and undo history alone. */
export function serializeCurrentTable(editor: Editor): string | null {
  const { selection } = editor.state
  const { $from } = selection
  let node = selection instanceof NodeSelection ? selection.node : $from.nodeAfter
  for (let depth = $from.depth; depth > 0 && node?.type.name !== 'table'; depth--) {
    node = $from.node(depth)
  }
  if (node?.type.name !== 'table' || !editor.markdown) {
    return null
  }
  return editor.markdown.serialize({ type: 'doc', content: [node.toJSON()] }).trim()
}
