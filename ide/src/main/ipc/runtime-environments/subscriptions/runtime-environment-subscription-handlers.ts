import { guardRoanRpc } from '../../../roan/roan-native-guard'
import { ipcMain } from 'electron'
import { registerRuntimeEnvironmentSubscriptionControls } from './runtime-environment-binary-payload'
import {
  runtimeEnvironmentSubscriptionId,
  type RuntimeEnvironmentSubscribeArgs,
  type RuntimeEnvironmentSubscriptionHandlerDependencies
} from './runtime-environment-subscription-setup'
import { isHostWindowDocument } from '../teammate-view/teammate-view-channel'
import { openTeammateViewSubscription } from '../teammate-view/teammate-view-window-subscription'
import { isTeammateViewSelector } from '../../../bots/team-share/teammate-view-caller'
import { subscribeRuntimeEnvironmentForDocument } from './runtime-environment-document-subscription'
import { electronDocumentEndpoint } from '../../../backend-desktop/electron-document-endpoint'

export function registerRuntimeEnvironmentSubscriptionHandlers(
  args: RuntimeEnvironmentSubscriptionHandlerDependencies
): void {
  ipcMain.handle(
    'runtimeEnvironments:subscribe',
    async (event, subscribe: RuntimeEnvironmentSubscribeArgs) => {
      const permission = guardRoanRpc(subscribe.method, subscribe.params, true)
      if (permission) {
        await permission
      }
      return isTeammateViewSelector(subscribe.selector)
        ? openTeammateViewSubscription(
            electronDocumentEndpoint(event),
            { ...subscribe, subscriptionId: runtimeEnvironmentSubscriptionId(subscribe) },
            isHostWindowDocument(event),
            args.remoteRuntimeSubscriptions
          )
        : subscribeRuntimeEnvironmentForDocument(args, electronDocumentEndpoint(event), subscribe)
    }
  )
  registerRuntimeEnvironmentSubscriptionControls(
    args.pendingSubscriptions,
    args.remoteRuntimeSubscriptions
  )
}
