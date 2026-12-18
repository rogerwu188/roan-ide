/** JSX element factory for the guest `roan` module. Elements are plain data until rendered. */

export const ROAN_ELEMENT = Symbol.for('roan.declarative.element')
export const Fragment = Symbol.for('roan.declarative.fragment')

export type RoanProps = Record<string, unknown>
/** Loosely typed on purpose: author-facing prop types live in the published `roan` typings. */
export type RoanComponent = (props: RoanProps) => unknown
export type RoanElementType = string | typeof Fragment | RoanComponent

export type RoanElement = {
  readonly $$typeof: typeof ROAN_ELEMENT
  readonly type: RoanElementType
  readonly props: RoanProps
  readonly key: string | undefined
}

export function isRoanElement(value: unknown): value is RoanElement {
  return (
    typeof value === 'object' &&
    value !== null &&
    '$$typeof' in value &&
    value.$$typeof === ROAN_ELEMENT
  )
}

function createElement(type: RoanElementType, props: RoanProps, key: unknown): RoanElement {
  return Object.freeze({
    $$typeof: ROAN_ELEMENT,
    type,
    props,
    key: key === undefined || key === null ? undefined : String(key)
  })
}

/** Automatic runtime (`jsx`/`jsxs`/`jsxDEV`): children arrive inside `props`. */
export function jsx(type: RoanElementType, props: RoanProps | null, key?: unknown): RoanElement {
  const { key: propKey, ...rest } = props ?? {}
  return createElement(type, rest, key ?? propKey)
}

/** Classic runtime (`h`, `jsxFactory`): children arrive as trailing arguments. */
export function h(
  type: RoanElementType,
  props: RoanProps | null,
  ...children: unknown[]
): RoanElement {
  const { key, ...rest } = props ?? {}
  if (children.length > 0) {
    rest.children = children.length === 1 ? children[0] : children
  }
  return createElement(type, rest, key)
}
