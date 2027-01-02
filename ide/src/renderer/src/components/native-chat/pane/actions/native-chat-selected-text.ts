import {
  nativeChatSelectionText,
  shadowTreeSelection
} from '../../../../../../shared/native-chat/input/quotes/native-chat-quote-selection'
export function getNativeChatSelectedText(root: HTMLElement | null): string {
  const selection = window.getSelection()
  const shadow = selection ? shadowTreeSelection(selection) : null
  if (root && shadow) {
    return root.contains(shadow.host) ? selection!.toString() : ''
  }
  if (!root || !selection || selection.isCollapsed) {
    return ''
  }
  const anchor = selection.anchorNode
  const focus = selection.focusNode
  if (!nodeBelongsToRoot(anchor, root) || !nodeBelongsToRoot(focus, root)) {
    return ''
  }
  return nativeChatSelectionText(selection, root)
}

function nodeBelongsToRoot(node: Node | null, root: HTMLElement): boolean {
  return node !== null && root.contains(node)
}
