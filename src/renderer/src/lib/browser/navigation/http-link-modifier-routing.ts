/** Shift traditionally forces system browser; the inversion setting instead chooses the other destination when system is already default. */
export function resolveModifierRouting(
  modifierHeld: boolean,
  openLinksInApp: boolean,
  modifierInverts: boolean
): { wantsRoan: boolean; wantsSystemBrowser: boolean } {
  if (!modifierHeld) {
    return { wantsRoan: false, wantsSystemBrowser: false }
  }
  if (!modifierInverts) {
    return { wantsRoan: false, wantsSystemBrowser: true }
  }
  return { wantsRoan: !openLinksInApp, wantsSystemBrowser: openLinksInApp }
}
