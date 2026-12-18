import {
  renderPluginEventPayloadMembers,
  renderPluginHostMethodMembers
} from '../authoring/plugin-host-typings'

/** Markers around the generated region of resources/plugins/declarative/roan.d.ts. */
export const ROAN_HOST_TYPINGS_BEGIN = '  // <generated: host methods, from plugin-host-api.ts>'
export const ROAN_HOST_TYPINGS_END = '  // </generated>'

/** The panel's host methods as `HostMethods`, from the same generator as `.roan/types/roan-host`. */
export function renderRoanHostTypings(): string {
  return [
    ROAN_HOST_TYPINGS_BEGIN,
    '  export type HostMethods = {',
    `${renderPluginHostMethodMembers('    ', { surface: 'panel', compact: true }).trimEnd()}`,
    '  }',
    '  /** Workspace and agent events `on(event)` delivers, with the read capability of their domain. */',
    '  export type PluginEvents = {',
    `${renderPluginEventPayloadMembers('    ').trimEnd()}`,
    '  }',
    ROAN_HOST_TYPINGS_END
  ].join('\n')
}

/** `file` with its generated region replaced; throws when the markers are missing. */
export function spliceRoanHostTypings(file: string): string {
  const begin = file.indexOf(ROAN_HOST_TYPINGS_BEGIN)
  const end = file.indexOf(ROAN_HOST_TYPINGS_END, begin)
  if (begin === -1 || end === -1) {
    throw new Error('roan.d.ts lacks the generated host-method markers')
  }
  return (
    file.slice(0, begin) + renderRoanHostTypings() + file.slice(end + ROAN_HOST_TYPINGS_END.length)
  )
}
