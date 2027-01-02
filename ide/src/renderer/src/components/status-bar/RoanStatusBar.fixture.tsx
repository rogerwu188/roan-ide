import React from 'react'
import { setRendererUiLanguage } from '@/i18n/i18n'
import { defineFixture } from '../../component-fixtures/component-fixture'
import { clearQuotaPreview, installQuotaPreview } from '../roan/fixtures/member-quota-preview'
import { StatusBarSurface } from './StatusBarSurface'

type State = 'ok' | 'low' | 'exhausted' | 'unlimited'

function Preview({ width }: { width: number }): React.JSX.Element {
  React.useEffect(() => clearQuotaPreview, [])
  return (
    <div
      data-status-bar-window=""
      className="flex h-60 flex-col justify-end bg-background"
      style={{ width }}
    >
      <StatusBarSurface floatingTerminalOpen={false} />
    </div>
  )
}

async function until<T>(find: () => T | null): Promise<T> {
  for (let i = 0; i < 100; ++i) {
    const found = find()
    if (found) {
      return found
    }
    await new Promise((resolve) => setTimeout(resolve, 50))
  }
  throw new Error('The status bar did not settle')
}

/** The layout rules: the email shortens first, the site hides next, the amount is never cut. */
function checkLayout(bar: HTMLElement): void {
  const row = bar.getBoundingClientRect()
  const quota = bar.querySelector<HTMLElement>('[data-member-quota]')
  const email = bar.querySelector<HTMLElement>('[data-identity-email]')
  const site = bar.querySelector<HTMLElement>('[data-identity-site]')
  if (!quota || !email || !site) {
    throw new Error('Missing status bar item')
  }
  const box = quota.getBoundingClientRect()
  if (quota.scrollWidth > quota.clientWidth || box.right > row.right || box.left < row.left) {
    throw new Error('The quota is cut off')
  }
  const line = site.parentElement!.getBoundingClientRect()
  if (email.getBoundingClientRect().top >= line.bottom) {
    return
  }
  // With the email at its shortest (5rem), the site hides only if it still does not fit.
  const before = email.getBoundingClientRect().left - line.left
  const shortest = before + Math.min(80, email.scrollWidth) + site.offsetWidth
  const siteHidden = site.getBoundingClientRect().top >= line.bottom
  if (siteHidden && shortest < line.width) {
    throw new Error('The site was hidden before the email was shortened')
  }
}

const bar = (state: State, language: 'zh' | 'en', width: number, open = false) =>
  defineFixture({
    width,
    setup: () => {
      installQuotaPreview(
        state,
        {
          name: language === 'zh' ? '管理员' : 'Admin',
          role: 'admin',
          email: 'alex@example.com',
          live_v1: true
        },
        'demo.example.com'
      )
      Object.assign(window.api.roan, {
        onAuthChanged: () => () => {},
        getAuthStatus: () => new Promise(() => {}),
        listWorkers: async () => ({
          ok: true,
          workers: [
            {
              id: 'a',
              status: 'online',
              adapters: ['claude_code', 'codex'],
              slots: [
                { adapter: 'claude_code', slots: 15, running: 0 },
                { adapter: 'codex', slots: 15, running: 0 }
              ]
            }
          ]
        })
      })
    },
    render: () => <Preview width={width} />,
    interact: async (frame) => {
      await setRendererUiLanguage(language)
      const quota = await until(() => frame.querySelector<HTMLElement>('[data-member-quota]'))
      await until(() => frame.querySelector('[data-testid="roan-pool-usage"] svg'))
      checkLayout(frame.querySelector<HTMLElement>('[data-roan-status-bar]')!)
      if (open) {
        quota.click()
        await until(() => document.querySelector('[data-member-quota-details]'))
      }
    }
  })

export const okZh1440 = bar('ok', 'zh', 1440)
export const okZh1000 = bar('ok', 'zh', 1000)
export const okEn1440 = bar('ok', 'en', 1440)
export const okEn1000 = bar('ok', 'en', 1000)
export const lowZh1440 = bar('low', 'zh', 1440)
export const lowZh1000 = bar('low', 'zh', 1000)
export const lowEn1440 = bar('low', 'en', 1440)
export const lowEn1000 = bar('low', 'en', 1000)
export const exhaustedZh1440 = bar('exhausted', 'zh', 1440)
export const exhaustedZh1000 = bar('exhausted', 'zh', 1000)
export const exhaustedEn1440 = bar('exhausted', 'en', 1440)
export const exhaustedEn1000 = bar('exhausted', 'en', 1000)
export const unlimitedZh1440 = bar('unlimited', 'zh', 1440)
export const unlimitedZh1000 = bar('unlimited', 'zh', 1000)
export const unlimitedEn1440 = bar('unlimited', 'en', 1440)
export const unlimitedEn1000 = bar('unlimited', 'en', 1000)
/** The narrowest window the app allows, and below it. */
export const okZh600 = bar('ok', 'zh', 600)
export const okEn600 = bar('ok', 'en', 600)
export const okEn420 = bar('ok', 'en', 420)
export const unlimitedEn600 = bar('unlimited', 'en', 600)
export const okZhOpen = bar('ok', 'zh', 1000, true)
export const unlimitedZhOpen = bar('unlimited', 'zh', 1000, true)
