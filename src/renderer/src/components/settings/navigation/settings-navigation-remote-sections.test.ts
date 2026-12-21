import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'
import { buildSettingsNavigationMetadata } from './build-settings-navigation-metadata'
import { getSettingsSectionId } from './settings-navigation-foundations'
import { ROAN_WORKERS_SETTINGS_SECTION_ID } from './roan-workers-settings-section'
import { resolveSettingsSectionGroup } from '../page/settings-lazy-section-groups'

// ROAN-016：SSH 主机、远程服务器恢复为原生入口；算力池保留为独立分节，不再顶替 'ssh'。
function buildSections(isWebClient: boolean) {
  return buildSettingsNavigationMetadata({
    isMac: true,
    isWindows: false,
    isWebClient,
    repos: []
  })
}

describe('设置导航：SSH / 远程服务器 / 算力池', () => {
  it('桌面版同时有 SSH 主机、远程服务器与唯一的算力池入口', () => {
    const sections = buildSections(false)
    const ids = sections.map((section) => section.id)

    expect(ids).toContain('ssh')
    expect(ids).toContain('servers')
    expect(ids.filter((id) => id === ROAN_WORKERS_SETTINGS_SECTION_ID)).toHaveLength(1)
    expect(new Set(ids).size).toBe(ids.length)

    const ssh = sections.find((section) => section.id === 'ssh')!
    expect(ssh.group).toBe('remote')
    expect(ssh.title).not.toBe('算力池')
    expect(ssh.searchEntries.length).toBeGreaterThan(0)

    const servers = sections.find((section) => section.id === 'servers')!
    expect(servers.group).toBe('remote')
    expect(servers.searchEntries.length).toBeGreaterThan(0)

    const pools = sections.filter((section) => section.title === '算力池')
    expect(pools.map((section) => section.id)).toEqual([ROAN_WORKERS_SETTINGS_SECTION_ID])
    expect(pools[0].group).toBe('remote')
  })

  it('网页端不显示 SSH 主机与算力池，仍保留远程服务器', () => {
    const ids = buildSections(true).map((section) => section.id)
    expect(ids).toContain('servers')
    expect(ids).not.toContain('ssh')
    expect(ids).not.toContain(ROAN_WORKERS_SETTINGS_SECTION_ID)
  })

  it('pane:ssh 与 pane:servers 落到各自分节，并由远程分组渲染', () => {
    expect(getSettingsSectionId('ssh', null, new Map(), 'ssh')).toBe('ssh')
    expect(getSettingsSectionId('servers', null, new Map())).toBe('servers')
    for (const id of ['ssh', 'servers', ROAN_WORKERS_SETTINGS_SECTION_ID]) {
      expect(resolveSettingsSectionGroup(id)).toBe('remote-security')
    }
  })

  it('SSH 分节渲染原生 SshPane，算力池面板只出现在独立分节', () => {
    const source = readFileSync(
      new URL('../page/settings-remote-security-section-renderers.tsx', import.meta.url),
      'utf8'
    )
    const sshStart = source.indexOf('export function renderSshSettingsSection(')
    const poolStart = source.indexOf('export function renderRoanWorkersSettingsSection(')
    const nextStart = source.indexOf('export function renderDeveloperPermissionsSettingsSection(')
    expect(sshStart).toBeGreaterThan(-1)
    expect(poolStart).toBeGreaterThan(sshStart)
    expect(nextStart).toBeGreaterThan(poolStart)

    const sshRenderer = source.slice(sshStart, poolStart)
    expect(sshRenderer).toContain('<SshPane addTargetIntentSignal={model.sshHostAddIntentSignal} />')
    expect(sshRenderer).toContain('<SshHostsHeaderSlot />')
    expect(sshRenderer).not.toContain('RoanWorkersPanel')

    const poolRenderer = source.slice(poolStart, nextStart)
    expect(poolRenderer).toContain('<RoanWorkersPanel compact />')
    expect(source.match(/<RoanWorkersPanel\b/g)).toHaveLength(1)

    const groups = readFileSync(
      new URL('../page/settings-lazy-section-groups.tsx', import.meta.url),
      'utf8'
    )
    expect(groups).toContain('m.renderServersSettingsSection(context, t)')
    expect(groups).toContain('m.renderSshSettingsSection(context, t)')
    expect(groups).toContain('m.renderRoanWorkersSettingsSection(context, t)')
  })
})
