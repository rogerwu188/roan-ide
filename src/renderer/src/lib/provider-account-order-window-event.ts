import { hostWindowEvent } from './host-window-event'

const accountOrderChanged = hostWindowEvent('roan:provider-account-order-changed')

export const emitProviderAccountOrderChanged = accountOrderChanged.emit
export const onProviderAccountOrderChanged = accountOrderChanged.on
