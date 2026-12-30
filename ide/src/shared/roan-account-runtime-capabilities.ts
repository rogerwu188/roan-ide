// Host-advertised: roanAccount.* lets a client sign this host's ROAN IDE account in and out.
export const ROAN_ACCOUNT_SERVER_SIGN_IN_RUNTIME_CAPABILITY =
  'roan-account.server-sign-in.v1' as const

// Host-advertised: `roanAccount.signIn.start` takes `approveInBrowser`, so nothing is pasted back.
export const ROAN_ACCOUNT_APPROVE_IN_BROWSER_RUNTIME_CAPABILITY =
  'roan-account.server-sign-in.approve-in-browser.v1' as const
