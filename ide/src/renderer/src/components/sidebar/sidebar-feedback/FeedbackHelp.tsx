import { useTranslate } from '@/i18n/use-translate'
import type { JSX } from 'react'

export function FeedbackHelp(): JSX.Element {
  const t = useTranslate()

  return (
    <dl className="space-y-2 pb-2 text-xs leading-relaxed break-words text-muted-foreground">
      <div>
        <dt className="font-medium text-foreground">
          {t('roan.reportAnIssue', 'Report an issue')}
        </dt>
        <dd>
          {t(
            'roan.includeYourOSIDEVersionStepsAndActual',
            'Include your OS, IDE version, steps and actual result.'
          )}
        </dd>
      </div>
      <div>
        <dt className="font-medium text-foreground">
          {t('roan.suggestAnImprovement', 'Suggest an improvement')}
        </dt>
        <dd>
          {t(
            'roan.describeYourGoalWhatGotInTheWay',
            'Describe your goal, what got in the way and what would help.'
          )}
        </dd>
      </div>
      <div>
        <dt className="font-medium text-foreground">{t('roan.beforeSending', 'Before sending')}</dt>
        <dd>
          {t(
            'roan.hideKeysAccountDetailsAndPrivateCodeIn',
            'Hide keys, account details and private code in text and screenshots before sharing with support.'
          )}
        </dd>
      </div>
    </dl>
  )
}
