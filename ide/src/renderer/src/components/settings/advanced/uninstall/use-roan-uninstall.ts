import { useCallback, useEffect, useRef, useState } from 'react'
import { toast } from 'sonner'
import type {
  RoanUninstallFinishAction,
  RoanUninstallPlan,
  RoanUninstallRunStepArgs,
  RoanUninstallStep
} from '../../../../../../shared/uninstall/roan-uninstall-types'
import { useMountedRef } from '@/hooks/useMountedRef'
import { translate } from '@/i18n/i18n'
import {
  markRoanUninstallStepFailed,
  mergeRoanUninstallStepResult,
  runRoanUninstallSteps,
  shouldRemoveHookScriptsAfterAgentRetry
} from './roan-uninstall-plan-state'

export type RoanUninstallPhase = 'idle' | 'running' | 'done'

export type RoanUninstallModel = {
  plan: RoanUninstallPlan | null
  loadFailed: boolean
  phase: RoanUninstallPhase
  runningStep: RoanUninstallStep | null
  /** `step` or `step:id` keys with a retry in flight. */
  retrying: ReadonlySet<string>
  start: () => void
  retry: (args: RoanUninstallRunStepArgs) => void
  reload: () => void
  finish: (action: RoanUninstallFinishAction) => void
}

export function roanUninstallRetryKey(step: RoanUninstallStep, id?: string): string {
  return id ? `${step}:${id}` : step
}

const failureDetail = (): string =>
  translate('settings.uninstall.stepFailed', 'ROAN IDE could not finish this step.')

/** Loads the plan on mount (the collapsed summary names every part) and drives the step runner. */
export function useRoanUninstall(): RoanUninstallModel {
  const mountedRef = useMountedRef()
  const [plan, setPlan] = useState<RoanUninstallPlan | null>(null)
  const [loadFailed, setLoadFailed] = useState(false)
  const [phase, setPhase] = useState<RoanUninstallPhase>('idle')
  const [runningStep, setRunningStep] = useState<RoanUninstallStep | null>(null)
  const [retrying, setRetrying] = useState<ReadonlySet<string>>(() => new Set())
  const planRef = useRef<RoanUninstallPlan | null>(null)

  const applyPlan = useCallback((next: RoanUninstallPlan): void => {
    planRef.current = next
    setPlan(next)
  }, [])

  const reload = useCallback((): void => {
    setLoadFailed(false)
    window.api.roanUninstall.getPlan().then(
      (next) => {
        if (mountedRef.current) {
          applyPlan(next)
        }
      },
      (error) => {
        console.error('[uninstall] failed to read the uninstall plan:', error)
        if (mountedRef.current) {
          setLoadFailed(true)
        }
      }
    )
  }, [applyPlan, mountedRef])

  useEffect(() => {
    reload()
  }, [reload])

  const start = useCallback((): void => {
    const initial = planRef.current
    if (!initial || phase !== 'idle') {
      return
    }
    setPhase('running')
    void runRoanUninstallSteps(
      initial,
      (args) => window.api.roanUninstall.runStep(args),
      failureDetail(),
      (next, step) => {
        if (mountedRef.current) {
          applyPlan(next)
          setRunningStep(step)
        }
      }
    ).then(() => {
      if (mountedRef.current) {
        setPhase('done')
      }
    })
  }, [applyPlan, mountedRef, phase])

  const retry = useCallback(
    (args: RoanUninstallRunStepArgs): void => {
      const run = (stepArgs: RoanUninstallRunStepArgs): void => {
        const keys = stepArgs.only?.map((id) => roanUninstallRetryKey(stepArgs.step, id)) ?? [
          roanUninstallRetryKey(stepArgs.step)
        ]
        setRetrying((prev) => new Set([...prev, ...keys]))
        const fold = (update: (current: RoanUninstallPlan) => RoanUninstallPlan): void => {
          if (mountedRef.current && planRef.current) {
            // Into the latest plan, since retries can finish out of order.
            applyPlan(update(planRef.current))
          }
        }
        window.api.roanUninstall
          .runStep(stepArgs)
          .then(
            (next) => {
              fold((current) => mergeRoanUninstallStepResult(current, next, stepArgs))
              // The run kept the scripts for the agent that failed; now nothing uses them.
              if (
                stepArgs.step === 'agent-hooks' &&
                mountedRef.current &&
                planRef.current &&
                shouldRemoveHookScriptsAfterAgentRetry(planRef.current)
              ) {
                run({ step: 'hook-scripts' })
              }
            },
            (error) => {
              console.error(`[uninstall] retry of ${stepArgs.step} failed:`, error)
              fold((current) => markRoanUninstallStepFailed(current, stepArgs, failureDetail()))
            }
          )
          .finally(() => {
            if (mountedRef.current) {
              setRetrying((prev) => new Set([...prev].filter((key) => !keys.includes(key))))
            }
          })
      }
      run(args)
    },
    [applyPlan, mountedRef]
  )

  const finish = useCallback((action: RoanUninstallFinishAction): void => {
    window.api.roanUninstall.finish(action).catch((error) => {
      console.error(`[uninstall] finish(${action}) failed:`, error)
      toast.error(translate('settings.uninstall.finishFailed', 'ROAN IDE could not do that.'))
    })
  }, [])

  return { plan, loadFailed, phase, runningStep, retrying, start, retry, reload, finish }
}
