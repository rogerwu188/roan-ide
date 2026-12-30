import { useTranslate } from '@/i18n/use-translate'
export function TerminalAccountNotice(): React.JSX.Element {
  const t = useTranslate()

  const notice = t(
    'roan.theTerminalCLIUsesItsOwnAccountAnd',
    'The terminal CLI uses its own account and settings and may use personal quota.'
  )
  return (
    <div
      className="min-h-6 shrink-0 break-words border-t border-border bg-background px-2 text-xs leading-6 text-muted-foreground"
      title={notice}
    >
      {notice}
    </div>
  )
}
