import { roanConnectorVisible as offersIntegration } from '../../../shared/bots/roan-connector-visibility'

export { offersIntegration }

/** A template must be usable both from the dialog and from command search. */
export function offersBotTemplate(template: { connectors: readonly string[] }): boolean {
  return template.connectors.every(offersIntegration)
}
