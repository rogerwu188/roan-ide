import { useEffect, useMemo, useRef, useState } from 'react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { useTranslate } from '@/i18n/use-translate'
import { reviewRoanYamlApproval } from '@/runtime/repo-hooks/ensure-hooks-confirmed'
import {
  isDesktopHookRepoTrusted,
  showRoanYamlReviewInspectionError
} from '@/runtime/repo-hooks/hook-script-confirmation'
import { useAppStore } from '@/store/index'
import { useAppStoreEntry, useAppStoreKey } from '@/store/use-app-store-keys'
import type { ExecutionHostId } from '../../../../../../shared/execution-host/execution-host'
import { SearchableSetting } from '../../section-layout/SearchableSetting'
import { searchKeywords } from '../../search/settings-search-keywords'
import { appStoreActions } from '@/store/actions'

type RoanYamlApprovalRowProps = {
  repoId: string
  hostId: ExecutionHostId
  hasSharedSetup: boolean
  forceVisible?: boolean
}

export async function requestSettingsRoanYamlApproval(
  repoId: string,
  scriptKind: 'setup' | 'archive',
  hostId: ExecutionHostId,
  signal: AbortSignal,
  onSettled: () => void,
  getState: () => ReturnType<typeof useAppStore.getState> = useAppStore.getState
): Promise<void> {
  try {
    const result = await reviewRoanYamlApproval(
      getState,
      repoId,
      scriptKind,
      hostId,
      'settings',
      undefined,
      signal
    )
    if (
      !signal.aborted &&
      result.decision === 'skip' &&
      result.skipReason === 'inspection-failed'
    ) {
      showRoanYamlReviewInspectionError()
    }
  } catch (error) {
    if (!signal.aborted) {
      console.error('Failed to review roan.yaml approval:', error)
      showRoanYamlReviewInspectionError()
    }
  } finally {
    if (!signal.aborted) {
      onSettled()
    }
  }
}

export function RoanYamlApprovalRow({
  repoId,
  hostId,
  hasSharedSetup,
  forceVisible = false
}: RoanYamlApprovalRowProps): React.JSX.Element {
  const t = useTranslate()
  const [pending, setPending] = useState(false)
  const abortRef = useRef<AbortController | null>(null)
  useEffect(
    () => () => {
      abortRef.current?.abort()
      abortRef.current = null
    },
    []
  )
  const repos = useAppStoreKey('repos')
  const projectGroups = useAppStoreKey('projectGroups')
  const repoTrust = useAppStoreEntry('trustedRoanHooks', repoId)
  // Why 'archive': folders require repo-wide trust for archive scripts, matching delete checks.
  const isApproved = useMemo(
    () =>
      isDesktopHookRepoTrusted(
        { repos, projectGroups, trustedRoanHooks: repoTrust ? { [repoId]: repoTrust } : {} },
        repoId,
        'workspace',
        'archive',
        hostId
      ),
    [repos, projectGroups, repoTrust, repoId, hostId]
  )
  const clearRoanHookTrustForRepo = appStoreActions.clearRoanHookTrustForRepo

  const title = t(
    'components.settings.RepositoryHooksSection.roanYamlApprovalTitle',
    'roan.yaml scripts'
  )
  const description = t(
    'components.settings.RepositoryHooksSection.roanYamlApprovalDescription',
    'Approve shared repository scripts to run without prompting.'
  )

  const handleApprove = (): void => {
    abortRef.current?.abort()
    const controller = new AbortController()
    abortRef.current = controller
    setPending(true)
    void requestSettingsRoanYamlApproval(
      repoId,
      hasSharedSetup ? 'setup' : 'archive',
      hostId,
      controller.signal,
      () => {
        if (abortRef.current === controller) {
          abortRef.current = null
          setPending(false)
        }
      }
    )
  }

  return (
    <SearchableSetting
      title={title}
      description={description}
      className="py-4"
      forceVisible={forceVisible}
      keywords={searchKeywords(
        [
          { key: 'auto.components.settings.repository.search.603c68b68c', fallback: 'roan.yaml' },
          {
            key: 'components.settings.RepositoryHooksSection.keywordApprove',
            fallback: 'approve'
          },
          {
            key: 'components.settings.RepositoryHooksSection.keywordApproval',
            fallback: 'approval'
          },
          { key: 'components.settings.RepositoryHooksSection.keywordTrust', fallback: 'trust' },
          { key: 'components.settings.RepositoryHooksSection.keywordRevoke', fallback: 'revoke' },
          {
            key: 'auto.components.settings.repository.search.8655e3387b',
            fallback: 'hooks',
            aliases: ['scripts']
          }
        ],
        t
      )}
    >
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="min-w-0 space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <h5 className="text-sm font-semibold">{title}</h5>
            {isApproved ? (
              <Badge variant="success">
                {t('components.settings.RepositoryHooksSection.roanYamlApproved', 'Approved')}
              </Badge>
            ) : (
              <Badge variant="warning">
                {t(
                  'components.settings.RepositoryHooksSection.roanYamlNeedsApproval',
                  'Needs approval'
                )}
              </Badge>
            )}
          </div>
          <p className="text-xs text-muted-foreground">{description}</p>
        </div>
        {isApproved ? (
          <Button
            type="button"
            variant="ghost"
            size="xs"
            onClick={() => clearRoanHookTrustForRepo(repoId)}
            aria-label={t(
              'components.settings.RepositoryHooksSection.revokeRoanYamlApprovalAria',
              'Revoke approval of roan.yaml scripts'
            )}
          >
            {t('components.settings.RepositoryHooksSection.revokeRoanYamlApproval', 'Revoke')}
          </Button>
        ) : (
          <Button
            type="button"
            variant="outline"
            size="xs"
            disabled={pending}
            onClick={handleApprove}
            aria-label={t(
              'components.settings.RepositoryHooksSection.approveRoanYamlAria',
              'Approve roan.yaml scripts'
            )}
          >
            {t('components.settings.RepositoryHooksSection.approveRoanYaml', 'Approve')}
          </Button>
        )}
      </div>
    </SearchableSetting>
  )
}
