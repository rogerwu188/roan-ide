// No `node:module` import here: `roan plugin test` loads this on Node 20.6, which has no registerHooks.

export const isRoanSpecifier = (specifier: string): boolean =>
  specifier === 'roan' || specifier.startsWith('roan/')

/** Why a worker cannot import `roan` at run time; `roan plugin test` says the same. */
export function pluginWorkerRoanImportMessage(specifier: string): string {
  return `cannot import "${specifier}" at run time: it only provides types. Write \`import type { RoanWorkerApi } from 'roan/worker'\` and use the \`roan\` object passed to activate(roan).`
}
