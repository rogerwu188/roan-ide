/** Managed launches alone enable idle exit and name the activation fence that keeps updates/rollbacks alive.
 * Dependency-free so the roand launcher can read it. */
export const ROAND_MANAGED_ACTIVATION_ROOT_ENV = 'ROAN_ROAND_MANAGED_ACTIVATION_ROOT'

/** Host login env naming a machine's own managed-server data on a shared home; clones copy /etc/machine-id. */
export const ROAN_MACHINE_NAME_ENV = 'ROAN_MACHINE_NAME'
