import { describe, expect, it } from 'vitest'
import { ROAN_CLI_SHELL_LAUNCHER, roanCliDisplayToolInput } from './roan-cli-display-command'

const launcher = ROAN_CLI_SHELL_LAUNCHER

describe('roanCliDisplayToolInput', () => {
  it.each([
    ['input start', `${launcher} bot item list`, 'roan bot item list'],
    [
      'chain',
      `cd ~/home; ${launcher} a && ${launcher} b\nif ${launcher} c; then { ${launcher} d; }; fi`,
      'cd ~/home; roan a && roan b\nif roan c; then { roan d; }; fi'
    ],
    [
      'env assignment and timeout',
      `FOO=1 ${launcher} a; timeout 30 ${launcher} b`,
      'FOO=1 roan a; timeout 30 roan b'
    ],
    ['quoted env assignment', `FOO="a b" BAR='c' ${launcher} a`, `FOO="a b" BAR='c' roan a`],
    ['launcher in an assignment value', `FOO="${launcher}" ls`, `FOO="${launcher}" ls`],
    ['escaped separator', `echo \\; ${launcher} bot`, `echo \\; ${launcher} bot`],
    [
      'line continuation inside a quoted argument',
      `echo "first\\\n; ${launcher} bot"`,
      `echo "first\\\n; ${launcher} bot"`
    ],
    ['grep pattern', `rg -F '${launcher}' src`, `rg -F '${launcher}' src`],
    ['quoted argument', `echo "x; ${launcher} y"`, `echo "x; ${launcher} y"`],
    ['unclosed quote', `echo 'a; ${launcher} b`, `echo 'a; ${launcher} b`]
  ])('%s', (_case, input, expected) => {
    expect(roanCliDisplayToolInput('Bash', input)).toBe(expected)
  })

  it('rewrites only for shell tools', () => {
    expect(roanCliDisplayToolInput('Grep', `${launcher} bot`)).toBe(`${launcher} bot`)
    expect(roanCliDisplayToolInput('exec_command', `${launcher} bot`)).toBe('roan bot')
  })
})
