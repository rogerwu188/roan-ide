export const ROAND_PAIRING_REPAIR_FAILED_CODE = 'roand_pairing_repair_failed'

export class RoandManagedPairingRepairFailedError extends Error {
  readonly code = ROAND_PAIRING_REPAIR_FAILED_CODE
  constructor(reason: string) {
    super(
      `${ROAND_PAIRING_REPAIR_FAILED_CODE}: the ROAN IDE server on this host no longer accepts this ` +
        `computer, and ROAN IDE couldn't pair with it again over SSH: ${reason}. Nothing on the host ` +
        `was stopped; its terminals can't be verified until ROAN IDE pairs again. Connect again to retry.`
    )
    this.name = 'RoandManagedPairingRepairFailedError'
  }
}
