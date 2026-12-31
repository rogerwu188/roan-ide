import { EventEmitter } from 'node:events'

export const controllerAccount = new EventEmitter()
let changes = 0

export function controllerAccountChanging(): boolean {
  return changes > 0
}

export function beginControllerAccountChange(): () => void {
  changes++
  controllerAccount.emit('reset')
  return () => {
    changes--
    if (!changes) {
      controllerAccount.emit('ready')
    }
  }
}
