import type {
  SpeechModelManifest,
  SpeechModelState,
  VoiceSettings
} from '../../../../../shared/speech/speech-types'
import {
  dictationShortcutMode,
  dictationShortcutModeSettings,
  type DictationShortcutMode
} from '../../../../../shared/speech/dictation/dictation-shortcut-mode'
import { ShortcutKeyCombo } from '@/components/ui/ShortcutKeyCombo'
import { useShortcutKeyDetails, useShortcutLabel } from '@/lib/keyboard/useShortcutLabel'
import { useTranslate, type Translate } from '@/i18n/use-translate'
import { localizeUnassignedDisplay } from '@/i18n/unassigned-label'
import { Button } from '../../ui/button'
import { Switch } from '../../ui/switch'
import { SettingsRow, SettingsSegmentedControl } from '../form-controls/SettingsFormControls'
import { SettingsGroup } from '../section-layout/SettingsGroup'
import { isSpeechModelDownloading } from './voice-speech-model-rows'
import { speechModelLabel } from './speech-model-label'
import { VOICE_SETTING_ANCHORS } from './voice-pane-search'
import { appStoreActions } from '@/store/actions'

type VoiceDictationSettingsProps = {
  voiceSettings: VoiceSettings
  /** False until main sends the catalog; the status waits so it never claims there is no model. */
  catalogLoaded: boolean
  localSupported: boolean
  cloudEndpoint: string | null
  selectedModel: SpeechModelManifest | undefined
  selectedState: SpeechModelState | undefined
  permissionPending: boolean
  onToggleVoiceDictation: () => void
  onUpdateVoiceSettings: (updates: Partial<VoiceSettings>) => void
}

/** What the Dictation switch row says: what to do next, or how to dictate. */
function dictationStatus(
  { voiceSettings, selectedModel, selectedState, localSupported }: VoiceDictationSettingsProps,
  shortcut: string,
  t: Translate
): string {
  const model = selectedModel ? speechModelLabel(selectedModel, t) : ''
  if (!localSupported && selectedState?.status !== 'ready') {
    return t(
      'components.settings.voice.dictation.cloudOnly',
      'This device needs cloud transcription. Configure OpenAI or a compatible service below.'
    )
  }
  if (selectedModel && selectedModel.provider !== 'local' && selectedState?.status !== 'ready') {
    return t(
      'components.settings.voice.dictation.configureCloud',
      'Set up OpenAI or a compatible transcription service in Settings > Voice before recording.'
    )
  }
  if (selectedModel && selectedState?.needsUpdate) {
    return t(
      'components.settings.voice.dictation.needsUpdate',
      'Update {{model}} below to keep dictating.',
      {
        model
      }
    )
  }
  if (isSpeechModelDownloading(selectedState)) {
    return t(
      'components.settings.voice.dictation.downloading',
      'Works once {{model}} finishes downloading.',
      { model }
    )
  }
  if (selectedState?.status === 'error') {
    return t('speechModelUpdate.pill.failed', 'Download stopped. Check your connection.')
  }
  if (selectedModel && selectedState?.status !== 'ready') {
    return t(
      'components.settings.voice.dictation.firstDownload',
      '{{model}} ({{size}} MB) is not installed. Click the microphone to download it.',
      { model, size: Math.round((selectedModel.sizeBytes ?? 0) / 1_000_000) }
    )
  }
  if (!selectedModel) {
    return t(
      'components.settings.voice.dictation.noModel',
      'Download a speech model below to start. It runs on this computer, so your audio stays here.'
    )
  }
  if (voiceSettings.enabled && selectedModel.provider === 'local') {
    return t(
      'components.settings.voice.dictation.installed',
      '{{model}} is installed. Click the microphone or press {{shortcut}} to dictate.',
      { model, shortcut }
    )
  }
  return voiceSettings.enabled
    ? t('components.settings.voice.dictation.ready', 'Press {{shortcut}} in any pane.', {
        shortcut
      })
    : t(
        'components.settings.voice.dictation.off',
        'Turn on to dictate with {{shortcut}} in any pane.',
        {
          shortcut
        }
      )
}

export function VoiceDictationSettings(props: VoiceDictationSettingsProps): React.JSX.Element {
  const { voiceSettings, permissionPending, onToggleVoiceDictation, onUpdateVoiceSettings } = props
  const t = useTranslate()
  const openSettingsTarget = appStoreActions.openSettingsTarget
  const shortcut = localizeUnassignedDisplay(useShortcutLabel('voice.dictation'))
  const shortcutKeys = useShortcutKeyDetails('voice.dictation')
  const mode = dictationShortcutMode(voiceSettings)
  const dictationLabel = t('components.settings.voice.dictation.label', 'Dictation')
  const local = props.selectedModel?.provider === 'local'
  const audioNotice = local
    ? t(
        'components.settings.voice.dictation.localAudio',
        'SenseVoice is the default. Audio is processed on this device only.'
      )
    : props.cloudEndpoint
      ? t('components.settings.voice.dictation.cloudAudio', 'Audio will be sent to {{url}}', {
          url: props.cloudEndpoint
        })
      : null
  const modeLabel = t('components.settings.voice.mode.label', 'Mode')
  const modeDescription = {
    auto: t(
      'components.settings.voice.mode.auto',
      'Tap {{shortcut}} to start and stop, or hold it while you talk.',
      { shortcut }
    ),
    hold: t('components.settings.voice.mode.hold', 'Talk while you hold {{shortcut}}.', {
      shortcut
    }),
    toggle: t(
      'components.settings.voice.mode.toggle',
      'Press {{shortcut}} to start, and again to stop.',
      { shortcut }
    )
  }[mode]

  return (
    <SettingsGroup>
      <SettingsRow
        label={dictationLabel}
        description={props.catalogLoaded ? dictationStatus(props, shortcut, t) : undefined}
        note={
          audioNotice && (
            <p className="select-text text-xs text-muted-foreground [overflow-wrap:anywhere]">
              {audioNotice}
            </p>
          )
        }
        control={
          <Switch
            checked={voiceSettings.enabled}
            aria-label={dictationLabel}
            aria-busy={permissionPending}
            disabled={permissionPending}
            onCheckedChange={onToggleVoiceDictation}
            className="disabled:cursor-wait disabled:opacity-70"
          />
        }
      />
      <SettingsRow
        label={t('components.settings.voice.input.shortcut', 'Shortcut')}
        control={
          <div className="flex items-center gap-2">
            <ShortcutKeyCombo keys={shortcutKeys.keys} doubleTap={shortcutKeys.doubleTap} />
            <Button
              variant="ghost"
              size="xs"
              onClick={() => openSettingsTarget({ pane: 'shortcuts', repoId: null })}
            >
              {t('components.settings.voice.input.changeShortcut', 'Change')}
            </Button>
          </div>
        }
      />
      <SettingsRow
        id={VOICE_SETTING_ANCHORS.mode}
        label={modeLabel}
        description={modeDescription}
        control={
          <SettingsSegmentedControl<DictationShortcutMode>
            size="sm"
            value={mode}
            onChange={(next) => onUpdateVoiceSettings(dictationShortcutModeSettings(next))}
            ariaLabel={t('auto.components.settings.VoicePane.ba4a900d1d', 'Dictation Mode')}
            options={[
              {
                value: 'auto',
                label: t('auto.components.settings.VoicePane.dictationModeAuto', 'Auto')
              },
              { value: 'hold', label: t('auto.components.settings.VoicePane.174da92062', 'Hold') },
              {
                value: 'toggle',
                label: t('auto.components.settings.VoicePane.118b3c2dee', 'Toggle')
              }
            ]}
          />
        }
      />
    </SettingsGroup>
  )
}
