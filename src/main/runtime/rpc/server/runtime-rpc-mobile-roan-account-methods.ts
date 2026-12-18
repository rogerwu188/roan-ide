/** The host's own ROAN IDE account sign-in, which a phone runs on the host it names; spread into the
 *  execution-host routes. Signing in/out needs the same power as running commands on the host. */
export const MOBILE_ROAN_ACCOUNT_RPC_METHODS = [
  'roanAccount.selectOrg',
  'roanAccount.signIn.cancel',
  'roanAccount.signIn.complete',
  'roanAccount.signIn.start',
  'roanAccount.signIn.wait',
  'roanAccount.signOut',
  'roanAccount.status',
  'roanAccount.subscribe',
  'roanAccount.unsubscribe'
] as const
