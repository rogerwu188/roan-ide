/** `node --import roan-test-register.mjs`: installs the plugin test hooks shipped beside it. */
import { register } from 'node:module'

register('./roan-test-hooks.mjs', import.meta.url)
