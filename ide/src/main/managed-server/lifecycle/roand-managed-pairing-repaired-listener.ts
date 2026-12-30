let listener: (environmentId: string) => void | Promise<void> = () => {}

export function setManagedRoandPairingRepairedListener(
  next: (environmentId: string) => void | Promise<void>
): void {
  listener = next
}

export function notifyManagedRoandPairingRepaired(environmentId: string): void | Promise<void> {
  return listener(environmentId)
}
