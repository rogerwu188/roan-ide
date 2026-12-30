import { useAppStore } from '@/store/index'
import { isPairedWebClientWindow } from '@/app-shell/chrome/desktop-window-chrome'
import type { SpeechModelManifest, VoiceSettings } from '../../../../shared/speech/speech-types'
import {
  findSpeechModelUpdateTarget,
  isSpeechModelReady,
  type SpeechModelUpdateTarget
} from './speech-model-update-target'

// The catalog never changes while the app runs.
let catalogRequest: Promise<SpeechModelManifest[]> | null = null

export function loadSpeechCatalog(): Promise<SpeechModelManifest[]> {
  catalogRequest ??= Promise.resolve()
    // The paired web client's fallback resolves with nothing rather than a list.
    .then(async () => (await window.api.speech.getCatalog()) ?? [])
    .catch(() => {
      // Not cached, so the next press asks again.
      catalogRequest = null
      return []
    })
  return catalogRequest
}

type CheckedVoice = Pick<VoiceSettings, 'enabled' | 'sttModel'>

export type SpeechSetupResult = SpeechModelUpdateTarget | 'cloud-setup' | 'unavailable' | null

/** Check on demand. A missing key or failed check must not open the microphone. */
export async function checkSpeechModelUpdate(voice: CheckedVoice): Promise<SpeechSetupResult> {
  if (isPairedWebClientWindow()) {
    return null
  }
  try {
    const [catalog, states] = await Promise.all([
      loadSpeechCatalog(),
      window.api.speech.getModelStates()
    ])
    useAppStore.getState().setModelStates(states)
    const model = catalog.find((item) => item.id === voice.sttModel)
    if (!model) {
      return catalog.length && !catalog.some((m) => m.provider === 'local')
        ? 'cloud-setup'
        : 'unavailable'
    }
    if (isSpeechModelReady(states.find((item) => item.id === voice.sttModel))) {
      return null
    }
    return model.provider === 'local'
      ? findSpeechModelUpdateTarget(voice, catalog, states)
      : 'cloud-setup'
  } catch {
    return 'unavailable'
  }
}
