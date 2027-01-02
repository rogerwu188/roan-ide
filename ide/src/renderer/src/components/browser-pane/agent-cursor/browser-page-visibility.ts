/** Whether a person could see the page right now; hidden pages take the cursor without waiting. */
export function isOnScreen(page: HTMLElement, rect: DOMRect): boolean {
  return (
    document.visibilityState === 'visible' &&
    rect.width > 0 &&
    rect.height > 0 &&
    rect.right > 0 &&
    rect.bottom > 0 &&
    rect.left < window.innerWidth &&
    rect.top < window.innerHeight &&
    page.checkVisibility({ opacityProperty: true, visibilityProperty: true })
  )
}
