import { ROAN_SESSION_ADDRESS_PREFIX } from '../../../../shared/agent-session/identity/roan-session-address-prefix'

/** Format bare ids as session addresses (NULL stays NULL); never strip addresses and risk matching handles or Runs. */
export function roanSessionAddressSql(roanSessionIdSql: string): string {
  return `('${ROAN_SESSION_ADDRESS_PREFIX}' || ${roanSessionIdSql})`
}

/** The bare id a session address names, NULL for anything else; comparing ids lets the id index serve. */
export function roanSessionIdOfAddressSql(addressSql: string): string {
  return `(CASE WHEN substr(${addressSql}, 1, ${ROAN_SESSION_ADDRESS_PREFIX.length}) = '${ROAN_SESSION_ADDRESS_PREFIX}'
    THEN substr(${addressSql}, ${ROAN_SESSION_ADDRESS_PREFIX.length + 1}) END)`
}
