import { NON_ASCII, composeQuickOpenText, lowerQuickOpenText } from './quick-open-unicode'
import {
  filenameContainsSeparatorVariant,
  filenamePrefixBonus,
  matchQuickOpenSeparatorAlternatives,
  pathEndBonus,
  separatorAlignedPrefixBonus
} from './quick-open-separator-match'
import {
  asciiIdentifierBoundaries,
  unicodeIdentifierBoundaries
} from './quick-open-identifier-boundaries'
const LITERAL_PATH_SCORE = Number.MIN_SAFE_INTEGER
export const QUICK_OPEN_EXACT_PATH_SCORE = LITERAL_PATH_SCORE + 1
const FILENAME_BONUS = 100
const SEPARATOR_PENALTY = 10
// A bare `./` keeps matching as typed.
const LEADING_DOT_SLASH = /^(?:\.\/)+(?!$)/

export type QuickOpenIndexedFile = {
  path: string
  lowerPath: string
  lowerFilename: string
  inputIndex: number
  /** Where camel-case words start in `lowerPath`; undefined when there are none. */
  boundaries: ReadonlySet<number> | undefined
}

export type QuickOpenQueryTerm = {
  text: string
  withoutSeparators: string | undefined
  /** What the characters after the first score in an unbroken match; undefined without a `/`. */
  insideScore: number | undefined
}
export type QuickOpenQuery = {
  terms: readonly QuickOpenQueryTerm[]
  literalPath: string | undefined
  exactPath: string | undefined
}

export function normalizeQuickOpenQuery(query: string): QuickOpenQuery {
  const path = query.trim().replace(/\\/g, '/')
  const lowerQuery = lowerQuickOpenText(path)
  const parts = lowerQuery.split(/\s+/)
  const terms = [...new Set(parts.map((term) => term.replace(LEADING_DOT_SLASH, '')))]
    .filter(Boolean)
    .sort()
    .map((text) => ({
      text,
      withoutSeparators:
        text.includes('-') || text.includes('_') ? text.replace(/[-_]/g, '') : undefined,
      insideScore: text.includes('/')
        ? -5 * (text.slice(0, -1).match(/[/.-]/g)?.length ?? 0)
        : undefined
    }))
  return {
    terms,
    literalPath:
      path.includes('/') && !path.endsWith('/') ? path.replace(LEADING_DOT_SLASH, '') : undefined,
    exactPath: parts.length > 1 ? lowerQuery.replace(LEADING_DOT_SLASH, '') : undefined
  }
}

export function scoreQuickOpenFile(
  { terms, literalPath, exactPath }: QuickOpenQuery,
  file: QuickOpenIndexedFile
): number | null {
  // Distinct files may have the same lowercased or NFC path. Break the tie before the result cap.
  if (literalPath === file.path) {
    return LITERAL_PATH_SCORE
  }
  if (exactPath === file.lowerPath) {
    return QUICK_OPEN_EXACT_PATH_SCORE
  }
  let score = 0
  for (const { text: term, withoutSeparators, insideScore } of terms) {
    const endBonus = pathEndBonus(term, file.lowerPath)
    const searchStart = endBonus && !term.endsWith('/') ? file.lowerPath.length - term.length : 0
    let termScore = fuzzyMatchIndexedFile(term, file, undefined, searchStart)
    if (termScore !== null) {
      const nestedScore =
        insideScore === undefined ? null : nestedTermScore(term, insideScore, file)
      termScore =
        (nestedScore ?? termScore - filenameBonus(term, withoutSeparators, file)) - endBonus
    } else if (withoutSeparators !== undefined) {
      let fallback = fuzzyMatchIndexedFile(term, file, withoutSeparators)
      // Only camel-case boundaries can make a later start succeed where the greedy scan failed.
      const boundaries = fallback === null ? file.boundaries : undefined
      if (boundaries) {
        const filenameStart = file.lowerPath.lastIndexOf('/', file.lowerPath.length - 2) + 1
        const parentStart = file.lowerPath.lastIndexOf('/', filenameStart - 2) + 1
        fallback =
          fuzzyMatchIndexedFile(term, file, withoutSeparators, filenameStart) ??
          fuzzyMatchIndexedFile(term, file, withoutSeparators, parentStart) ??
          (fuzzyMatchIndexedFile(withoutSeparators, file) === null
            ? null
            : matchQuickOpenSeparatorAlternatives(term, file.lowerPath, boundaries))
      }
      termScore = fallback === null ? null : fallback + SEPARATOR_PENALTY
    }
    if (termScore === null) {
      return null
    }
    score += termScore
  }
  return score
}

// Why: the greedy scan spends a `folder/file` term's letters on parent folders, so score it where the path really holds it.
function nestedTermScore(
  term: string,
  insideScore: number,
  { lowerPath, lowerFilename }: QuickOpenIndexedFile
): number | null {
  const isFolder = term.endsWith('/')
  const nestedAt = isFolder ? lowerPath.indexOf(term) : lowerPath.lastIndexOf(term)
  if (nestedAt === -1) {
    return null
  }
  let before = nestedAt === 0 ? '/' : lowerPath[nestedAt - 1]
  if (isFolder && before !== '/') {
    // `test/` names a whole folder before the end of `latest/`.
    before = lowerPath.includes(`/${term}`) ? '/' : lowerPath[lowerPath.lastIndexOf(term) - 1]
  }
  // As in the scan, a word start earns 5; a whole name earns 1 more, so `ui/` beats `source-control-ui/`.
  const startBonus = before === '/' ? 6 : before === '.' || before === '-' ? 5 : 0
  let prefixBonus = 0
  if (!isFolder) {
    // Only a term that reaches the last segment names the file; a folder path ends in `/`.
    const nextSlash = lowerPath.indexOf('/', nestedAt + term.length)
    if (nextSlash === -1 || nextSlash === lowerPath.length - 1) {
      const name = term.slice(term.lastIndexOf('/') + 1)
      prefixBonus = filenamePrefixBonus(lowerFilename, name, undefined)
    }
  }
  return insideScore - startBonus - FILENAME_BONUS - prefixBonus
}

function startsWord({ lowerPath, boundaries }: QuickOpenIndexedFile, at: number): boolean {
  return boundaries?.has(at) || !/^[\p{L}\p{N}]{2}/u.test(lowerPath.slice(at - 1, at + 1))
}

function matchesCompactPathTerm(
  file: QuickOpenIndexedFile,
  characters: readonly string[],
  atWordStart: boolean
): boolean {
  const count = characters.length
  if (count === 0) {
    return true
  }
  const { lowerPath } = file
  const pathLength = lowerPath.length
  const first = characters[0]
  const firstLength = first.length
  let pos = lowerPath.indexOf(first)
  while (pos !== -1) {
    if (!atWordStart || startsWord(file, pos)) {
      let cursor = pos + firstLength
      let matched = true
      for (let i = 1; i < count; i += 1) {
        while (cursor < pathLength) {
          const code = lowerPath.charCodeAt(cursor)
          if (code !== 45 && code !== 95 && code !== 32) {
            break
          }
          cursor += 1
        }
        const expected = characters[i]
        if (!lowerPath.startsWith(expected, cursor)) {
          matched = false
          break
        }
        cursor += expected.length
      }
      if (matched) {
        return true
      }
    }
    pos = lowerPath.indexOf(first, pos + 1)
  }
  return false
}

/** Whether a path contains every query term, ignoring `-`, `_` and spaces, optionally only where a word starts. */
export function quickOpenTextMatcher(
  query: string
): (path: string, atWordStart?: boolean) => boolean {
  const termCharacters = normalizeQuickOpenQuery(query).terms.map(({ text }) =>
    Array.from(text.replace(/[-_]/g, ''))
  )
  return (path, atWordStart = false) => {
    const file = prepareFile(path, 0)
    for (let i = 0; i < termCharacters.length; i += 1) {
      if (!matchesCompactPathTerm(file, termCharacters[i], atWordStart)) {
        return false
      }
    }
    return true
  }
}

/** Whether a query is one term made of the first letters of consecutive words in the filename. */
export function quickOpenInitialsMatcher(query: string): (path: string) => boolean {
  const { terms } = normalizeQuickOpenQuery(query)
  return (path) => {
    if (terms.length !== 1) {
      return false
    }
    const file = prepareFile(path, 0)
    const filenameStart = file.lowerPath.lastIndexOf(file.lowerFilename)
    const initials = Array.from(file.lowerFilename.matchAll(/[\p{L}\p{N}]/gu))
      .filter(({ index }) => startsWord(file, filenameStart + index))
      .map(([letter]) => letter)
      .join('')
    return initials.includes(terms[0].text)
  }
}

/** What the filename adds to a literal path match, even when a parent folder supplied that match. */
function filenameBonus(
  term: string,
  withoutSeparators: string | undefined,
  { lowerPath, lowerFilename, boundaries }: QuickOpenIndexedFile
): number {
  if (lowerFilename.includes(term)) {
    return FILENAME_BONUS + filenamePrefixBonus(lowerFilename, term, undefined)
  }
  if (!withoutSeparators) {
    return 0
  }
  const prefixBonus = separatorAlignedPrefixBonus(lowerPath, lowerFilename, term, boundaries)
  return prefixBonus === null ? 0 : FILENAME_BONUS - SEPARATOR_PENALTY + prefixBonus
}

export function prepareFile(
  path: string,
  inputIndex: number,
  scanCamelCase = true
): QuickOpenIndexedFile {
  // Listings run this per path on every open; ASCII paths (nearly all) skip Unicode work.
  const ascii = !NON_ASCII.test(path)
  const slashed = path.includes('\\') ? path.replace(/\\/g, '/') : path
  const searchPath = ascii ? slashed : composeQuickOpenText(slashed)
  const lowerPath = ascii ? searchPath.toLowerCase() : lowerQuickOpenText(searchPath)
  // A folder ends in `/`; its name is the segment before it.
  const nameEnd = lowerPath.endsWith('/') ? lowerPath.length - 1 : lowerPath.length
  let boundaries: ReadonlySet<number> | undefined
  if (scanCamelCase && /[A-Z]/.test(searchPath)) {
    boundaries = ascii
      ? asciiIdentifierBoundaries(searchPath)
      : unicodeIdentifierBoundaries(searchPath, lowerQuickOpenText)
  }
  return {
    path,
    lowerPath,
    lowerFilename: lowerPath.slice(lowerPath.lastIndexOf('/', nameEnd - 1) + 1, nameEnd),
    inputIndex,
    boundaries
  }
}

function fuzzyMatchIndexedFile(
  query: string,
  file: QuickOpenIndexedFile,
  queryWithoutSeparators?: string,
  searchStart = 0
): number | null {
  const equivalentSeparators = queryWithoutSeparators !== undefined
  const { lowerPath } = file
  let qi = 0
  let score = 0
  let lastMatchIdx = -1

  while (qi < query.length) {
    const next = lastMatchIdx === -1 ? searchStart : lastMatchIdx + 1
    let ti = lowerPath.indexOf(query[qi], next)
    if (equivalentSeparators && (query[qi] === '-' || query[qi] === '_')) {
      for (const separator of ['-', '_', ' ']) {
        const alternate = lowerPath.indexOf(separator, next)
        if (alternate !== -1 && (ti === -1 || alternate < ti)) {
          ti = alternate
        }
      }
      if (lastMatchIdx >= 0 && ti !== next && file.boundaries?.has(next)) {
        score += 2
        qi++
        continue
      }
    }
    if (ti === -1) {
      return null
    }
    const gap = lastMatchIdx === -1 ? 0 : ti - lastMatchIdx - 1
    score += gap
    // The path's start, `/`, `.`, `-`, or `_` when separators are equivalent, start a word.
    const before = ti > 0 ? lowerPath.charCodeAt(ti - 1) : 0
    if (
      ti === 0 ||
      before === 47 ||
      before === 46 ||
      before === 45 ||
      (equivalentSeparators && before === 95)
    ) {
      score -= 5
    }
    lastMatchIdx = ti
    qi++
  }

  if (
    queryWithoutSeparators !== undefined &&
    (filenameContainsSeparatorVariant(file.lowerFilename, query) ||
      file.lowerFilename.includes(queryWithoutSeparators))
  ) {
    score -= FILENAME_BONUS
    score -= filenamePrefixBonus(file.lowerFilename, query, queryWithoutSeparators)
  }
  return score
}
