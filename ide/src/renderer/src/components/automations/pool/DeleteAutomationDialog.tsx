import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle
} from '@/components/ui/dialog'
import { DialogCancel } from '@/components/ui/dialog-parts'
import { useTranslate } from '@/i18n/use-translate'
import type { PoolAutomation } from '../../../../../shared/roan/automations'

export function DeleteAutomationDialog({
  plan,
  error,
  busy,
  close,
  confirm
}: {
  plan: PoolAutomation
  error: string
  busy: boolean
  close: () => void
  confirm: () => void
}) {
  const t = useTranslate()
  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open && !busy) {
          close()
        }
      }}
    >
      <DialogContent size="confirm" busy={busy} initialFocus="cancel">
        <DialogHeader>
          <DialogTitle>
            {t('poolAutomation.confirm', 'Delete “{{name}}”?', { name: plan.name })}
          </DialogTitle>
          <DialogDescription>
            {t(
              'poolAutomation.deleteHint',
              'Future runs will stop. Existing tasks and run history will be kept.'
            )}
          </DialogDescription>
        </DialogHeader>
        {error && (
          <div role="alert" className="text-sm text-destructive">
            {error}
          </div>
        )}
        <DialogFooter>
          <DialogCancel />
          <Button variant="destructive" disabled={busy} onClick={confirm}>
            {t('roan.delete', 'Delete')}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
