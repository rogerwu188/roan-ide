// Windows caps a whole command line at 32,767 characters.
const MAX_ARGUMENT_CHARS = 24_000

export function excludeArguments(patterns: readonly string[]): string[] {
  return patterns.map((pattern) => `--exclude=${pattern}`)
}

export function remainingArgumentChars(excludeArgs: readonly string[]): number {
  return MAX_ARGUMENT_CHARS - excludeArgs.reduce((sum, arg) => sum + arg.length + 3, 0)
}

export function patternArgumentsFit(patterns: readonly string[]): boolean {
  return remainingArgumentChars(excludeArguments(patterns)) >= 0
}
