import type { CommandSpec } from '../discovery/command-spec'
import { CLI_GLOBAL_FLAGS as GLOBAL_FLAGS } from '../../shared/cli/cli-argument-boundary'

export const PAIR_COMMAND_SPECS: CommandSpec[] = [
  {
    path: ['pair'],
    summary:
      'Pair a phone or another ROAN IDE with the ROAN IDE already running here, without restarting it',
    usage:
      'roan pair [--mobile [--relay]] [--address <host>] [--grant-desktop-control] [--rotate] [--json]',
    allowedFlags: [
      ...GLOBAL_FLAGS,
      'mobile',
      'relay',
      'address',
      'grant-desktop-control',
      'rotate'
    ],
    notes: [
      'Asks the ROAN IDE running for this profile (desktop app, `roan serve`, or its service) for a pairing offer. Nothing restarts and existing clients stay connected.',
      'Without --mobile it prints an access link for another ROAN IDE (Settings → Remote ROAN IDE Servers → Add Server). --mobile prints a QR code and link for ROAN IDE Mobile.',
      '--address is the host or IP the client should dial, such as a Tailscale address. Without it ROAN IDE picks this machine’s default LAN address.',
      'The first network pairing makes a loopback-only ROAN IDE listen on every interface, as pairing from the desktop app does. An ROAN IDE started on a fixed address (`roan serve --bind`, or an SSH-managed server) keeps it; on loopback, phones pair only through --relay or an --address that forwards to it.',
      'Mobile pairing is LAN-only (same network or tailnet) unless --relay is given; Relay needs this host’s ROAN IDE signed in (`roan auth login`).',
      'An unused offer is reused until --rotate replaces it. After ROAN IDE restarts it can’t be printed again, so a new one is made and the earlier link keeps working until --rotate. Clients that already paired keep their access.',
      'Use `roan pair devices` to find the device ID and `roan pair revoke <id>` to remove access.',
      "--grant-desktop-control lets ROAN IDE drive this machine's desktop (roan computer) for the paired ROAN IDE. Off, ROAN IDE won't do it for the client; anything with a terminal here can. It applies only to an access link, not to a phone.",
      'Paired clients and phones can’t create offers through ROAN IDE, but anything with a terminal here can. Revoking a paired client also revokes links made from terminals it opened.'
    ],
    examples: [
      'roan pair --mobile',
      'roan pair --mobile --address 100.64.1.20',
      'roan pair --address 100.64.1.20',
      'roan pair --mobile --rotate --json'
    ]
  },
  {
    path: ['pair', 'mobile'],
    summary: 'Open Settings → Mobile in ROAN IDE desktop to show a phone pairing QR code on screen',
    usage: 'roan pair mobile [target-host] [--json]',
    allowedFlags: [...GLOBAL_FLAGS, 'target-host'],
    positionalArgs: ['target-host'],
    notes: [
      'Asks the running ROAN IDE desktop app to open Settings → Mobile with the chosen host selected and show the QR code on screen.',
      'Pass a saved remote server name or ID as [target-host], or omit it to pair this computer.',
      'Never prints or returns pairing codes, tokens, or QR payloads.'
    ],
    examples: ['roan pair mobile', 'roan pair mobile my-server']
  },
  {
    path: ['pair', 'devices'],
    summary: 'List paired devices and access links on this ROAN IDE server',
    usage: 'roan pair devices [--json]',
    allowedFlags: [...GLOBAL_FLAGS],
    notes: ['Run as the user running ROAN IDE on the server. A paired connection cannot manage access.']
  },
  {
    path: ['pair', 'revoke'],
    summary: 'Revoke access for a device or access link by ID',
    usage: 'roan pair revoke <id> [--json]',
    allowedFlags: [...GLOBAL_FLAGS, 'device-id'],
    positionalArgs: ['device-id'],
    destructive: true,
    notes: [
      'Run as the user running ROAN IDE on the server. Use an ID from `roan pair devices`.',
      'Revocation immediately disconnects the device and revokes any links it created.'
    ]
  }
]
