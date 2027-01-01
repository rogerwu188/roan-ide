# ROAN

**Current versions**　ROAN OS 0.5.272 · ROAN IDE 0.1.39 · [中文](README.md)

**When one coding agent subscription reaches its limit, the next one picks up the work.**

**When the subscriptions are used up, tasks can continue on the official API with your own API key.** An administrator sets the order.

ROAN schedules AI coding tasks for a team: many people, many machines, many agent accounts, one queue. Submit tasks from the web or from ROAN IDE, the desktop client. The scheduler assigns them to workers based on project access and availability. Review the results and code changes when the tasks finish.

## Runs on your own servers

You install the site on your own server. Code, conversations, files and the member list stay there. They are not sent to the platform.

The site sends the platform only operational data:

- usage and reconciliation receipts
- balance and plan queries
- the number of machines online
- the version, the site domain and the brand name
- a cryptographic digest of each member's email address, so that the IDE can find their site by email; the address itself is not sent
- activation verification and update checks

The code is public, so you can check this yourself. The console also lists what was sent. See [data sent to the platform](#data-sent-to-the-platform).

When a task runs, the agent sends its content to the model provider you chose. Check that provider's data practices separately.

**License** ROAN IDE is open source under [MIT](ide/LICENSE). The scheduler is source available under [PolyForm Noncommercial](dispatch/LICENSE), and commercial use requires authorization.

## Download and install

[Download the latest ROAN IDE for Mac and Windows](https://agents.roan.life/v1/ide/downloads) · [First launch on Mac](https://ide.roan.life/#mac-install)

Choose the installer for your computer. These filenames are for ROAN IDE 0.1.39.

| Computer | Installer |
| --- | --- |
| Mac with Apple silicon | `ROAN-IDE-0.1.39-mac-arm64.dmg` |
| Mac with an Intel processor | `ROAN-IDE-0.1.39-mac-x64.dmg` |
| Windows x64 | `ROAN-IDE-0.1.39-win-x64.exe` |



- **Mac** Open the DMG, drag ROAN IDE to Applications, then launch it from there. If macOS asks about opening an app downloaded from the Internet, confirm the source and click Open. If verification fails or the file appears damaged, stop and download a fresh copy from the link above.
- **Windows** Run the EXE and choose an installation folder in the wizard. Check the download source if Windows reports an unknown publisher.

Connect to your scheduler in the ROAN workbench under Settings. Press `⌘N` on Mac or `Ctrl+N` on Windows to create a task. When it finishes, review the changes and leave line comments. See [desktop features](ide/README.md#功能), [sign-in](ide/README.md#接入-roan-调度中心) and [building the desktop app](ide/README.md#从源码构建).

## Source and licenses

- [dispatch/](dispatch/) contains the scheduler, worker and self-managed installer. The scheduler is **source available** under [PolyForm Noncommercial 1.0.0](dispatch/LICENSE). Commercial use requires authorization. Customers receive a commercial license with their site upon activation. See [commercial licensing](dispatch/COMMERCIAL.md).
- [ide/](ide/) contains ROAN IDE 0.1.39, derived from [Orca](https://github.com/stablyai/orca) under [MIT](ide/LICENSE). See the [upstream notice](ide/NOTICE) and [desktop build instructions](ide/README.md). Desktop builds require Node.js 24 and pnpm 12.

## Build the self-managed site package

The build reads `dispatch/VERSION` by default. Use `--version` to specify a different three-part numeric version.

Use Python 3.10 or later. Extract the source ZIP into an empty directory with its manifest intact, or start with a clean Git checkout. Work from the root of the source tree. Keep the output outside the repository.

```sh
cd dispatch
python3 deploy/selfhost/build.py --out ../../dist
cd ../../dist
sha256sum install.py site.tar.gz
```

Compare both digests with the build output. The `sha256` field in `release.json` covers `site.tar.gz`. An unsigned build is sufficient for inspection.

Installation requires a signed package. Reuse your existing release signing key. If this is your first private download source and you have no signing key, generate one with OpenSSL 3 on a trusted signing machine. This command stops if the directory already exists.

```sh
(umask 077 && mkdir "$HOME/roan-signing" && openssl genpkey -algorithm ED25519 -out "$HOME/roan-signing/release.pem")
```

Keep the private key on the signing machine and use it for future upgrades. Build again from the source root on that machine. Substitute your key path if needed.

```sh
cd dispatch
python3 deploy/selfhost/build.py --out ../../dist --signing-key "$HOME/roan-signing/release.pem"
```

Serve only `install.py`, `release.json`, `release.sig` and `site.tar.gz` from your HTTPS download directory. Deliver the installer digest and the public key printed by the build through a separate trusted channel. The signature authenticates the package. Site activation also requires a primary URL and an activation code from the platform.

## Install

Use a clean Ubuntu Server 22.04 or 24.04 host. We recommend 2 CPUs, 4 GB of memory and 80 GB of disk. Prepare sudo and SSH access, Python 3, OpenSSL 3, curl, system CA certificates, an administrator mailbox and outgoing SMTP. Point your domain at the server, free and allow TCP ports 80 and 443, and allow outbound connections to package repositories, the certificate authority, download source and primary.

After checking the script digest, run `sudo python3 -I install.py --source "$SOURCE" --key "$RELEASE_KEY" --main "$MAIN" --lang en` using your download URL, trusted public key and primary URL. Follow the SSH forwarding instructions and open the private wizard link. Verify the code, domain, mailbox and storage. The wizard sends a test email. Once activated, sign in and add a trusted worker. See the [installation and backup guide](dispatch/deploy/selfhost/README.md) and [worker setup](docs/worker-onboarding.md).

New projects have full access by default. Workers need sandbox components only when an administrator enables sandbox mode for a project they run.

## Data sent to the platform

Only operational data is sent to the platform: usage, reconciliation receipts, balance and plan queries, online machine count, version, site domain and brand name, along with activation verification and update checks. Task content, conversations, code, files and member lists are not sent to the platform. So that the IDE can find a member's site by email, the site also sends a cryptographic digest of each member's email address, not the address itself.

Expand a minute and category to inspect fields. Exports keep Chinese and internal names. Credentials and pricing proofs are hidden. Restarting clears the history. Check external model providers’ data practices separately.

New tasks pause 24 hours after the last successful connection. Running tasks continue. Reconnecting resumes intake and resends pending receipts.

## Local demonstration

In `dispatch/`, run `python3 demo.py` with the project dependencies available. For a new virtual environment run `python3 -m pip install -r requirements.txt` first. The demo creates a temporary administrator, connects a worker and returns `Succeeded: 4` for a local addition task. It requires no site activation or model access.

## Security and feedback

Report the affected version, reproduction steps and impact privately using the [security guide](SECURITY.md). Keep credentials, user data and vulnerability details private. We are currently not accepting external contributions, including code and pull requests. See our [feedback policy](CONTRIBUTING.md).
