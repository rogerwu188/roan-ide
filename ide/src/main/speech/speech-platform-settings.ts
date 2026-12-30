import { getDefaultVoiceSettings } from '../../shared/roan-profiles/constants'
import type { Store } from '../persistence/loading-store/store'
import { getCatalogModel, SPEECH_MODEL_CATALOG } from './model-catalog'
import { getSupportedSpeechModelSelection } from './speech-platform-support'

export function reconcileUnsupportedSpeechSettings(
  store: Store,
  platform: NodeJS.Platform = process.platform,
  architecture: string = process.arch
): boolean {
  const currentVoice = store.getSettings().voice ?? getDefaultVoiceSettings()
  const selectedModelId = getSupportedSpeechModelSelection(
    currentVoice.sttModel,
    SPEECH_MODEL_CATALOG,
    platform,
    architecture
  )
  // New profiles default to cloud setup here. For a profile brought from another host,
  // offer the cloud tab without silently using an old API key for a local selection.
  if (!selectedModelId && getCatalogModel(currentVoice.sttModel)?.provider === 'local') {
    return false
  }
  if (selectedModelId === currentVoice.sttModel) {
    return false
  }
  store.updateSettings(
    { voice: { ...currentVoice, sttModel: selectedModelId } },
    { notifyListeners: true }
  )
  return true
}
