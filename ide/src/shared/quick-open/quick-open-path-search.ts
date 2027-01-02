import { isClipboardTextByteLengthOverLimit } from '../clipboard/clipboard-text'
import {
  finalizeResults,
  retainTopResult,
  type QuickOpenRankedResult,
  type QuickOpenSearchResult
} from './quick-open-result-heap'

export const QUICK_OPEN_RESULT_LIMIT = 50
export const QUICK_OPEN_QUERY_MAX_BYTES = 2 * 1024
export const QUICK_OPEN_REMOTE_QUERY_MAX_CODE_UNITS = 256
export const QUICK_OPEN_SEARCH_VERSION = 3
import {
  prepareFile,
  normalizeQuickOpenQuery,
  scoreQuickOpenFile,
  type QuickOpenIndexedFile,
  type QuickOpenQuery,
  type QuickOpenQueryTerm
} from './quick-open-score'
export {
  QUICK_OPEN_EXACT_PATH_SCORE,
  quickOpenTextMatcher,
  quickOpenInitialsMatcher,
  type QuickOpenIndexedFile
} from './quick-open-score'
export {
  NON_ASCII,
  composeQuickOpenText,
  lowerQuickOpenText,
  toComposedSearchQuery,
  matchComposedSearchText,
  includesComposedSearchText,
  type ComposedSearchQuery
} from './quick-open-unicode'
export function prepareQuickOpenFiles(files: readonly string[]): QuickOpenIndexedFile[] {
  return files.map((path, inputIndex) => prepareFile(path, inputIndex))
}

const preparedQuickOpenFiles = new WeakMap<readonly string[], QuickOpenIndexedFile[]>()

export function getPreparedQuickOpenFiles(
  files: readonly string[]
): readonly QuickOpenIndexedFile[] {
  const cached = preparedQuickOpenFiles.get(files)
  if (cached) {
    return cached
  }
  const prepared = prepareQuickOpenFiles(files)
  preparedQuickOpenFiles.set(files, prepared)
  return prepared
}

export function isQuickOpenQueryTooLarge(
  query: string,
  maxBytes = QUICK_OPEN_QUERY_MAX_BYTES
): boolean {
  return isClipboardTextByteLengthOverLimit(query, maxBytes)
}

export function isQuickOpenRemoteQueryTooLarge(query: string): boolean {
  return query.length > QUICK_OPEN_REMOTE_QUERY_MAX_CODE_UNITS || isQuickOpenQueryTooLarge(query)
}

// Typing extends a query, and every term match is a greedy prefix walk, so a longer term can only
// match a subset of a shorter term's files. Rescore just those instead of the whole listing.
const lastMatches = new WeakMap<
  readonly QuickOpenIndexedFile[],
  { terms: readonly QuickOpenQueryTerm[]; matches: readonly QuickOpenIndexedFile[] }
>()

export function rankQuickOpenFiles(
  query: string,
  files: readonly QuickOpenIndexedFile[],
  limit = QUICK_OPEN_RESULT_LIMIT
): QuickOpenSearchResult[] {
  return rankQuickOpenFilesWithTotalCount(query, files, limit).results
}

export function rankQuickOpenFilesWithTotalCount(
  query: string,
  files: readonly QuickOpenIndexedFile[],
  limit = QUICK_OPEN_RESULT_LIMIT
): { results: QuickOpenSearchResult[]; totalCount: number } {
  if (limit <= 0 || isQuickOpenQueryTooLarge(query)) {
    return { results: [], totalCount: 0 }
  }

  const normalizedQuery = normalizeQuickOpenQuery(query)
  const { terms, exactPath } = normalizedQuery
  const previous = lastMatches.get(files)
  // Stripping `./` before a space can match a filename that the standalone `./` term misses.
  const candidates =
    previous &&
    !(exactPath && /^\s/.test(exactPath)) &&
    narrowsQuickOpenQuery(previous.terms, terms)
      ? previous.matches
      : files
  const results: QuickOpenRankedResult[] = []
  const matches: QuickOpenIndexedFile[] = []
  for (const file of candidates) {
    const score = scoreQuickOpenFile(normalizedQuery, file)
    if (score !== null) {
      matches.push(file)
      retainTopResult(results, file.path, score, file.inputIndex, limit)
    }
  }
  lastMatches.set(files, { terms, matches })
  return { results: finalizeResults(results), totalCount: matches.length }
}

/** True when every earlier term is a prefix of some new term, so new matches are a subset. */
function narrowsQuickOpenQuery(
  previous: readonly QuickOpenQueryTerm[],
  next: readonly QuickOpenQueryTerm[]
): boolean {
  return previous.every(({ text }) => next.some((term) => term.text.startsWith(text)))
}

export class QuickOpenPathRanker {
  private readonly query: QuickOpenQuery | null
  private readonly scanCamelCase: boolean
  private readonly retained: QuickOpenRankedResult[] = []
  private inputIndex = 0
  private matchCount = 0

  constructor(
    query: string,
    private readonly limit: number,
    private readonly acceptPath?: (path: string) => boolean
  ) {
    this.query =
      limit <= 0 || isQuickOpenQueryTooLarge(query) ? null : normalizeQuickOpenQuery(query)
    this.scanCamelCase =
      this.query?.terms.some((term) => term.withoutSeparators !== undefined) ?? false
  }

  consider(path: string): void {
    const query = this.query
    if (!query) {
      return
    }
    const inputIndex = this.inputIndex++
    const score =
      query.terms.length === 0
        ? 0
        : scoreQuickOpenFile(query, prepareFile(path, inputIndex, this.scanCamelCase))
    if (score === null || (this.acceptPath && !this.acceptPath(path))) {
      return
    }
    this.matchCount++
    retainTopResult(this.retained, path, score, inputIndex, this.limit)
  }

  result(): { paths: string[]; totalCount: number } {
    return {
      paths: finalizeResults(this.retained).map((result) => result.path),
      totalCount: this.matchCount
    }
  }
}
