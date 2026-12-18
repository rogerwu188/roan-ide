import { translate } from '@/i18n/i18n'
import {
  NATIVE_CHAT_ROAN_STOP_COPY as COPY,
  type NativeChatRoanStopCopyId,
  type NativeChatRoanStopSay
} from '../../../../../../shared/native-chat/transcript/continuation/native-chat-roan-stop-words'

const PIECES: Record<NativeChatRoanStopCopyId, (machine: string | undefined) => string> = {
  update: (machine) =>
    translate('components.native-chat.notices.roanStopUpdate', COPY.update, { machine }),
  quit: (machine) =>
    translate('components.native-chat.notices.roanStopQuit', COPY.quit, { machine }),
  crash: (machine) =>
    translate('components.native-chat.notices.roanStopCrash', COPY.crash, { machine }),
  reboot: (machine) =>
    translate('components.native-chat.notices.roanStopReboot', COPY.reboot, { machine }),
  rebootUnnamed: () =>
    translate('components.native-chat.notices.roanStopRebootUnnamed', COPY.rebootUnnamed),
  remote: (machine) =>
    translate('components.native-chat.notices.roanStopRemote', COPY.remote, { machine }),
  canContinue: () =>
    translate('components.native-chat.notices.roanStopCanContinue', COPY.canContinue),
  unnamedServer: () =>
    translate('components.native-chat.notices.roanStopUnnamedServer', COPY.unnamedServer)
}

export const sayNativeChatRoanStopTranslated: NativeChatRoanStopSay = (id, machine) =>
  PIECES[id](machine)
