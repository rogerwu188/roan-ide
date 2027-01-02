# Install ROAN OS 0.5.284

[中文](INSTALL.md) · [Back to the overview](../README.md)

Standalone installation requires no activation code. By default, your site sends no data to 3 Body Labs.

## Run locally

1. On a Mac or Linux computer, connect to the internet and run these commands.

   ```sh
   git clone https://github.com/rogerwu188/roan-os
   cd roan-os/dispatch
   python3 start.py
   ```

2. Open the one-time link in a browser on this computer.
3. Press Ctrl+C to stop the server and keep your data in `~/.roan-os`.

## Install on a server

1. Prepare Ubuntu Server 22.04 or 24.04 with sudo, SSH, Python 3, OpenSSL 3, curl and system CA certificates.
2. Point your domain to the server and make TCP ports 80 and 443 available and reachable.
3. Prepare an admin mailbox, SMTP credentials and a [signed package](#build-a-signed-package).
4. On the server, enter the download URL, installer digest and public key, obtaining the last two through a separate trusted channel.

   ```sh
   export SOURCE='https://packages.example.org/roan'
   export INSTALL_SHA256='DIGEST'
   export RELEASE_KEY='PUBLIC_KEY'
   ```

5. Verify the installer and run it.

   ```sh
   (
     set -eu
     f=$(mktemp)
     trap 'rm -f "$f"' EXIT
     curl -qfsS --proto '=https' --max-time 60 "$SOURCE/install.py" -o "$f"
     printf '%s  %s\n' "$INSTALL_SHA256" "$f" | sha256sum -c -
     sudo python3 -I "$f" --source "$SOURCE" --key "$RELEASE_KEY" --lang en
   )
   ```

6. On your computer, run the SSH forwarding command from the installer and open the local link it prints.
7. Leave the activation code blank for standalone use and verify the domain, admin email, outgoing mail and storage.
8. Open the console and sign in with the code sent to your admin email.

## Connect a computer

1. Use a dedicated account on a trusted computer to install and sign in to Claude Code or Codex.
2. In **Terminals**, choose **Add terminal** and **Create install command**.
3. Run the [one-time command](worker-onboarding.en.md) on that computer and check that it comes online.

## Build a signed package

1. Reuse your existing key or run this once on a trusted signing machine for a new package source.

   ```sh
   (umask 077 && mkdir "$HOME/roan-signing" && openssl genpkey -algorithm ED25519 -out "$HOME/roan-signing/release.pem")
   ```

2. Build from a clean source tree with Python 3.10 or later, substituting your signing key path.

   ```sh
   cd dispatch
   python3 deploy/selfhost/build.py --out ../../dist --signing-key "$HOME/roan-signing/release.pem"
   cd ../../dist
   sha256sum install.py site.tar.gz
   ```

3. Check both digests against the build output and upload only `install.py`, `release.json`, `release.sig` and `site.tar.gz` to your HTTPS download directory.
4. Share the installer digest and public key through a separate trusted channel and keep the private key on the signing machine.

## Download and install

1. Choose the ROAN IDE 0.1.43 installer for your computer on the [download page](https://agents.roan.life/v1/ide/downloads).

   | Computer | Installer |
   | --- | --- |
   | Mac with Apple silicon | `ROAN-IDE-0.1.43-mac-arm64.dmg` |
   | Mac with an Intel processor | `ROAN-IDE-0.1.43-mac-x64.dmg` |
   | Windows x64 | `ROAN-IDE-0.1.43-win-x64.exe` |



2. On Mac, open the DMG, drag the app to Applications and [verify the source](https://ide.roan.life/#mac-install).
3. On Windows, run the EXE and check the source if Windows reports an unknown publisher.
4. Open ROAN Workbench in Settings and enter your site address.

## Options and precautions

- To run AI tasks locally, install and sign in to Claude Code or Codex, then restart the console.
- If macOS cannot verify the app or reports a damaged file, stop and download a fresh copy.
- New projects have full access by default, so use trusted machines and projects and never copy the server environment file to a worker.
- To import or refresh proxy exit ranges, run `python3 server/import_proxy_ranges.py` from `dispatch/`.
- On an installed server, use `sudo -u roan-self python3 /opt/roan-self/current/server/import_proxy_ranges.py /var/lib/roan-self/site/data`.
- [Server settings, backup and restore](../dispatch/deploy/selfhost/README.md) · [Third-party notices](DEPENDENCIES.md)

## Data sent to the platform

Standalone sites send no data to 3 Body Labs. A lost connection or an unpaid ROAN balance will never disable a standalone site.

The following applies only if an administrator chooses to connect to ROAN services using an activation code. The service plan and its balance limits then apply. See [how to connect](../dispatch/deploy/selfhost/README.md#connect-to-roan-services-later).

Only operational data is sent to the platform: usage, reconciliation receipts, balance and plan queries, online machine count, version, site domain and brand name, along with activation verification and update checks. Task content, conversations, code, files and member lists are not sent to the platform. So that the IDE can find a member's site by email, the site also sends a cryptographic digest of each member's email address, not the address itself.

Expand a minute and category to inspect fields. Exports keep Chinese and internal names. Credentials and pricing proofs are hidden. Restarting clears the history. Check external model providers’ data practices separately.

New tasks pause 24 hours after the last successful connection. Running tasks continue. Reconnecting resumes intake and resends pending receipts.

## Security and feedback

Report the affected version, reproduction steps and impact privately using the [security guide](../SECURITY.md). Keep credentials, user data and vulnerability details private. We are currently not accepting external contributions, including code and pull requests. See our [feedback policy](../CONTRIBUTING.md).
