import React, { useCallback, useEffect, useRef, useState } from 'react'
import { CircleAlert, RefreshCw, RadioTower } from 'lucide-react'
import { useTranslate } from '@/i18n/use-translate'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogTitle,
  DialogTrigger
} from '@/components/ui/dialog'
import { ControllerPanel } from './ControllerPanel'
import type {
  ControllerCommand,
  ControllerScope,
  ControllerView
} from '../../../../shared/roan/controller'

const empty: ControllerView = {
  state: 'unknown',
  sequence: 0,
  mine: false,
  busy: false,
  minutes: 15,
  messages: []
}

export function RoanController({
  scope,
  label
}: {
  scope: ControllerScope
  label: string
}): React.JSX.Element {
  const t = useTranslate()
  const [open, setOpen] = useState(false)
  const [view, setView] = useState(empty)
  const serial = useRef({ value: 0 })
  const request = useCallback(
    async (command: ControllerCommand) => {
      const id = ++serial.current.value
      const invoke = window.api.roan.controller
      if (!invoke) {
        setView({ ...empty, state: 'disabled' })
        return
      }
      if (command.kind !== 'view') {
        setView((last) => ({ ...last, busy: true }))
      }
      try {
        const result = await invoke(scope, command)
        if (id === serial.current.value) {
          setView(result)
        }
      } catch {
        if (id === serial.current.value) {
          setView((last) => ({ ...last, busy: false, issue: 'connection' }))
        }
      }
    },
    [scope]
  )

  useEffect(() => {
    const counter = serial.current
    void request({ kind: open ? 'refresh' : 'view' })
    const unsubscribe = window.api.roan.onControllerChanged?.((changed) => {
      if (changed.project === scope.project && changed.expectedOwner === scope.expectedOwner) {
        void request({ kind: 'view' })
      }
    })
    return () => {
      counter.value++
      unsubscribe?.()
    }
  }, [scope, open, request])

  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogTrigger asChild>
        <Button size="sm" variant="outline" data-testid="roan-controller">
          <RadioTower className={view.mine ? 'size-3.5 text-status-success' : 'size-3.5'} />
          {t('roan.controlTitle', 'Controller')}
          {(view.awaiting || view.issue) && (
            <CircleAlert className="size-3.5 text-status-warning-text" />
          )}
        </Button>
      </DialogTrigger>
      <DialogContent
        surface="panel"
        className="flex max-h-[90dvh] flex-col overflow-hidden sm:max-w-2xl"
      >
        <div className="flex shrink-0 items-center gap-3 border-b px-5 py-4 pr-12">
          <RadioTower className="size-5" />
          <DialogTitle size="compact">{t('roan.controlTitle', 'Controller')}</DialogTitle>
          <DialogDescription size="compact" className="min-w-0 wrap-anywhere">
            {label}
          </DialogDescription>
          <Button
            size="icon-xs"
            className="ml-auto"
            variant="ghost"
            disabled={view.busy}
            aria-label={t('roan.refresh', 'Refresh')}
            onClick={() => void request({ kind: 'refresh' })}
          >
            <RefreshCw className="size-3.5" />
          </Button>
        </div>
        <ControllerPanel view={view} send={request} />
      </DialogContent>
    </Dialog>
  )
}
