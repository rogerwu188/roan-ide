/** HTTPS roots serving the same repository/resolve/revision/file paths as Hugging Face. */
export function speechModelSources(
  canonical: string,
  configured = process.env.ROAN_SPEECH_MODEL_SOURCES
): string[] {
  const url = new URL(canonical)
  if (url.origin !== 'https://huggingface.co' || !configured?.trim()) {
    return [canonical]
  }
  const sources = new Set<string>()
  for (const entry of configured.split(',')) {
    const root = URL.parse(entry.trim())
    if (
      !root ||
      root.protocol !== 'https:' ||
      root.username ||
      root.password ||
      root.search ||
      root.hash
    ) {
      continue
    }
    root.pathname = root.pathname.replace(/\/$/, '') + url.pathname
    root.search = url.search
    sources.add(root.href)
  }
  return sources.size ? [...sources] : [canonical]
}
