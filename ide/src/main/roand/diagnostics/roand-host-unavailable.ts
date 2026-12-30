// Remember repeatable deployment refusals per app version; host-fixable settings must be reprobed.

export class RoandHostUnsupportedError extends Error {
  constructor(message: string) {
    super(message)
    this.name = 'RoandHostUnsupportedError'
  }
}

export class RoandArtifactsUnavailableError extends Error {
  constructor(message: string) {
    super(message)
    this.name = 'RoandArtifactsUnavailableError'
  }
}

export class RoandStdioBridgeUnavailableError extends Error {
  constructor(message: string) {
    super(message)
    this.name = 'RoandStdioBridgeUnavailableError'
  }
}

export const ROAND_TUNNEL_UNAVAILABLE_REASON = 'ssh_tunnel_unavailable'
export const ROAND_WINDOWS_LAUNCH_REFUSED_CODE = 'roand_windows_launch_refused'
export const ROAND_WINDOWS_COMMAND_LINE_UNSAFE_CODE = 'roand_windows_command_line_unsafe'

export type RoandHostUnavailableReason =
  | 'unsupported_host'
  | 'artifacts_unavailable'
  | 'libc_unidentified'
  | 'runtime_self_test'
  | 'runtime_noexec'
  | 'windows_build_unsupported'
  | 'windows_no_extractor'
  | 'security_software'
  | 'native_preflight'
  | typeof ROAND_TUNNEL_UNAVAILABLE_REASON

const UNAVAILABLE_BY_ERROR_NAME: Record<string, RoandHostUnavailableReason> = {
  RoandHostUnsupportedError: 'unsupported_host',
  RoandArtifactsUnavailableError: 'artifacts_unavailable',
  RoandRemoteLaunchUnsupportedError: 'unsupported_host',
  UnidentifiedHostLibcError: 'libc_unidentified',
  RemoteNodeRuntimeSelfTestError: 'runtime_self_test',
  RemoteNodeRuntimeNoexecError: 'runtime_noexec',
  RemoteWindowsBuildUnsupportedError: 'windows_build_unsupported',
  RemoteNodeRuntimeNoExtractorError: 'windows_no_extractor',
  RemoteNodeRuntimeSecurityModifiedError: 'security_software',
  RoandStdioBridgeUnavailableError: ROAND_TUNNEL_UNAVAILABLE_REASON,
  RoandWindowsLaunchRefusedError: 'unsupported_host',
  RoandWindowsCommandLineError: 'unsupported_host'
}

// Native preflight, PTY self-test and permanent Windows refusals repeat; transient races do not.
const UNAVAILABLE_BY_DEFERRAL_CODE: Record<string, RoandHostUnavailableReason> = {
  roand_candidate_preflight_failed: 'native_preflight',
  roand_activation_pty_self_test_failed: 'native_preflight',
  [ROAND_WINDOWS_LAUNCH_REFUSED_CODE]: 'unsupported_host',
  [ROAND_WINDOWS_COMMAND_LINE_UNSAFE_CODE]: 'unsupported_host'
}

// Reprobed on every connect, so fixing or upgrading the host needs no new ROAN IDE version.
const FIXABLE_ON_HOST: ReadonlySet<string> = new Set<RoandHostUnavailableReason>([
  'runtime_noexec',
  'windows_build_unsupported',
  'windows_no_extractor'
])

export function isRoandHostUnavailableFixableOnHost(reason: string): boolean {
  return FIXABLE_ON_HOST.has(reason)
}

export function roandCandidateLaunchFailureCode(error: unknown): string {
  const code = error instanceof Error && 'code' in error ? error.code : undefined
  return code === ROAND_WINDOWS_LAUNCH_REFUSED_CODE ||
    code === ROAND_WINDOWS_COMMAND_LINE_UNSAFE_CODE
    ? code
    : 'roand_candidate_launch_failed'
}

export function classifyRoandHostUnavailable(failure: unknown): RoandHostUnavailableReason | null {
  if (failure instanceof Error) {
    return UNAVAILABLE_BY_ERROR_NAME[failure.name] ?? null
  }
  if (failure && typeof failure === 'object' && 'code' in failure) {
    const code = failure.code
    return typeof code === 'string' ? (UNAVAILABLE_BY_DEFERRAL_CODE[code] ?? null) : null
  }
  return null
}
