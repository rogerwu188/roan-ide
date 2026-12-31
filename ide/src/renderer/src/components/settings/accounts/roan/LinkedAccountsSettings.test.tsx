// @vitest-environment happy-dom
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { act } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { TooltipProvider } from '@/components/ui/tooltip'
import { CONNECTOR_SIGN_IN_ON_PHONE_RUNTIME_CAPABILITY } from '../../../../../../shared/bot-runtime-capabilities'
import type { ConnectorLink } from '../../../../../../shared/connectors/connector-links-contract'
import { toRuntimeExecutionHostId } from '../../../../../../shared/execution-host/execution-host'
import { replaceRuntimeEnvironmentRevisions } from '@/runtime/rpc/environment-revisions/runtime-environment-revision'
import { createCompatibleRuntimeStatusResponse } from '@/runtime/rpc/testing/runtime-compatibility-test-fixture'
import { LinkedAccountsSettings } from './LinkedAccountsSettings'
import { installSharedBotHostCatalog } from '@/runtime/hosts/shared-bot-hosts/shared-bot-host-catalog'

const mocks = vi.hoisted(() => ({ call: vi.fn(), readStatus: vi.fn() }))
vi.mock('@/runtime/rpc/calls/runtime-rpc-call', () => ({ callRuntimeRpc: mocks.call }))
vi.mock('@/runtime/rpc/compatibility/runtime-compatibility-probe', () => ({
  getRuntimeEnvironmentStatus: mocks.readStatus
}))

const LINKS: ConnectorLink[] = [
  {
    source: 'slack',
    workspaceId: 'T1',
    workspaceName: 'Northwind',
    userId: 'U1',
    name: 'Mara',
    linkedAt: 1
  },
  {
    source: 'discord',
    workspaceId: 'T2',
    workspaceName: 'Acme Partners',
    userId: 'U2',
    name: 'mara',
    linkedAt: 2
  },
  {
    source: 'github',
    workspaceId: 'github.com',
    workspaceName: '',
    userId: '7',
    name: 'mara-lin',
    linkedAt: 3
  }
]
const SERVER = toRuntimeExecutionHostId('env_lab')

let uninstallCatalog = (): void => {}

/** This account's ROAN IDE Cloud, as main reports whether it takes shares. */
async function cloudTakesShares(sharing: boolean): Promise<void> {
  uninstallCatalog()
  Reflect.set(window, 'api', {
    sharedBotHosts: {
      list: async () => ({ hosts: [], sharing }),
      onChanged: () => () => {}
    }
  })
  await act(async () => {
    uninstallCatalog = installSharedBotHostCatalog()
  })
}

beforeEach(async () => {
  replaceRuntimeEnvironmentRevisions([{ id: 'env_lab', createdAt: 1, pairingRevision: 4 }])
  mocks.readStatus.mockResolvedValue({
    ...createCompatibleRuntimeStatusResponse('env_lab').result,
    capabilities: [CONNECTOR_SIGN_IN_ON_PHONE_RUNTIME_CAPABILITY]
  })
  await cloudTakesShares(true)
})

afterEach(() => {
  cleanup()
  mocks.call.mockReset()
  uninstallCatalog()
  Reflect.deleteProperty(window, 'api')
})

/** The server answers its links list and unlinks; other connector reads fail quietly. */
function serve(): { method: string; params: unknown }[] {
  const asked: { method: string; params: unknown }[] = []
  mocks.call.mockImplementation(async (target: unknown, method: string, params: unknown) => {
    expect(target).toEqual({ kind: 'environment', environmentId: 'env_lab' })
    asked.push({ method, params })
    if (method === 'bots.links.list') {
      return { ok: true, value: { links: LINKS } }
    }
    return method === 'bots.links.unlink' ? { ok: true } : { ok: false, error: 'failed' }
  })
  return asked
}

function show(): void {
  render(
    <TooltipProvider>
      <LinkedAccountsSettings hostId={SERVER} hostName="Lab server" />
    </TooltipProvider>
  )
}

describe('Linked accounts', () => {
  it('stays hidden, and asks nothing, on a cloud that doesn’t take shares', async () => {
    serve()
    await cloudTakesShares(false)
    show()
    await act(async () => {})
    expect(screen.queryByText('Linked accounts')).toBeNull()
    expect(mocks.call).not.toHaveBeenCalled()
  })

  it('hides stored Slack and Discord links without unlinking them from a paired host', async () => {
    const asked = serve()
    show()
    expect(await screen.findByText('mara-lin')).toBeTruthy()
    expect(screen.queryByText(/Northwind|Acme Partners|Slack|Discord/)).toBeNull()
    expect(screen.getAllByRole('button', { name: 'Unlink' })).toHaveLength(1)
    expect(asked.some(({ method }) => method === 'bots.links.unlink')).toBe(false)
  })

  it('unlinks only the visible account after confirmation', async () => {
    const asked = serve()
    show()
    fireEvent.click(await screen.findByRole('button', { name: 'Unlink' }))
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText('Unlink mara-lin on GitHub?')).toBeTruthy()
    expect(asked.some(({ method }) => method === 'bots.links.unlink')).toBe(false)
    fireEvent.click(within(dialog).getByRole('button', { name: 'Unlink' }))
    await waitFor(() =>
      expect(asked).toContainEqual({
        method: 'bots.links.unlink',
        params: { source: 'github', workspaceId: 'github.com', userId: '7' }
      })
    )
  })

  it('offers GitHub and Linear without asking the server to enable Discord', async () => {
    const asked = serve()
    show()
    await screen.findByText('mara-lin')
    fireEvent.keyDown(screen.getByRole('button', { name: 'Link account' }), { key: 'Enter' })
    const items = await screen.findAllByRole('menuitem')
    expect(items.map((item) => item.textContent)).toEqual(['GitHubAnother account', 'Linear'])
    expect(asked.some(({ method }) => method === 'bots.discord.state')).toBe(false)
  })
})
