// @vitest-environment happy-dom
import { act, cleanup, renderHook } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { getRoanUiState, roanUi } from '@/components/roan/roan-ui-state'
import { useTabAgentMenuLaunch } from './use-tab-agent-menu-launch'

const { launch } = vi.hoisted(() => ({ launch: vi.fn() }))
vi.mock('@/lib/agent-session/launch/new-tab/launch-agent-in-new-tab', () => ({
  launchAgentInNewTabWithOutcome: launch
}))

afterEach(() => {
  cleanup()
  launch.mockReset()
  roanUi.resetAccount()
})

it.each(['claude', 'codex'] as const)(
  'opens the selected %s chat in the current group',
  (agent) => {
    const focus = vi.fn()
    launch.mockReturnValue({ surface: { kind: 'local-chat', tabId: 'example-chat' } })
    const { result } = renderHook(() =>
      useTabAgentMenuLaunch({
        worktreeId: 'repo',
        groupId: 'group',
        launchSource: 'tab_bar_quick_launch',
        onFocusChat: focus,
        onFocusTerminal: () => {
          throw new Error('Unexpected terminal launch')
        }
      })
    )
    act(() => {
      expect(result.current({ kind: 'chat', agent })).toBe(true)
    })
    expect(launch).toHaveBeenCalledWith(
      expect.objectContaining({
        requestedSurface: 'chat',
        agent,
        worktreeId: 'repo',
        groupId: 'group'
      })
    )
    expect(focus).toHaveBeenCalledWith('example-chat')
    expect(getRoanUiState()).toMatchObject({ panelOpen: false, poolEntry: null })
    expect(result.current({ kind: 'chat-unavailable', agent, reason: 'ssh' })).toBe(false)
    expect(launch).toHaveBeenCalledTimes(1)
  }
)
