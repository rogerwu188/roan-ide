import { LocalMuseChat } from './muse'
import { spawn } from 'node:child_process'
import { createInterface } from 'node:readline/promises'
import { stripVTControlCharacters } from 'node:util'
import { AcpJsonRpcPeer } from '../../main/acp/transport/acp-json-rpc-peer'
import { LocalAcpChat, type PickOption } from './acp'

// Deliberately terminal-only. No runtime client, saved assistant, account, or site model override.
export async function terminalChat(args: string[], cwd: string, protocol: 'acp' | 'muse') {
  const usage = `roan ${protocol} -- <command> [args...]\n/model   /effort   /exit`
  const [, command, ...rest] = args
  if (
    !command ||
    args[0] !== '--' ||
    !process.stdin.isTTY ||
    !process.stdout.isTTY ||
    process.env.ROAN_CLI_CWD
  ) {
    console.error(usage)
    if (args[0] !== '--help') {
      process.exitCode = 1
    }
    return
  }
  const env = Object.fromEntries(
    Object.entries(process.env).filter(([k]) => !/^(?:ROAN_|ELECTRON_)/i.test(k))
  )
  const child = spawn(command, rest, { cwd, env, stdio: ['pipe', 'pipe', 'inherit'], shell: false })
  const reader = createInterface({ input: process.stdin, output: process.stdout })
  const abort = new AbortController()
  const stop = () => abort.abort()
  reader.once('close', stop)
  reader.once('SIGINT', stop)
  const ask = (label: string) => reader.question(label, { signal: abort.signal })
  const write = (text: string) => {
    process.stdout.write(stripVTControlCharacters(text))
  }
  let pending = Promise.resolve()
  const pick: PickOption = (label, choices) => {
    const result = pending.then(async () => {
      write(`\n${label}\n`)
      if (!choices.length) {
        write('—\n')
        return
      }
      choices.forEach(({ label, id }, i) =>
        write(`${i + 1}. ${label}${id === label ? '' : ` [${id}]`}\n`)
      )
      const number = Number(await ask('> '))
      return Number.isSafeInteger(number) ? choices[number - 1]?.id : undefined
    })
    pending = result.then(
      () => undefined,
      () => undefined
    )
    return result
  }
  let chat: LocalAcpChat | LocalMuseChat
  const peer = new AcpJsonRpcPeer(child.stdout, child.stdin, {
    onNotification: (m, p) => chat.update(m, p),
    onRequest: (m, p) => chat.request(m, p),
    onClose: () => {
      if (chat instanceof LocalMuseChat) {
        chat.close()
      }
      stop()
    }
  })
  child.once('error', (err) => peer.close(err))
  try {
    chat =
      protocol === 'muse'
        ? new LocalMuseChat(peer, pick, write)
        : new LocalAcpChat(peer, pick, write)
    abort.signal.addEventListener('abort', () => peer.close(), { once: true })
    await chat.start(cwd)
    write('/model   /effort   /exit\n')
    while (!abort.signal.aborted) {
      const line = (await ask('› ')).trim()
      if (line === '/exit') {
        break
      }
      if (!line) {
        continue
      }
      if (line === '/model' || line === '/effort') {
        await chat.choose(line === '/model' ? 'model' : 'effort')
      } else {
        await chat.prompt(line)
        write('\n')
      }
    }
  } catch (error) {
    if (!(error instanceof Error && error.name === 'AbortError')) {
      throw error
    }
  } finally {
    reader.close()
    peer.close()
    child.stdin.end()
    if (child.pid && child.exitCode === null) {
      const grace = setTimeout(() => {
        if (child.exitCode === null && child.signalCode === null) {
          child.kill()
        }
      }, 3000)
      grace.unref()
      child.once('close', () => clearTimeout(grace))
    }
  }
}
