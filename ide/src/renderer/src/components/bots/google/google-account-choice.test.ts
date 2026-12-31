import { describe, expect, it } from 'vitest'
import {
  googleAccountChoiceSave,
  initialGoogleAccountChoice,
  toggleGoogleAccount
} from './google-account-choice'

const accounts = [{ email: 'me@work.com' }, { email: 'me@mail.example.com' }]

describe('Google account picker choice', () => {
  it('starts from what the bot has: every account for Google on with no list', () => {
    expect(initialGoogleAccountChoice({ google: true }, accounts, 'me@work.com')).toEqual([
      'me@work.com',
      'me@mail.example.com'
    ])
    expect(
      initialGoogleAccountChoice(
        { google: true, googleAccounts: ['me@mail.example.com'] },
        accounts,
        'me@work.com',
        'new@x.com'
      )
    ).toEqual(['me@mail.example.com', 'new@x.com'])
    expect(initialGoogleAccountChoice({ google: false }, accounts, 'me@mail.example.com')).toEqual([
      'me@mail.example.com'
    ])
  })

  it('toggles an account, and saving with none ticked takes Google off', () => {
    const one = toggleGoogleAccount(['me@work.com'], 'Me@mail.example.com')
    expect(one).toEqual(['me@work.com', 'me@mail.example.com'])
    expect(googleAccountChoiceSave(one)).toEqual({ on: true, accounts: one })
    const none = toggleGoogleAccount(toggleGoogleAccount(one, 'me@work.com'), 'me@mail.example.com')
    expect(googleAccountChoiceSave(none)).toEqual({ on: false })
  })
})
