# Proton Drive Backup (Home Assistant app)

Offsite Home Assistant backups in Proton Drive, with the one thing an integration cannot give you: a
**proper Proton sign-in**. Proton publishes no Drive API and no app-password mechanism, so the only
supported route is their own CLI's browser flow — you approve the sign-in in Proton's own page, 2FA and
CAPTCHA included, and the session is stored in this app's data volume. Home Assistant never holds a Proton
credential and this app never sees a password of yours.

## Install

1. Settings → Apps → App Store → ⋮ → **Repositories** → add
   `https://github.com/TheDave94/ha-proton-backup`.
2. Install **Proton Drive Backup** and start it.
3. Open it, press **Sign in to Proton**, follow the address it shows.
4. Press **Back up now** once, to create and upload a copy.

Options: `folder` (path inside Proton Drive), `keep_automatic`, `keep_other` (retention applied in Proton
only).

## What it does and does not do

- It asks Supervisor for a backup, downloads it, uploads it to Proton, and prunes older copies **in Proton**.
- It never deletes a Home Assistant backup. Restore is Home Assistant's own screen.
- Retention counts are separate for automatic and manual backups so a burst of manual copies cannot push
  out the scheduled ones.

## Where the session lives

`PROTON_DRIVE_CREDENTIALS_STORE=unsafe_file` and `PROTON_DRIVE_CACHE_DIR=/data`, so the Proton session is
`/data/auth-session.json` inside the app's own volume. The CLI's other stores are `keychain` (needs an OS
keyring, which a container has not) and `pass` (needs a GPG key, which would have to be generated at first
run). A plaintext session in a private volume is the honest trade for a container; the boundary is the
volume, and it never leaves the box.

## Status

0.1.0: sign-in, list, back up now, prune, per-file removal. Not yet: scheduling inside the app (Home
Assistant's own backup schedule already exists, and the app is designed to add a location rather than
compete with it), and the Supervisor backup-location registration above — see the repository README for
what is verified.
