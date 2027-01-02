import { useRef, useState } from 'react'
import { GitPullRequestCreate } from 'lucide-react'
import { toast } from 'sonner'
import { appStoreActions } from '@/store/actions'
import { useWorktreesForRepo } from '@/store/slices/worktrees/listing/use-worktree-catalog'
import { useTranslate } from '@/i18n/use-translate'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogTrigger
} from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Textarea } from '@/components/ui/textarea'
import { Checkbox } from '@/components/ui/checkbox'
import {
  localizedCreateFailure,
  localizedCreateException
} from '@/components/right-sidebar/hosted-review/provider-actions/hosted-review-create-failure-copy'
import {
  normalizeHostedReviewHeadRef,
  normalizeHostedReviewBaseRef,
  hostedReviewBaseMatchesHead
} from '../../../../../shared/source-control/hosted-review/hosted-review-refs'
import { openAppHttpLink } from '@/lib/browser/navigation/app-http-link-open'

export function NewPullRequest({
  repoId,
  repoPath,
  base
}: {
  repoId: string
  repoPath: string
  base?: string | null
}) {
  const t = useTranslate()
  const trees = useWorktreesForRepo(repoId).filter(
    (w) => w.branch && !w.runtimeOwnerEnvironmentId && !w.removing && !w.isBare && !w.prunable
  )
  const [open, setOpen] = useState(false)
  const [target, setTarget] = useState(base ?? '')
  const [source, setSource] = useState('')
  const [title, setTitle] = useState('')
  const [body, setBody] = useState('')
  const [draft, setDraft] = useState(false)
  const [busy, setBusy] = useState(false)
  const submitting = useRef(false)
  const selected = trees.find((w) => w.id === source)
  const name = t('newReview.create', 'New pull request')
  const valid =
    !!selected &&
    !!title.trim() &&
    !!target.trim() &&
    !hostedReviewBaseMatchesHead(target, selected.branch)
  async function create() {
    if (!valid || !selected || submitting.current) {
      return
    }
    submitting.current = true
    setBusy(true)
    try {
      const result = await appStoreActions.createHostedReview(repoPath, {
        repoId,
        provider: 'github',
        base: normalizeHostedReviewBaseRef(target),
        head: normalizeHostedReviewHeadRef(selected.branch),
        title: title.trim(),
        body,
        draft,
        worktreePath: selected.path,
        useTemplate: false
      })
      if (!result.ok) {
        toast.error(localizedCreateFailure(result, 'github'))
        return
      }
      setOpen(false)
      setBody('')
      setTitle('')
      setSource('')
      setDraft(false)
      toast.success(`${t('newReview.created', 'Pull request created')} #${result.number}`, {
        action: {
          label: t('newReview.open', 'Open'),
          onClick: () => openAppHttpLink(result.url, { destination: 'system' })
        }
      })
    } catch (err) {
      toast.error(localizedCreateException(err, name))
    } finally {
      setBusy(false)
      submitting.current = false
    }
  }
  if (!trees.length) {
    return null
  }
  return (
    <Dialog
      open={open}
      onOpenChange={(value) => {
        if (!busy) {
          setOpen(value)
        }
      }}
    >
      <DialogTrigger asChild>
        <Button variant="outline" size="toolbar" aria-label={name} title={name}>
          <GitPullRequestCreate className="size-3.5" />
          <span className="@max-xl:hidden">{name}</span>
        </Button>
      </DialogTrigger>
      <DialogContent aria-describedby={undefined}>
        <DialogHeader>
          <DialogTitle>{name}</DialogTitle>
        </DialogHeader>
        <form
          className="grid gap-4"
          onSubmit={(e) => {
            e.preventDefault()
            void create()
          }}
        >
          <fieldset disabled={busy} className="grid min-w-0 gap-3">
            <div className="grid grid-cols-2 gap-3">
              <label className="grid gap-1 text-xs">
                {t('newReview.from', 'Source branch')}
                <select
                  className="h-9 min-w-0 rounded-md border bg-background px-2 text-sm"
                  value={source}
                  onChange={(e) => setSource(e.target.value)}
                >
                  <option disabled value="">
                    —
                  </option>
                  {trees.map((w) => (
                    <option key={w.id} value={w.id}>
                      {normalizeHostedReviewHeadRef(w.branch)}
                    </option>
                  ))}
                </select>
              </label>
              <label className="grid gap-1 text-xs">
                {t('newReview.into', 'Target branch')}
                <Input value={target} onChange={(e) => setTarget(e.target.value)} />
              </label>
            </div>
            <Input
              aria-label={t('newReview.title', 'Title')}
              placeholder={t('newReview.title', 'Title')}
              value={title}
              onChange={(e) => setTitle(e.target.value)}
            />
            <Textarea
              rows={5}
              placeholder={t('newReview.body', 'Description')}
              aria-label={t('newReview.body', 'Description')}
              value={body}
              onChange={(e) => setBody(e.target.value)}
            />
            <label className="flex items-center gap-2 text-sm">
              <Checkbox checked={draft} onCheckedChange={(v) => setDraft(v === true)} />
              {t('newReview.draft', 'Create as draft')}
            </label>
          </fieldset>
          <Button type="submit" className="justify-self-end" disabled={busy || !valid}>
            {name}
          </Button>
        </form>
      </DialogContent>
    </Dialog>
  )
}
