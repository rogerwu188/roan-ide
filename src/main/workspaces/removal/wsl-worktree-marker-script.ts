import { quotePosixShell } from '../../../shared/shell/launch/shell-argument-quoting'
import type { RemoveLocalWorktreeMarkerOptions } from './local-worktree-filesystem'

const PARSE_ROAN_GITDIR_LINE = [
  'roan_line=$(LC_ALL=C head -n 1 ./.git)',
  'roan_line="${roan_line%"${roan_line##*[![:space:]]}"}"',
  'case "$roan_line" in [Gg][Ii][Tt][Dd][Ii][Rr]:*) roan_gitdir=${roan_line#*:}; roan_gitdir="${roan_gitdir#"${roan_gitdir%%[![:space:]]*}"}" ;; *) roan_gitdir="" ;; esac'
].join(' && ')

const VERIFY_MARKER_BATCH_AND_RM = quotePosixShell(
  [
    'roan_t=$1; roan_rm=$2; roan_mid=$3; roan_sgd=$4; shift 4;',
    '[ "$(LC_ALL=C stat -c \'%F#%d:%i\' -- "$roan_t" 2>/dev/null)" = "$roan_rm" ] || exit 4;',
    '[ "$(LC_ALL=C stat -c \'%F#%d:%i\' -- . 2>/dev/null)" = "$roan_rm" ] || exit 4;',
    "if roan_m=$(LC_ALL=C stat -c '%F#%d:%i' -- ./.git 2>&1); then",
    "case \"$roan_m\" in 'regular file#'*|'regular empty file#'*) ;; *) exit 4 ;; esac;",
    '[ "${roan_m#*#}" = "$roan_mid" ] || exit 4;',
    'roan_line=$(LC_ALL=C head -n 1 ./.git) || exit 4;',
    'roan_line="${roan_line%"${roan_line##*[![:space:]]}"}";',
    'case "$roan_line" in [Gg][Ii][Tt][Dd][Ii][Rr]:*) roan_gd=${roan_line#*:}; roan_gd="${roan_gd#"${roan_gd%%[![:space:]]*}"}" ;; *) roan_gd="" ;; esac;',
    '[ "$roan_gd" = "$roan_sgd" ] || exit 4;',
    'LC_ALL=C exec rm -rf -- "$@";',
    "else case \"$roan_m\" in *': No such file or directory'|*': Not a directory') exit 0 ;; *) printf '%s\\n' \"$roan_m\" >&2; exit 1 ;; esac; fi"
  ].join(' ')
)

const VERIFY_MARKERLESS_BATCH_AND_RM = quotePosixShell(
  [
    'roan_t=$1; roan_rm=$2; shift 2;',
    '[ "$(LC_ALL=C stat -c \'%F#%d:%i\' -- "$roan_t" 2>/dev/null)" = "$roan_rm" ] || exit 4;',
    '[ "$(LC_ALL=C stat -c \'%F#%d:%i\' -- . 2>/dev/null)" = "$roan_rm" ] || exit 4;',
    "if LC_ALL=C stat -c '%F' -- ./.git >/dev/null 2>&1; then exit 4; fi;",
    'LC_ALL=C exec rm -rf -- "$@"'
  ].join(' ')
)

// Pin the sweep to a subshell cwd verified against roan_root_meta, re-verify before each rm batch, and exit the subshell before rmdir (#16463).
export function buildWslMarkerLastScript(
  target: string,
  {
    expectedMarker,
    forbidAnyMarker = false,
    expectedRoot,
    requireMarker = false
  }: RemoveLocalWorktreeMarkerOptions
): string {
  const expectedClause = forbidAnyMarker
    ? ' || true'
    : expectedMarker !== undefined
      ? ` || [ "$roan_gitdir#$roan_marker_ino" != ${quotePosixShell(expectedMarker)} ]`
      : ''
  const expectedRootClause =
    expectedRoot !== undefined
      ? `if [ "\${roan_root_meta#*#}" != ${quotePosixShell(expectedRoot)} ]; then exit 4; fi;`
      : ''
  const markerlessBranch = requireMarker
    ? "if LC_ALL=C stat -c '%F' -- ./.git >/dev/null 2>&1; then exit 4; fi;"
    : [
        "if LC_ALL=C stat -c '%F' -- ./.git >/dev/null 2>&1; then exit 4; fi &&",
        `roan_find_status=0; LC_ALL=C find -P . -mindepth 1 -maxdepth 1 ! -name .git -exec sh -c ${VERIFY_MARKERLESS_BATCH_AND_RM} sh "$roan_target" "$roan_root_meta" {} + || roan_find_status=$?;`,
        'roan_cur_root=$(LC_ALL=C stat -c \'%F#%d:%i\' -- "$roan_target") || exit $? &&',
        'case "$roan_cur_root" in \'directory#\'*) ;; *) echo "Refusing to delete non-directory worktree path" >&2; exit 3 ;; esac &&',
        'if [ "$roan_cur_root" != "$roan_root_meta" ]; then exit 4; fi &&',
        "if roan_after=$(LC_ALL=C stat -c '%F' -- ./.git 2>&1); then exit 4;",
        'else case "$roan_after" in *\': No such file or directory\'|*\': Not a directory\') if [ "$roan_find_status" -ne 0 ]; then exit "$roan_find_status"; fi ;; *) printf \'%s\\n\' "$roan_after" >&2; exit 1 ;; esac; fi;'
      ].join(' ')
  return [
    `roan_target=${target};`,
    'roan_root_meta=$(LC_ALL=C stat -c \'%F#%d:%i\' -- "$roan_target") || exit $?;',
    'case "$roan_root_meta" in \'directory#\'*) ;; *) echo "Refusing to delete non-directory worktree path" >&2; exit 3 ;; esac;',
    expectedRootClause,
    '( cd -P -- "$roan_target" || exit $?;',
    "roan_pwd_meta=$(LC_ALL=C stat -c '%F#%d:%i' -- .) || exit $?;",
    'if [ "$roan_pwd_meta" != "$roan_root_meta" ]; then exit 4; fi;',
    "if roan_meta=$(LC_ALL=C stat -c '%F#%d:%i#%i' -- ./.git 2>&1); then roan_has_git=1;",
    "else case \"$roan_meta\" in *': No such file or directory'|*': Not a directory') roan_has_git=0 ;; *) printf '%s\\n' \"$roan_meta\" >&2; exit 1 ;; esac; fi;",
    'if [ "$roan_has_git" = 1 ]; then',
    "case \"$roan_meta\" in 'regular file#'*|'regular empty file#'*) ;; *) exit 4 ;; esac &&",
    'roan_rest=${roan_meta#*#} && roan_marker_id=${roan_rest%#*} && roan_marker_ino=${roan_rest#*#} &&',
    `${PARSE_ROAN_GITDIR_LINE} &&`,
    `if [ -z "$roan_gitdir" ]${expectedClause}; then exit 4; fi &&`,
    'roan_saved_gitdir=$roan_gitdir &&',
    `roan_find_status=0; if [ -n "$(LC_ALL=C find -P . -mindepth 1 -maxdepth 1 -name .git -print)" ]; then LC_ALL=C find -P . -mindepth 1 -maxdepth 1 ! -name .git -exec sh -c ${VERIFY_MARKER_BATCH_AND_RM} sh "$roan_target" "$roan_root_meta" "$roan_marker_id" "$roan_saved_gitdir" {} + || roan_find_status=$?; else LC_ALL=C find -P . -mindepth 1 -maxdepth 1 \\( ! -iname .git -o ! -samefile ./.git \\) -exec sh -c ${VERIFY_MARKER_BATCH_AND_RM} sh "$roan_target" "$roan_root_meta" "$roan_marker_id" "$roan_saved_gitdir" {} + || roan_find_status=$?; fi;`,
    'roan_cur_root=$(LC_ALL=C stat -c \'%F#%d:%i\' -- "$roan_target") || exit $? &&',
    'case "$roan_cur_root" in \'directory#\'*) ;; *) echo "Refusing to delete non-directory worktree path" >&2; exit 3 ;; esac &&',
    'if [ "$roan_cur_root" != "$roan_root_meta" ]; then exit 4; fi &&',
    "if roan_after=$(LC_ALL=C stat -c '%F#%d:%i' -- ./.git 2>&1); then",
    "case \"$roan_after\" in 'regular file#'*|'regular empty file#'*) ;; *) exit 4 ;; esac &&",
    'if [ "${roan_after#*#}" != "$roan_marker_id" ]; then exit 4; fi &&',
    `${PARSE_ROAN_GITDIR_LINE} &&`,
    'if [ "$roan_gitdir" != "$roan_saved_gitdir" ]; then exit 4; fi &&',
    'if [ "$roan_find_status" -ne 0 ]; then exit "$roan_find_status"; fi &&',
    'LC_ALL=C rm -f -- ./.git;',
    'else case "$roan_after" in *\': No such file or directory\'|*\': Not a directory\') if [ "$roan_find_status" -ne 0 ]; then exit "$roan_find_status"; fi ;; *) printf \'%s\\n\' "$roan_after" >&2; exit 1 ;; esac; fi;',
    'else',
    markerlessBranch,
    'fi ) || exit $?;',
    'roan_cur_root=$(LC_ALL=C stat -c \'%F#%d:%i\' -- "$roan_target") || exit $?;',
    'case "$roan_cur_root" in \'directory#\'*) ;; *) echo "Refusing to delete non-directory worktree path" >&2; exit 3 ;; esac;',
    'if [ "$roan_cur_root" != "$roan_root_meta" ]; then exit 4; fi;',
    'if ! LC_ALL=C rmdir -- "$roan_target"; then',
    'if LC_ALL=C stat -c \'%F\' -- "$roan_target/.git" >/dev/null 2>&1; then exit 4; fi;',
    'roan_after_root=$(LC_ALL=C stat -c \'%F#%d:%i\' -- "$roan_target" 2>/dev/null || true);',
    'if [ -n "$roan_after_root" ] && [ "$roan_after_root" != "$roan_root_meta" ]; then exit 4; fi;',
    'if [ -n "$(LC_ALL=C ls -A -- "$roan_target" 2>/dev/null)" ]; then exit 5; fi;',
    'exit 1;',
    'fi'
  ]
    .filter(Boolean)
    .join(' ')
}
