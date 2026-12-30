import type * as core from './runtime-environment-managed-roand-operations'
import { submitEnvironmentStoreCommand } from './runtime-environment-store-worker-client'

export async function addManagedRoandEnvironment(
  ...args: Parameters<typeof core.addManagedRoandEnvironment>
): Promise<ReturnType<typeof core.addManagedRoandEnvironment>> {
  const reply = await submitEnvironmentStoreCommand({
    operation: 'addManagedRoandEnvironment',
    args
  })
  if (reply.operation !== 'addManagedRoandEnvironment') {
    throw new Error('Unexpected environment store response')
  }
  return reply.value
}

export async function removeManagedRoandEnvironment(
  ...args: Parameters<typeof core.removeManagedRoandEnvironment>
): Promise<ReturnType<typeof core.removeManagedRoandEnvironment>> {
  const reply = await submitEnvironmentStoreCommand({
    operation: 'removeManagedRoandEnvironment',
    args
  })
  if (reply.operation !== 'removeManagedRoandEnvironment') {
    throw new Error('Unexpected environment store response')
  }
  return reply.value
}

export async function refreshManagedRoandPairing(
  ...args: Parameters<typeof core.refreshManagedRoandPairing>
): Promise<ReturnType<typeof core.refreshManagedRoandPairing>> {
  const reply = await submitEnvironmentStoreCommand({
    operation: 'refreshManagedRoandPairing',
    args
  })
  if (reply.operation !== 'refreshManagedRoandPairing') {
    throw new Error('Unexpected environment store response')
  }
  return reply.value
}

export async function moveManagedRoandLocalPort(
  ...args: Parameters<typeof core.moveManagedRoandLocalPort>
): Promise<ReturnType<typeof core.moveManagedRoandLocalPort>> {
  const reply = await submitEnvironmentStoreCommand({
    operation: 'moveManagedRoandLocalPort',
    args
  })
  if (reply.operation !== 'moveManagedRoandLocalPort') {
    throw new Error('Unexpected environment store response')
  }
  return reply.value
}

export async function recordManagedRoandMigration(
  ...args: Parameters<typeof core.recordManagedRoandMigration>
): Promise<ReturnType<typeof core.recordManagedRoandMigration>> {
  const reply = await submitEnvironmentStoreCommand({
    operation: 'recordManagedRoandMigration',
    args
  })
  if (reply.operation !== 'recordManagedRoandMigration') {
    throw new Error('Unexpected environment store response')
  }
  return reply.value
}
