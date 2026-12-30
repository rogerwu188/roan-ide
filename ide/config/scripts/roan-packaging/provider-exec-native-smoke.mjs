#!/usr/bin/env node
// ROAN IDE roan-provider-exec 原生烟测：无凭据、无网络、不需要 node_modules、不碰真实主目录。
//
// 1. 用仓库自带的 build-provider-exec.mjs 在临时根目录里构建真实 helper
//    （macOS: xcrun clang，与打包同一工具链；Linux: 主机编译器，仅作开发复验）。
// 2. 搭一个临时应用结构（macOS: ROAN IDE.app/Contents/{MacOS,Resources}），按
//    provider-exec-path.ts 的规则（resourcesPath/../MacOS/roan-provider-exec）定位 helper，
//    并用打包守卫 verifyHelperFile 复核常规文件/可执行/架构。
// 3. 按 direct-provider-child 的 fd3-7 协议（owner/gate/status/outcome/input）启动 helper，
//    调本地假 CLI：首条消息成功、CLI 失败退出、CLI 不存在、闸门未放行不执行。
// 4. 复现 0.1.4：Contents/MacOS 只有主程序时 helper 路径不存在，spawn 直接 ENOENT。
//
// 用法：node config/scripts/roan-packaging/provider-exec-native-smoke.mjs [--arch arm64|x64] [--helper <path>] [--keep]
import { spawn, spawnSync } from 'node:child_process'
import {
  chmodSync,
  copyFileSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  rmSync,
  writeFileSync
} from 'node:fs'
import { createRequire } from 'node:module'
import { tmpdir } from 'node:os'
import { dirname, join, resolve } from 'node:path'
import { Duplex } from 'node:stream'
import { pathToFileURL } from 'node:url'

const require = createRequire(import.meta.url)
const IDE_ROOT = resolve(import.meta.dirname, '../../..')
const { verifyHelperFile, HELPER } = require(join(IDE_ROOT, 'config', 'roan-provider-exec-packaging.cjs'))

const BUILD_INPUTS = [
  'native/provider-exec/provider-exec.c',
  'config/scripts/native-build/posix/build-provider-exec.mjs',
  'config/scripts/native-build/linux/verify-linux-glibc-floor.cjs',
  'config/scripts/native-build/linux/build-wayland-clipboard.mjs',
  'native/wayland-clipboard/Dockerfile'
]
const SCENARIO_TIMEOUT_MS = 15_000

function parseArgs(argv) {
  const options = { arch: process.arch, helper: null, keep: false }
  for (let i = 0; i < argv.length; i++) {
    if (argv[i] === '--arch') options.arch = argv[++i]
    else if (argv[i] === '--helper') options.helper = resolve(argv[++i])
    else if (argv[i] === '--keep') options.keep = true
    else throw new Error(`unknown argument ${argv[i]}`)
  }
  if (options.arch !== 'arm64' && options.arch !== 'x64') {
    throw new Error(`--arch must be arm64 or x64, got ${options.arch}`)
  }
  return options
}

/** 在临时根目录里用仓库构建脚本构建，不写仓库的 native/provider-exec/.build。 */
async function buildHelper(scratch, arch) {
  const buildRoot = join(scratch, 'build-root')
  for (const file of BUILD_INPUTS) {
    if (!existsSync(join(IDE_ROOT, file))) continue
    mkdirSync(dirname(join(buildRoot, file)), { recursive: true })
    copyFileSync(join(IDE_ROOT, file), join(buildRoot, file))
  }
  const { buildProviderExec } = await import(
    pathToFileURL(join(buildRoot, 'config/scripts/native-build/posix/build-provider-exec.mjs')).href
  )
  const platform = process.platform
  if (platform !== 'darwin' && platform !== 'linux') {
    throw new Error(`provider exec is POSIX-only; ${platform} has no helper`)
  }
  return buildProviderExec({
    target: `${platform}-${arch}`,
    // 打包时 macOS 用 xcrun clang；Linux 桌面包用 Docker，这里只做开发复验所以用主机编译器。
    hostCompiler: platform === 'linux',
    root: buildRoot
  })
}

/** 临时应用结构；返回 Electron 会给出的 process.resourcesPath。 */
function makeAppLayout(base, { withHelper, helperSource }) {
  if (process.platform === 'darwin') {
    const contents = join(base, 'ROAN IDE.app', 'Contents')
    mkdirSync(join(contents, 'MacOS'), { recursive: true })
    mkdirSync(join(contents, 'Resources'), { recursive: true })
    writeFileSync(join(contents, 'MacOS', 'ROAN IDE'), '#!/bin/sh\nexit 0\n', { mode: 0o755 })
    if (withHelper) {
      copyFileSync(helperSource, join(contents, 'MacOS', HELPER))
      chmodSync(join(contents, 'MacOS', HELPER), 0o755)
    }
    return join(contents, 'Resources')
  }
  const resources = join(base, 'roan-ide', 'resources')
  mkdirSync(join(resources, 'bin'), { recursive: true })
  if (withHelper) {
    copyFileSync(helperSource, join(resources, 'bin', HELPER))
    chmodSync(join(resources, 'bin', HELPER), 0o755)
  }
  return resources
}

/** 与 src/main/provider-process/provider-exec-path.ts 的打包分支一致。 */
function resolvePackagedProviderExecPath(resourcesPath, platform = process.platform) {
  return platform === 'darwin'
    ? join(resourcesPath, '..', 'MacOS', HELPER)
    : join(resourcesPath, 'bin', HELPER)
}

function writeFakeCli(dir) {
  const ok = join(dir, 'fake-cli-ok')
  // 读首条消息（stdin 即 helper 的 fd7），回一条 JSON 结果，退出 0。
  writeFileSync(
    ok,
    '#!/bin/sh\nIFS= read -r line\nprintf \'{"type":"result","subtype":"success","result":"echo:%s","model":"%s"}\\n\' "$line" "$1"\nexit 0\n',
    { mode: 0o755 }
  )
  const failing = join(dir, 'fake-cli-fail')
  writeFileSync(
    failing,
    '#!/bin/sh\nIFS= read -r line\necho "fake-cli: synthetic upstream error for: $line" >&2\nexit 3\n',
    { mode: 0o755 }
  )
  const marker = join(dir, 'gate-marker')
  const gated = join(dir, 'fake-cli-gated')
  writeFileSync(gated, `#!/bin/sh\necho ran > '${marker}'\nexit 0\n`, { mode: 0o755 })
  return { ok, failing, gated, marker, missing: join(dir, 'no-such-cli') }
}

function socket(stream) {
  if (!(stream instanceof Duplex)) throw new Error('provider exec fd is not a socket')
  return stream
}

function collect(stream) {
  const chunks = []
  stream.on('data', (chunk) => chunks.push(chunk))
  return new Promise((done) => stream.once('close', () => done(Buffer.concat(chunks).toString())))
}

function firstLine(stream) {
  return new Promise((done, failed) => {
    let text = ''
    const onData = (chunk) => {
      text += chunk.toString()
      if (text.includes('\n')) {
        stream.off('data', onData)
        done(text.slice(0, text.indexOf('\n')))
      }
    }
    stream.on('data', onData)
    stream.once('error', failed)
    stream.once('close', () => done(text || null))
  })
}

/** 按 direct-provider-child 的协议跑一次 one-shot：报到 → 放闸（或关闸）→ 送首条消息 → 收结果。 */
async function runOneShot(helper, command, args, { env, cwd, openGate = true, message }) {
  const child = spawn(
    helper,
    ['--cli-input-fd7', '1000', '3000', 'one-shot', 'stdin-end', '--', command, ...args],
    { cwd, env, stdio: ['ignore', 'pipe', 'pipe', 'pipe', 'pipe', 'pipe', 'pipe', 'pipe'] }
  )
  const spawnError = new Promise((done) => child.once('error', done))
  const exited = new Promise((done) => child.once('exit', (code, signal) => done({ code, signal })))
  if (!child.pid) {
    return { spawnError: await spawnError }
  }
  const [owner, gate, status, outcome, input] = child.stdio.slice(3, 8).map(socket)
  // 对端（CLI 未启动/已退出）先关时写入会 EPIPE，主进程同样忽略这类传输错误。
  for (const stream of [owner, gate, status, outcome, input]) stream.on('error', () => {})
  const stdout = collect(child.stdout)
  const stderr = collect(child.stderr)
  const outcomeText = collect(outcome)
  const statusLines = []
  status.on('data', (chunk) => statusLines.push(chunk.toString()))
  const statusClosed = new Promise((done) => status.once('close', done))
  const bootstrap = JSON.parse(await firstLine(status))
  if (openGate) {
    gate.end('g\n')
    input.end(`${message}\n`)
  } else {
    gate.destroy()
    input.destroy()
  }
  const timer = setTimeout(() => child.kill('SIGKILL'), SCENARIO_TIMEOUT_MS)
  // 与主进程一致：拿到 outcome（或闸门未放行）后请求收尾，等 helper 报告进程组已清理再释放 owner。
  const outcomeDone = await Promise.race([outcomeText.then(() => true), exited.then(() => false)])
  let completion = null
  if (outcomeDone && child.exitCode === null && !owner.destroyed) {
    const line = firstLine(owner)
    owner.write('term\n')
    completion = await line
  }
  owner.end()
  const exit = await exited
  clearTimeout(timer)
  await statusClosed
  owner.destroy()
  const statusText = statusLines.join('')
  const errnoLine = statusText
    .split('\n')
    .slice(1)
    .find((line) => line.includes('errno'))
  return {
    bootstrap,
    completion,
    exit,
    stdout: await stdout,
    stderr: await stderr,
    outcome: (await outcomeText).trim(),
    execErrno: errnoLine ? JSON.parse(errnoLine).errno : null
  }
}

function check(condition, message, detail) {
  if (!condition) {
    throw new Error(`${message}${detail === undefined ? '' : `\n${JSON.stringify(detail, null, 2)}`}`)
  }
  console.log(`  ok - ${message}`)
}

export async function runSmoke({ arch = process.arch, helper = null, keep = false } = {}) {
  const scratch = mkdtempSync(join(tmpdir(), 'roan-provider-exec-smoke-'))
  try {
    const home = join(scratch, 'home')
    const work = join(scratch, 'work')
    mkdirSync(home)
    mkdirSync(work)
    // 只给合成环境：临时 HOME、系统 PATH，不继承任何账号/令牌变量。
    const env = { HOME: home, PATH: '/usr/bin:/bin:/usr/sbin:/sbin', LANG: 'C', TMPDIR: scratch }

    console.log(`# build ${process.platform}-${arch}`)
    const built = helper ?? (await buildHelper(scratch, arch))
    check(existsSync(built), `helper built at ${built}`)

    console.log('# 0.1.4 layout (Contents/MacOS has only the main executable)')
    const brokenResources = makeAppLayout(join(scratch, 'broken'), { withHelper: false })
    const brokenPath = resolvePackagedProviderExecPath(brokenResources)
    const fake = writeFakeCli(work)
    const broken = await runOneShot(brokenPath, fake.ok, [], { env, cwd: work, message: 'hi' })
    check(broken.spawnError?.code === 'ENOENT', 'missing helper reproduces ENOENT on the first message', broken)

    console.log('# fixed layout')
    const resources = makeAppLayout(join(scratch, 'fixed'), { withHelper: true, helperSource: built })
    const packaged = resolvePackagedProviderExecPath(resources)
    verifyHelperFile(packaged, { platform: process.platform, arch, label: 'temporary app' })
    check(true, `packaged helper is a regular ${arch} executable at ${packaged}`)
    if (process.platform === 'darwin') {
      // 只对临时副本做 ad-hoc 签名（不需要任何证书），确认签名后的 helper 仍可校验、可执行。
      const sign = spawnSync('codesign', ['--force', '--sign', '-', packaged], { encoding: 'utf8' })
      check(sign.status === 0, 'ad-hoc codesign of the temporary helper copy', sign.stderr)
      const verify = spawnSync('codesign', ['--verify', '--strict', packaged], { encoding: 'utf8' })
      check(verify.status === 0, 'codesign --verify on the temporary helper copy', verify.stderr)
    }

    const first = await runOneShot(packaged, fake.ok, ['synthetic-model'], {
      env,
      cwd: work,
      message: 'hello from synthetic first message'
    })
    check(Number.isInteger(first.bootstrap.leaderPid), 'helper reported leader/watcher before the gate', first.bootstrap)
    check(first.execErrno === null, 'CLI exec succeeded', first)
    check(
      first.stdout.includes('"result":"echo:hello from synthetic first message"') &&
        first.stdout.includes('"model":"synthetic-model"'),
      'first message reached the fake CLI through fd7 and its reply came back on stdout',
      first
    )
    check(first.outcome === '{"code":0,"signal":null}', 'outcome frame reports exit 0', first)
    check(first.exit.code === 0, 'helper exited 0', first.exit)

    const failed = await runOneShot(packaged, fake.failing, [], { env, cwd: work, message: 'boom' })
    check(failed.outcome === '{"code":3,"signal":null}', 'CLI failure exit code 3 is reported in the outcome frame', failed)
    check(failed.stderr.includes('synthetic upstream error for: boom'), 'CLI stderr is relayed', failed)

    const missing = await runOneShot(packaged, fake.missing, [], { env, cwd: work, message: 'x' })
    check(missing.execErrno === 2, 'missing CLI is reported as errno ENOENT on the status fd', missing)
    check(missing.outcome === '{"code":127,"signal":null}', 'missing CLI outcome is 127', missing)

    const closed = await runOneShot(packaged, fake.gated, [], { env, cwd: work, openGate: false })
    check(!existsSync(fake.marker), 'CLI never runs when the owner closes the gate without GO', closed)
    check(closed.outcome === '{"code":69,"signal":null}', 'closed gate is reported as EXIT_GATE_CLOSED (69)', closed)

    console.log(`PASS provider-exec native smoke (${process.platform}-${arch})`)
    return true
  } finally {
    if (keep) console.log(`kept ${scratch}`)
    else rmSync(scratch, { recursive: true, force: true })
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  runSmoke(parseArgs(process.argv.slice(2))).catch((error) => {
    console.error(`FAIL ${error.stack ?? error}`)
    process.exitCode = 1
  })
}
