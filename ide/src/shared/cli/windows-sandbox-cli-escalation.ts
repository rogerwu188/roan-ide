/** Codex's Windows sandbox account cannot read ROAN IDE's install (#49301) or its runtime metadata (#56562),
 *  so its shell cannot run the CLI or reach ROAN IDE. `laterCommand` names the command the agent most needs
 *  to keep working, such as worker_done. */
export function windowsSandboxCliEscalationRule(cli: string, laterCommand: string): string {
  return `On Windows, if a sandboxed shell reports \`${cli}\` as not recognized or access denied before ROAN IDE itself runs, or \`${cli}\` reports permission denied reading ROAN IDE runtime metadata or connecting to ROAN IDE, the sandbox cannot reach ROAN IDE: re-run that command, and later \`${cli}\` commands including ${laterCommand}, with escalated permissions.`
}
