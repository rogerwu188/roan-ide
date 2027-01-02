import type { RoanRuntimeService } from '../roan-runtime'

// All runs affected by the same window freeze share one notification.
const resumes = new WeakMap<WeakKey, PromiseWithResolvers<void>>()

export function pendingWindowOwnershipResume(
  runtime: RoanRuntimeService
): Promise<void> | undefined {
  if (!runtime.windowOwnership?.isFrozenForQuit()) {
    return undefined
  }
  const resume = resumes.get(runtime) ?? Promise.withResolvers<void>()
  resumes.set(runtime, resume)
  return resume.promise
}

export function notifyWindowOwnershipResumed(runtime: WeakKey): void {
  resumes.get(runtime)?.resolve()
  resumes.delete(runtime)
}
