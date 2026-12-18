// Exit 0 means JSON was printed; read its outcome. Exit 64 is invalid input, 1 is failure without exit proof.
import {
  ROAND_CANCEL_MANAGED_STOP_FLAG,
  ROAND_COMPLETE_MANAGED_STOP_FLAG,
  ROAND_MANAGED_STOP_REQUEST_FILE_FLAG,
  RoandManagedStopRequestSchema,
  type RoandManagedStopCancellation,
  type RoandManagedStopCompletion,
  type RoandManagedStopRequest
} from '../../../../shared/remote-runtime/roand-lifecycle/roand-stop-request'
import { cancelRoandManagedStop } from './roand-managed-stop-cancellation'
import { readRoandCompletedStopReceipt } from './roand-completed-stop-receipt'
import { readRoandManagedStopRequest } from './roand-managed-stop-request'
import { ZodError } from 'zod'
import {
  completeRoandManagedStop,
  type RoandManagedStopCompletionOptions
} from './roand-managed-stop-completion'

export async function runRoandManagedStopCommand(
  argv: readonly string[],
  options: RoandManagedStopCompletionOptions = {}
): Promise<RoandManagedStopCompletion> {
  const request = parseRequestArgument(argv, ROAND_COMPLETE_MANAGED_STOP_FLAG)
  const verdict = await completeRoandManagedStop(request, options)
  const retirement =
    verdict === 'exited' && request.retireIdleDaemon
      ? readRoandCompletedStopReceipt(request)?.retirement
      : undefined
  const completion: RoandManagedStopCompletion = {
    ...request,
    kind: 'roand_managed_stop_completion',
    verdict,
    receiptPersisted: verdict === 'exited',
    ...(retirement ? { retirement } : {})
  }
  process.stdout.write(`${JSON.stringify(completion)}\n`)
  return completion
}

export function runRoandManagedStopCancelCommand(
  argv: readonly string[]
): RoandManagedStopCancellation {
  const request = parseRequestArgument(argv, ROAND_CANCEL_MANAGED_STOP_FLAG)
  const cancellation: RoandManagedStopCancellation = {
    ...request,
    kind: 'roand_managed_stop_cancellation',
    outcome: cancelRoandManagedStop(request)
  }
  process.stdout.write(`${JSON.stringify(cancellation)}\n`)
  return cancellation
}

function parseRequestArgument(argv: readonly string[], flag: string): RoandManagedStopRequest {
  if (argv[0] !== flag) {
    throw new Error('roand_managed_stop_invalid_arguments')
  }
  if (argv[1] === ROAND_MANAGED_STOP_REQUEST_FILE_FLAG) {
    if (argv.length !== 3 || !argv[2]) {
      throw new Error('roand_managed_stop_invalid_arguments')
    }
    return readRoandManagedStopRequest(argv[2])
  }
  if (argv.length !== 2 || !argv[1]) {
    throw new Error('roand_managed_stop_invalid_arguments')
  }
  return RoandManagedStopRequestSchema.parse(JSON.parse(argv[1]))
}

export const ROAND_MANAGED_STOP_EXIT_VERDICT = 0
export const ROAND_MANAGED_STOP_EXIT_FAILED = 1
export const ROAND_MANAGED_STOP_EXIT_USAGE = 64

export async function runRoandManagedStopCommandAndExit(argv: readonly string[]): Promise<void> {
  let code = ROAND_MANAGED_STOP_EXIT_VERDICT
  try {
    if (argv[0] === ROAND_CANCEL_MANAGED_STOP_FLAG) {
      runRoandManagedStopCancelCommand(argv)
    } else {
      await runRoandManagedStopCommand(argv)
    }
  } catch (error) {
    console.error('roand: managed stop failed:', error)
    code =
      error instanceof ZodError ||
      error instanceof SyntaxError ||
      (error instanceof Error && error.message === 'roand_managed_stop_invalid_arguments')
        ? ROAND_MANAGED_STOP_EXIT_USAGE
        : ROAND_MANAGED_STOP_EXIT_FAILED
  }
  // Drain stdout before exit: callers read the result to EOF.
  process.stdout.write('', () => process.exit(code))
}
