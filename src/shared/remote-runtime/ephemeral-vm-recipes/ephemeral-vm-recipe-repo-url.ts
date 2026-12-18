import { stripCredentialsFromMessage } from '../../git/remotes/git-remote-error'
import type { RoanVmRecipe } from '../../workspace-setup/roan-yaml-hook-types'

export function getProvisionedRootRecipeRepoUrl(
  checkoutMode: RoanVmRecipe['checkoutMode'],
  remoteUrl: string | undefined
): string | undefined {
  if (checkoutMode !== 'provisioned-root' || !remoteUrl) {
    return undefined
  }
  return stripCredentialsFromMessage(remoteUrl)
}
