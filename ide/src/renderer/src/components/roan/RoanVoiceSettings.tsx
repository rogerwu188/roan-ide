import { useEffect, useState } from 'react'
import { ChevronRight, Mic } from 'lucide-react'
import { useTranslate, type Translate } from '@/i18n/use-translate'
import { appStoreActions } from '@/store/actions'
import { useAppStoreKey } from '@/store/use-app-store-keys'
import type { SpeechModelManifest, SpeechModelState } from '../../../../shared/speech/speech-types'
import { openVoiceSettings } from '../dictation/dictation-toasts'
import { loadSpeechCatalog } from '../dictation/speech-model-update-check'
import { speechModelLabel } from '../settings/voice/speech-model-label'
import { Button } from '../ui/button'
import { Switch } from '../ui/switch'
import { roanUi } from './roan-ui-state'

function modelStatus(
  model: SpeechModelManifest,
  state: SpeechModelState | undefined,
  t: Translate
) {
  if (!state) {
    return t('components.settings.voice.workbench.checking', 'Checking model…')
  }
  if (model.provider !== 'local') {
    return state.status === 'ready'
      ? t('components.settings.voice.workbench.cloudReady', 'Cloud transcription configured')
      : t('components.settings.voice.workbench.configure', 'Set up cloud transcription')
  }
  if (state.needsUpdate) {
    return t('components.settings.voice.workbench.update', 'Update required')
  }
  switch (state.status) {
    case 'ready':
      return t('components.settings.voice.workbench.downloaded', 'Downloaded')
    case 'downloading':
      return t('components.settings.voice.workbench.downloading', 'Downloading {{percent}}%', {
        percent: Math.round((state.progress ?? 0) * 100)
      })
    case 'extracting':
      return t('auto.components.settings.VoicePane.61a16c8141', 'Extracting...')
    case 'error':
      return t('speechModelUpdate.pill.failed', 'Download stopped. Check your connection.')
    default:
      return t('components.settings.voice.workbench.missing', 'Not downloaded')
  }
}

export function RoanVoiceSettings(): React.JSX.Element {
  const t = useTranslate()
  const voice = useAppStoreKey('settings', (settings) => settings?.voice)
  const state = useAppStoreKey('modelStates', (states) =>
    states.find((s) => s.id === voice?.sttModel)
  )
  const [catalog, setCatalog] = useState<SpeechModelManifest[] | null>(null)
  const [pending, setPending] = useState(false)
  const title = t('auto.hooks.useSettingsNavigationMetadata.6a50cdcd7c', 'Voice')
  const model = catalog?.find((item) => item.id === voice?.sttModel)

  useEffect(() => {
    void loadSpeechCatalog().then(setCatalog)
    void appStoreActions.refreshModelStates()
    return window.api.speech.onDownloadProgress(() => void appStoreActions.refreshModelStates())
  }, [])

  function toggle(enabled: boolean): void {
    if (!voice || pending) return
    // As on a fresh install, the first recording asks for microphone access.
    setPending(true)
    appStoreActions.markFeatureTipsSeen(['voice-dictation'])
    void appStoreActions
      .updateSettings({ voice: { ...voice, enabled } })
      .finally(() => setPending(false))
  }

  return (
    <section className="space-y-2 rounded-lg border border-border p-4" aria-label={title}>
      <div className="flex items-center justify-between gap-3">
        <h3 className="flex items-center gap-1.5 text-xs font-semibold text-foreground">
          <Mic className="size-4" />
          {title}
        </h3>
        <Switch
          aria-label={title}
          checked={voice?.enabled === true}
          disabled={!voice || pending}
          onCheckedChange={toggle}
        />
      </div>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="text-xs text-muted-foreground" role="status">
          {model
            ? `${speechModelLabel(model, t)} · ${modelStatus(model, state, t)}`
            : !catalog
              ? t('components.settings.voice.workbench.checking', 'Checking model…')
              : catalog.length && !catalog.some((item) => item.provider === 'local')
                ? t('components.settings.voice.workbench.configure', 'Set up cloud transcription')
                : t('components.settings.voice.workbench.select', 'Select a speech model')}
        </span>
        <Button
          type="button"
          variant="outline"
          size="xs"
          onClick={() => {
            roanUi.closePanel()
            openVoiceSettings()
          }}
        >
          {t('components.settings.voice.workbench.manage', 'Manage models and shortcuts')}
          <ChevronRight className="size-3.5" />
        </Button>
      </div>
    </section>
  )
}
