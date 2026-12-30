import { hostname } from 'node:os'
import type { RoanSignInServer } from '../../shared/bots/host-roan-sign-in'

/** This host's name for its signed-out copy when it is a headless ROAN IDE server (`roan serve`, roand),
 *  as `roan auth login` names it; null on a computer with ROAN IDE's window. */
export function roanSignInServer(runtime: { servesWithoutWindow(): boolean }): RoanSignInServer {
  return runtime.servesWithoutWindow() ? hostname().slice(0, 256) : null
}
