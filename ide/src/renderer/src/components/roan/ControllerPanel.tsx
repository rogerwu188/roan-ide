import React, { useEffect, useRef, useState } from 'react'
import { ArrowRightLeft, CircleAlert } from 'lucide-react'
import { useTranslate } from '@/i18n/use-translate'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Textarea } from '@/components/ui/textarea'
import type { ControllerCommand, ControllerView } from '../../../../shared/roan/controller'
import { formatRoanTime, utcDay } from '../../../../shared/roan/utc-time'

function ControllerNotice({ issue }: Pick<ControllerView, 'issue'>): React.JSX.Element | null {
  const t = useTranslate()
  if (!issue) {
    return null
  }
  const copy = {
    paused: t('roan.controlPaused', 'Paused. Checking who is in control.'),
    stale: t('roan.controlStale', 'Control changed. Checks and actions have stopped.'),
    busy: t('roan.controlBusy', 'The controller changed. Review the current seat first.'),
    access: t('roan.controlAccess', 'Check your project permissions and personal sign-in.'),
    connection: t('roan.controlConnection', 'Couldn’t verify control. Refresh to try again.'),
    conflict: t('roan.controlConflict', 'The brief changed. Review it and try again.'),
    brief: t(
      'roan.controlBriefError',
      'Couldn’t save the brief. Check its length and remove any secrets.'
    ),
    model: t(
      'roan.controlModelError',
      'AI is unavailable. Check your subscription sign-in and try again.'
    )
  }
  return (
    <p
      role="alert"
      className="rounded-md border border-status-warning-border bg-status-warning-background p-3 text-status-warning-foreground"
    >
      {copy[issue]}
    </p>
  )
}

export function ControllerPanel({
  view,
  send
}: {
  view: ControllerView
  send: (command: ControllerCommand) => void
}): React.JSX.Element {
  const t = useTranslate()
  const [confirm, setConfirm] = useState<number>()
  const [draft, setDraft] = useState('')
  const history = useRef<HTMLDivElement>(null)
  useEffect(() => {
    const pane = history.current
    if (pane) {
      pane.scrollTop = pane.scrollHeight
    }
  }, [view.messages.length])
  const active = view.state === 'active'
  const confirming = active && !view.mine && confirm === view.sequence
  const [today] = useState(() => utcDay(Date.now()))
  const time = (value?: string) => formatRoanTime(value, today)
  const available = view.state !== 'unknown' && view.state !== 'disabled'
  const status = view.mine
    ? t('roan.controlHere', 'In control here')
    : active
      ? t('roan.controlActive', 'Active')
      : view.state === 'expired'
        ? t('roan.controlExpired', 'Expired')
        : view.state === 'handed_over'
          ? t('roan.controlPassed', 'Handed over')
          : t('roan.controlVacant', 'Vacant')
  const device =
    view.client === 'pool'
      ? t('roan.computePool', 'Compute pool')
      : view.client === 'roan_ide'
        ? 'ROAN IDE'
        : view.client === 'claude_desktop'
          ? 'Claude Desktop'
          : undefined
  const facts = [
    [
      t('roan.controlOwner', 'Current controller'),
      active ? [view.member, device].filter(Boolean).join(' · ') : undefined
    ],
    [t('roan.model', 'Model'), active ? view.model : undefined],
    [t('roan.controlLast', 'Last check-in'), time(view.seen)],
    [t('roan.controlDeadline', 'Deadline'), time(view.deadline)],
    [t('roan.controlNext', 'Next check'), time(view.next)]
  ]
  return (
    <div className="min-h-0 space-y-4 overflow-y-auto scrollbar-sleek px-5 py-4 text-xs leading-5">
      <ControllerNotice issue={view.issue} />
      {view.state === 'disabled' && (
        <p role="status" className="py-8 text-center text-muted-foreground">
          {t('roan.controlDisabled', 'Controller handover is not enabled for this project.')}
        </p>
      )}
      {!available && view.busy && <p role="status">{t('roan.refreshing', 'Refreshing…')}</p>}
      {available && (
        <>
          <div className="flex flex-wrap items-center gap-2">
            <span
              className={
                active
                  ? 'rounded-full bg-status-success-background px-2 py-0.5 font-medium text-status-success'
                  : 'rounded-full bg-muted px-2 py-0.5 font-medium'
              }
            >
              {status}
            </span>
            <span className="text-muted-foreground">
              {t('roan.controlSequence', 'Handover {{n}}', { n: view.sequence })}
            </span>
            <div className="ml-auto flex gap-2">
              {view.mine ? (
                <>
                  <Button
                    size="xs"
                    variant="outline"
                    disabled={view.busy}
                    onClick={() => send({ kind: 'check' })}
                  >
                    {t('roan.controlCheck', 'Check now')}
                  </Button>
                  <Button size="xs" disabled={view.busy} onClick={() => send({ kind: 'handover' })}>
                    {t('roan.controlPass', 'Hand over')}
                  </Button>
                </>
              ) : (
                !confirming && (
                  <Button
                    size="xs"
                    disabled={view.busy}
                    onClick={() => {
                      if (active) {
                        setConfirm(view.sequence)
                      } else {
                        send({ kind: 'take' })
                      }
                    }}
                  >
                    {t('roan.controlTake', 'Take over')}
                  </Button>
                )
              )}
            </div>
          </div>
          <dl className="grid grid-cols-2 gap-x-4 gap-y-3 rounded-lg border bg-muted/30 p-3 sm:grid-cols-3">
            {facts.map(([name, value]) => (
              <div key={name}>
                <dt className="text-muted-foreground">{name}</dt>
                <dd className="font-medium wrap-anywhere tabular-nums">
                  {value || t('roan.controlEmpty', 'None yet')}
                </dd>
              </div>
            ))}
            <div>
              <dt className="text-muted-foreground">
                {t('roan.controlInterval', 'Check interval')}
              </dt>
              <dd className="flex items-center gap-1.5">
                <Input
                  type="number"
                  density="compact"
                  min={10}
                  max={60}
                  step={1}
                  key={view.minutes}
                  aria-label={t('roan.controlInterval', 'Check interval')}
                  disabled={view.busy}
                  defaultValue={view.minutes}
                  className="h-6 w-16"
                  onKeyDown={(event) => {
                    if (event.key === 'Enter') {
                      event.currentTarget.blur()
                    }
                  }}
                  onBlur={(event) => {
                    const field = event.currentTarget
                    if (!field.validity.valid || !field.value) {
                      field.value = String(view.minutes)
                    } else if (field.valueAsNumber !== view.minutes) {
                      send({ kind: 'interval', minutes: field.valueAsNumber })
                    }
                  }}
                />
                <span>{t('roan.controlMinutes', 'min (10 to 60)')}</span>
              </dd>
            </div>
          </dl>
          {confirming && (
            <div
              role="alert"
              className="space-y-2 rounded-lg border border-status-warning-border bg-status-warning-background p-3"
            >
              <p className="font-medium text-status-warning-foreground">
                {t(
                  'roan.controlConfirm',
                  '{{name}} is still in control. Taking over will stop their actions.',
                  { name: view.member ?? '' }
                )}
              </p>
              <div className="flex justify-end gap-2">
                <Button variant="outline" size="xs" onClick={() => setConfirm(undefined)}>
                  {t('roan.cancel', 'Cancel')}
                </Button>
                <Button
                  size="xs"
                  disabled={view.busy}
                  onClick={() => {
                    setConfirm(undefined)
                    send({ kind: 'take', confirmedSequence: confirm })
                  }}
                >
                  {t('roan.controlForce', 'Confirm takeover')}
                </Button>
              </div>
            </div>
          )}
          {view.awaiting && (
            <section
              role="alert"
              className="rounded-lg border border-status-warning-border bg-status-warning-background p-3"
            >
              <h3 className="flex items-center gap-1.5 font-semibold text-status-warning-foreground">
                <CircleAlert className="size-4" />
                {t('roan.controlAwaiting', 'Waiting for your decision')}
              </h3>
              <p className="mt-1 whitespace-pre-wrap wrap-anywhere">{view.awaiting}</p>
            </section>
          )}
          {view.goal && (
            <p className="wrap-anywhere">
              <span className="mr-3 text-muted-foreground">
                {t('roan.controlGoal', 'Project goal')}
              </span>
              {view.goal}
            </p>
          )}
          <section>
            <h3 className="mb-1 font-semibold">{t('roan.controlNote', 'Handover note')}</h3>
            <p className="max-h-28 overflow-y-auto scrollbar-sleek whitespace-pre-wrap text-muted-foreground wrap-anywhere">
              {view.note || t('roan.controlEmpty', 'None yet')}
            </p>
          </section>
          {(view.mine || view.messages.length > 0) && (
            <section className="space-y-3 border-t pt-3">
              <h3 className="font-semibold">{t('roan.controlChat', 'Controller conversation')}</h3>
              <div
                ref={history}
                role="log"
                className="max-h-56 space-y-3 overflow-y-auto scrollbar-sleek"
              >
                {view.messages.map((line) =>
                  line.role === 'switch' ? (
                    <p
                      key={line.id}
                      className="flex items-center justify-center gap-2 text-muted-foreground"
                    >
                      <ArrowRightLeft className="size-3.5" />
                      {t('roan.controlSwitched', 'Switched to {{model}}', { model: line.text })}
                    </p>
                  ) : (
                    <div
                      key={line.id}
                      className={
                        line.role === 'user'
                          ? 'ml-auto max-w-[85%] rounded-lg bg-muted px-3 py-2'
                          : ''
                      }
                    >
                      <span className="mr-2 text-muted-foreground tabular-nums">
                        {formatRoanTime(line.at, today)}
                      </span>
                      <span className="whitespace-pre-wrap wrap-anywhere">{line.text}</span>
                    </div>
                  )
                )}
              </div>
              {view.mine && (
                <div className="flex items-end gap-2">
                  <Textarea
                    rows={2}
                    className="min-h-12 resize-none"
                    value={draft}
                    maxLength={4000}
                    aria-label={t('roan.controlMessage', 'Message the controller')}
                    placeholder={t('roan.controlMessage', 'Message the controller')}
                    onChange={(event) => setDraft(event.target.value)}
                  />
                  <Button
                    size="sm"
                    disabled={view.busy || !draft.trim()}
                    onClick={() => {
                      send({ kind: 'message', text: draft })
                      setDraft('')
                    }}
                  >
                    {t('roan.send', 'Send')}
                  </Button>
                </div>
              )}
            </section>
          )}
          {view.busy && (
            <p className="text-muted-foreground" role="status">
              {t('roan.controlWorking', 'Working…')}
            </p>
          )}
          <p className="border-t pt-3 text-muted-foreground">
            {t(
              'roan.controlPolicy',
              'Uses Claude or GPT 6.3 Astra subscriptions. The controller can merge and publish. You decide on spending, shutdowns, deletions, keys and settings.'
            )}
          </p>
        </>
      )}
    </div>
  )
}
