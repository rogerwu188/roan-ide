// @vitest-environment happy-dom
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { ProjectSecretBindingDialog } from './ProjectSecretBindingDialog'

afterEach(cleanup)

it('shows the bare reason when saving a binding fails across IPC', async () => {
  const onSave = vi
    .fn()
    .mockRejectedValue(
      new Error(
        "Error invoking remote method 'projects:setSecretBinding': Error: 1Password reference must start with op://"
      )
    )
  render(
    <ProjectSecretBindingDialog
      open
      mode="create"
      projectId="project-secrets"
      hostLabel="This device"
      hasExistingBinding={false}
      onOpenChange={vi.fn()}
      onSave={onSave}
      onRequestProviderSetup={vi.fn()}
    />
  )
  fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'API_KEY' } })
  fireEvent.click(screen.getByRole('button', { name: 'Add secret' }))
  expect(await screen.findByText('1Password reference must start with op://')).toBeTruthy()
  expect(screen.queryByText(/Error invoking remote method/)).toBeNull()
})

it('keeps a project secret draft on an outside click but still allows explicit cancellation', async () => {
  const onOpenChange = vi.fn()
  render(
    <ProjectSecretBindingDialog
      open
      mode="create"
      projectId="project-secrets"
      hostLabel="This device"
      hasExistingBinding={false}
      onOpenChange={onOpenChange}
      onSave={vi.fn()}
      onRequestProviderSetup={vi.fn()}
    />
  )
  const name = screen.getByLabelText('Name')
  fireEvent.change(name, { target: { value: 'NEW_KEY' } })
  // Radix registers the outside pointer listener on the next task.
  await new Promise((ready) => setTimeout(ready, 0))
  fireEvent.pointerDown(document.body, { pointerType: 'mouse', button: 0 })
  expect(onOpenChange).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
  expect(onOpenChange).toHaveBeenCalledWith(false)
})
