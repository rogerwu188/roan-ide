import { isWithinAddProjectMenu } from '@/components/sidebar/project-admission/menu/add-project-menu-dom'
import { isWithinComboboxRoot } from '../type-ahead/use-type-ahead-combobox'

export function isInsideProjectControl(target: EventTarget | null): boolean {
  return (
    isWithinComboboxRoot(target, 'data-project-combobox-root') || isWithinAddProjectMenu(target)
  )
}

export function preventInsideControlDismiss(event: {
  target: EventTarget | null
  preventDefault: () => void
}): void {
  if (isInsideProjectControl(event.target)) {
    event.preventDefault()
  }
}
