// @vitest-environment happy-dom
import { cleanup, render } from '@testing-library/react'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { afterEach, describe, expect, it } from 'vitest'
import { MobileInstallUnavailableNotice } from './MobileInstallUnavailableNotice'

afterEach(() => cleanup())

const FORBIDDEN_TARGETS_OR_SECRETS =
  /6766130217|apps\.apple\.com|\/v1\/ide\/downloads|roan:\/\/|pairing=|data:image|https?:\/\//i

const sourcePath = (relative: string): string => fileURLToPath(new URL(relative, import.meta.url))

const SHARE_SECTION_SOURCE = readFileSync(
  sourcePath('../settings/runtime-environments/pairing/runtime-share-computer-section.tsx'),
  'utf8'
)
const GENERATOR_FORM_SOURCE = readFileSync(
  sourcePath('../settings/runtime-environments/pairing/RuntimePairingGeneratorForm.tsx'),
  'utf8'
)
const EN_CATALOG: unknown = JSON.parse(
  readFileSync(sourcePath('../../i18n/locales/en.json'), 'utf8')
)

function enValue(key: string): string {
  let node: unknown = EN_CATALOG
  for (const part of key.split('.')) {
    const child =
      typeof node === 'object' && node !== null
        ? Object.getOwnPropertyDescriptor(node, part)?.value
        : undefined
    node = child
  }
  if (typeof node !== 'string') {
    throw new Error(`en.json is missing ${key}`)
  }
  return node
}

describe('MobileInstallUnavailableNotice', () => {
  it('shows a short iOS notice and puts longer alternatives in expandable help', () => {
    const { container, getByText } = render(
      <MobileInstallUnavailableNotice platforms={['ios']} />
    )
    const text = container.textContent ?? ''

    expect(getByText('No official ROAN IDE Mobile app for iOS yet')).not.toBeNull()
    expect(
      getByText('Don’t scan with other apps. Already have a compatible client? Continue to pair.')
    ).not.toBeNull()

    const details = container.querySelector('details')
    expect(details).not.toBeNull()
    expect(details?.hasAttribute('open')).toBe(false)
    expect(container.querySelector('summary')?.textContent).toBe('Other ways to use ROAN')

    expect(text).toContain('ROAN IDE desktop app')
    expect(text).toContain('ROAN OS workbench')
    expect(text).toContain('not remote control')
    expect(text).toContain('Remote ROAN IDE servers')
    expect(text).toContain('Another device')
    expect(text).toContain('Create link')
    expect(text).toContain('Browser link')
    expect(text).toContain('mobile pairing codes can’t replace it')
    expect(text).toContain('trusted devices you use yourself')
    expect(text).toContain('don’t share the access link')
    expect(text).toContain('Pairing, paired-device management, and revocation keep working')
    expect(container.querySelectorAll('a, button, img, input')).toHaveLength(0)
    expect(container.innerHTML).not.toMatch(FORBIDDEN_TARGETS_OR_SECRETS)
  })

  it('matches the real Settings Share/Manage → Another device → Create link → Browser link path', () => {
    const { container } = render(<MobileInstallUnavailableNotice platforms={['ios']} />)
    const text = container.textContent ?? ''

    // The computer row in Settings hides the "Share this ROAN IDE server" header and labels its button Share or Manage.
    expect(SHARE_SECTION_SOURCE).toContain('showHeader={false}')
    expect(SHARE_SECTION_SOURCE).toContain(
      "t('auto.components.settings.serverList.manageShare', 'Manage')"
    )
    expect(SHARE_SECTION_SOURCE).toContain("t('auto.components.settings.serverList.share', 'Share')")
    expect(SHARE_SECTION_SOURCE).toContain('activeLinkCount')
    // The generator form creates the link and only offers Browser link when the build provides one.
    expect(GENERATOR_FORM_SOURCE).toContain(
      "t('auto.components.settings.RuntimePairingUrlGenerator.createLink', 'Create link')"
    )
    expect(GENERATOR_FORM_SOURCE).toContain(
      "t('auto.components.settings.RuntimePairingUrlGenerator.anotherDevice', 'Another device')"
    )
    expect(GENERATOR_FORM_SOURCE).toContain('showLink && webClientUrl ? (')
    expect(GENERATOR_FORM_SOURCE).toContain(
      'auto.components.settings.RuntimePairingUrlGenerator.f7cafdc9f3'
    )

    const unavailableClause = enValue(
      'auto.components.settings.RuntimePairingUrlGenerator.f7cafdc9f3'
    ).split(/[，。.]/)[0]
    expect(unavailableClause).toBe('Browser link unavailable in this build')

    const realLabels = [
      enValue('auto.components.settings.Settings.022effa46f'),
      enValue('auto.components.settings.serverList.thisComputer'),
      enValue('auto.components.settings.serverList.share'),
      enValue('auto.components.settings.serverList.manageShare'),
      enValue('auto.components.settings.RuntimePairingUrlGenerator.anotherDevice'),
      enValue('auto.components.settings.RuntimePairingUrlGenerator.createLink'),
      enValue('auto.components.settings.RuntimePairingUrlGenerator.browserLinkLabel'),
      enValue('auto.components.settings.RuntimePairingUrlGenerator.accessLinkLabel'),
      unavailableClause
    ]
    for (const label of realLabels) {
      expect(text).toContain(label)
    }

    // The hidden header and the nonexistent "New Link" wording must not come back.
    expect(text).not.toContain(
      enValue('auto.components.settings.RuntimePairingUrlGenerator.f8500e134a')
    )
    expect(text).not.toContain('New Link')
    expect(text).not.toContain('Runtime Environments')
  })

  it('names Android', () => {
    const { container, getByText } = render(
      <MobileInstallUnavailableNotice platforms={['android']} />
    )
    expect(getByText('No official ROAN IDE Mobile app for Android yet')).not.toBeNull()
    expect(container.querySelector('details summary')).not.toBeNull()
    expect(container.querySelectorAll('a, button, img, input')).toHaveLength(0)
    expect(container.innerHTML).not.toMatch(FORBIDDEN_TARGETS_OR_SECRETS)
  })

  it('covers both platforms together with the short shared body', () => {
    const { container, getByText } = render(
      <MobileInstallUnavailableNotice platforms={['ios', 'android']} />
    )
    expect(getByText('No official ROAN IDE Mobile app for iOS or Android yet')).not.toBeNull()
    expect(container.querySelector('[data-mobile-install-unavailable="ios,android"]')).not.toBeNull()
    expect(container.querySelector('details')).not.toBeNull()
    expect(container.innerHTML).not.toMatch(FORBIDDEN_TARGETS_OR_SECRETS)
  })

  it('omits the brief text when the caller already shows it but keeps the expandable help', () => {
    const { container, queryByText } = render(
      <MobileInstallUnavailableNotice platforms={['android']} showBrief={false} />
    )
    expect(queryByText('No official ROAN IDE Mobile app for Android yet')).toBeNull()
    expect(
      queryByText('Don’t scan with other apps. Already have a compatible client? Continue to pair.')
    ).toBeNull()
    expect(container.querySelector('[data-mobile-install-unavailable="android"]')).not.toBeNull()
    expect(container.querySelector('details summary')?.textContent).toBe('Other ways to use ROAN')
    expect(container.textContent).toContain('ROAN OS workbench')
  })

  it('renders nothing without platforms', () => {
    const { container } = render(<MobileInstallUnavailableNotice platforms={[]} />)
    expect(container.innerHTML).toBe('')
  })
})
