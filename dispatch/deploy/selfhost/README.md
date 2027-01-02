# Self-host ROAN OS

Use a single Ubuntu Server 22.04 or 24.04 machine. We recommend 2 cores, 4 GB of RAM and 80 GB of disk space. The server needs access to Ubuntu and Python package repositories, the certificate authority and the installation package source. By default, the site runs independently without a main site address or activation code. It uses public TCP ports 80 and 443. Administrators keep their existing server login method. The installer does not configure SSH, tunnels, platform accounts or managed release jobs.

## Standalone mode

Leave the activation code blank and select **Next step** in the wizard, or omit the code on the command line. You can use your own workers, subscriptions and official API keys from model providers. There is no worker limit or expiration date. An insufficient platform balance will never disable your site.

The site does not report usage, worker counts, versions or email digests to ROAN, fetch messages or check for updates automatically. It sends mail through your SMTP server. With local storage, files stay on your server. Models, code repositories and external storage you choose to use still require connections to their respective services.

## Build and trust · ROAN OS 0.5.284

Run the command from the ROAN OS source root. The build reads `VERSION` there by default. To override it, specify `--version` followed by three dot-separated numbers. Keep the output directory outside the source tree.

```sh
python3 deploy/selfhost/build.py --out ../../dist
```

The package includes only runtime files tracked by Git or verified in the source archive. The build sorts them by name and fixes permissions, ownership, timestamps and gzip headers. The manifest and signature are separate from the package. Building requires no release private key. Only in your signing environment, add `--signing-key "$HOME/roan-signing/release.pem"` to create a detached signature with OpenSSL 3 and Ed25519. Keep the private key out of the repository, package, download directory and customer servers. Customers can sign packages for their own private sources.

Put only `install.py`, `release.json`, `release.sig` and `site.tar.gz` in the download directory. Make the package available before updating the manifest and signature. Obtain the installer digest and signing public key through a separate trusted channel. The examples below use placeholders and provide no public download URL.

## Install

Point your domain’s A record to the server’s public IPv4 address. Add an AAAA record only if the server is reachable over public IPv6. Allow TCP ports 80 and 443 in the firewall and cloud security groups. Use `sudo ss -lntp` to check that both ports are free. Move existing services first. The wizard and application use local ports 8791 and 8790 respectively. Certificate renewal temporarily uses local port 8792.

A standard Ubuntu Server installation needs Python 3, OpenSSL 3, curl and system root certificates. If needed, install `python3 openssl curl ca-certificates` from the Ubuntu repositories first. The installer sets up the virtual environment, application dependencies, SQLite, HAProxy and Certbot. The signing public key must be exactly 64 hexadecimal digits. Reinstalling leaves the trusted key in place.

```sh
export SOURCE=https://packages.example.org/roan
export INSTALL_SHA256='替换为安装脚本的可信摘要'
export RELEASE_KEY='替换为签名公钥'
```

This one-line command verifies the installer first, then uses it to verify the signature and package.

```sh
(set -eu; f=$(mktemp); trap 'rm -f "$f"' EXIT; curl -qfsS --proto '=https' --max-time 60 "$SOURCE/install.py" -o "$f"; printf '%s  %s\n' "$INSTALL_SHA256" "$f" | sha256sum -c -; sudo python3 -I "$f" --source "$SOURCE" --key "$RELEASE_KEY" --lang zh)
```

When prompted, run `ssh -N -L 8791:127.0.0.1:8791 USER@SERVER` on your computer using your existing SSH account. Replace USER and SERVER with your server username and address. Open the full local URL printed by the installer in your browser, including the random password after the hash sign. The wizard supports Chinese, English, Japanese, Korean and Spanish. Choose a mode, then check the domain, admin email, outgoing mail and file storage in order. The wizard sends a test email and writes and reads a temporary file. For local storage, leave the directory blank to use the default. Testing does not use up an activation code. Activation occurs only after the certificate is issued. Select **Open admin console** and sign in with the verification code sent to the admin email. The wizard exits automatically. You can close the SSH forwarding window. If setup is incomplete, rerun the installation command for a new URL.

For a command-line-only installation, add the following options before the closing parenthesis in the command above. Set the password file permissions to 0600. You can also pass `--code` and `--smtp-password` directly, but shell history and process lists can record these values.

```sh
--domain tasks.example.org --admin owner@example.org --mail-from mail@example.org --smtp-host smtp.example.org --smtp-port 587 --smtp-user mail@example.org --smtp-password-file /root/mail-password --days 14
```

`--lang` accepts zh, en, ja, ko and es. To connect to the service during installation, add `--code-file /root/activation` and set the file permissions to 0600. For a custom main site or a source package without a default main site, add `--main https://main.example.org` during installation to set the address for future connections. HTTP URLs on 127.0.0.1 are allowed only for local trials. Downloads and activation do not follow redirects.

## Sign in to ROAN IDE as a member

An administrator first adds the member’s email under **Members & access**. On the ROAN IDE sign-in page, expand **Other sign-in options** and enter the full HTTPS URL under **Site address**, for example `https://tasks.example.org` without `/admin`. Select **Authorize in browser**, sign in with the site’s email verification code and confirm authorization. Standalone sites do not participate in site lookup by email.

## Connect to ROAN services later

For model channels or technical support, an administrator can select **Connect to ROAN services** in **Settings**, enter an activation code and confirm. The site restarts briefly and keeps local projects and members. The service plan applies once connected.

The source package has no preset service address. If you omitted it during installation, first run `sudo roan-self configure --main https://main.example.org` on the server, replacing the example URL with a trusted main site address. This saves the address without connecting.

Once connected, the site sends only operational data to the platform, including usage, reconciliation receipts, balance and plan queries, online machine count, version, site domain and brand name, along with activation verification and update checks. Task content, conversations, code, files and member lists stay off the platform. To let the IDE find a member’s site by email, the site sends a cryptographic digest of each member's email address and keeps the address itself private.

## Operation and updates

On a standalone site, an administrator can select **Check for updates** under **Settings** → **Data and control**. Each check queries GitHub once for the public version number. Nothing downloads or installs automatically. To upgrade, back up first, then upgrade manually from a trusted source of signed packages.

In the test environment, installation took about 30 seconds and upgrades about 20 seconds. Actual times depend on network speed, disk speed and data volume. Before signing in for the first time, make sure the admin mailbox can receive verification codes. Customers must back up local attachments themselves.

- The site runs as roan-self, a user without login access. The standalone site’s local identity is in `/var/lib/roan-self/site/local.json`. Keep it safe with the server configuration. Once connected, the activation private key is in `/var/lib/roan-self/site/site.key` in Ed25519 PKCS#8 PEM format. After successful activation, the site saves only the agreed response fields in `activation.json` in the same directory. The site environment file is `server.env`. All these files have permissions 0600.
- The wizard saves outgoing mail settings in `smtp.json` in the site directory with permissions 0600. The web wizard uses the encryption method you select. Command-line installation uses SSL on port 465 and STARTTLS on other ports. Configure outgoing mail before the first sign-in so you can receive verification codes. Migration keeps the settings the customer entered on the new server.
- New uploads go to `local-files` beside the database by default. Migrated files go to `files`. To change storage or mail settings, see [File storage and outgoing mail for self-hosted sites](../../docs/self-managed-files-mail.md).
- For the first certificate, Certbot runs standalone validation on port 80. You must accept the certificate authority’s subscriber agreement to use its service. HAProxy then forwards validation requests. Renewal checks run twice daily. Keep ports 80 and 443 accessible. The site stays online during renewal.
- Activated sites check the signed release manifest hourly. Download and switchover start only when an administrator selects **Back up and update** in the console. The old version keeps running during setup. The site stops briefly during switchover to back up the database and site configuration. If the new version fails to start, the system reverts to the old version and restores the backup. You can also run `sudo roan-self check` and `sudo roan-self upgrade`.
- Change the package source with `sudo roan-self configure --source https://packages.example.org/roan`. The new source must use the same signing key.
- For troubleshooting, run `sudo journalctl -u roan-setup -u roan-https -u roan-site -u roan-upgrade -u roan-renew` and `systemctl list-timers 'roan-*'`. If certificate issuance fails, check the domain, ports 80 and 443, public routing and the certificate authority’s request limits.

## Backup and migration

Around 3 a.m. daily, the site saves a consistent SQLite snapshot, site configuration and personal key vault. The default retention period is 14 days. Change it with `sudo roan-self configure --days 30`. Automatic cleanup applies only to local daily backups. Customers manage pre-upgrade backups, manual full-site exports and old data kept before a restore. Archives may contain sensitive data such as email passwords. Restrict access and use encrypted storage. Archives exclude the site activation private key, TLS private keys and S3 credentials.

```sh
sudo roan-self backup
sudo roan-self restore /var/backups/roan-self/daily-实际文件名.tar.gz
sudo roan-self export
sudo roan-self import /var/backups/roan-self/export-实际文件名.tar.gz
```

The commands print the generated file paths. Restoring a daily backup keeps local attachments. A full-site export also includes local files in the site data directory. The site stops briefly during export, restore and import. Import only complete archives you trust. The program checks the site, domain, file digests and database, then moves old data to the pre-restore directory under the site directory before replacing it.

To migrate an activated site, export and transfer the archive securely, install on the new server with a new activation code for the same site, then import. If you keep the domain, switch DNS before the new server requests a certificate. Reactivation invalidates the old server’s key. Do not copy its activation private key.

If you change domains during migration, install with the new domain and verify access first, then explicitly specify the original domain used at export.

```sh
sudo roan-self import /root/export.tar.gz --from-domain old.example.org
```

Import checks the original domain and site identity and preserves the new server’s domain, certificate and activation identity. If you omit the original domain, the archive domain must match the local domain. Daily backup restores accept only the local domain.

To sync daily backups to your own S3 storage, prepare a JSON file readable only by administrators as shown below. Use a private bucket, restricted credentials and your own lifecycle rules. Local files remain if an S3 upload fails.

```json
{"endpoint":"https://s3.example.org","bucket":"my-private-backups","region":"us-east-1","access":"ACCESS","secret":"SECRET"}
```

```sh
sudo roan-self configure --s3 /root/backup.json
sudo roan-self configure --no-s3
```

## Uninstall

`sudo roan-self uninstall` stops the self-hosted services and removes the program and unit files. It keeps configuration, keys, the database and backups for reuse after reinstalling with the same public key. Only `sudo roan-self uninstall --purge` also deletes local site data and backups. Check your backups first. Customers manage remote S3 files.
