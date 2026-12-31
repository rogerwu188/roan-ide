// Apply the same rules to directory slugs, saved connections and setup requests.
// Ignore case and common separators in aliases, but leave unrelated services alone.
export function roanConnectorVisible(id: string): boolean {
  const key = id.trim().toLowerCase()
  const slug = key.replace(/[-_\s]/g, '')
  return !(
    /^(?:slack(?:bot)?|discord(?:bot)?|gmail|gdrive|gsheets|gdocs|gcal)(?:$|[-_\s])/.test(key) ||
    /^(?:slack(?:bot)?|discord(?:bot)?|gmail|gdrive|gsheets|gdocs|gcal)$/.test(slug) ||
    slug.startsWith('google') ||
    slug.startsWith('youtube')
  )
}
