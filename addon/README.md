# Proton Drive Backup (Home Assistant app)

This app is the half of Proton Drive Backup that Home Assistant cannot do itself: it signs in to
Proton through Proton's own browser flow, and keeps the resulting session in its own data volume.

Proton publishes no Drive API and no app-password mechanism, so their CLI's browser flow is the only
supported sign-in. You prove who you are on Proton's page, 2FA and CAPTCHA included. Home Assistant
never holds a Proton credential, and this app never sees your password.

Install the integration as well, or Home Assistant will not know the folder exists: see the
[repository README](../README.md) for the four steps and for troubleshooting.

```
  Proton's sign-in page ──approve──▶ this app ──session──▶ /data/auth-session.json
                                          │
                                          └── runs proton-drive CLI ──▶ Proton Drive
```

## Install

1. **Settings → Apps → App Store → ⋮ → Repositories** → add
   `https://github.com/TheDave94/ha-proton-backup`.
2. Install **Proton Drive Backup**, start it, open it.
3. Press **Sign in to Proton**, approve on the page Proton opens. The panel says **Connected** only
   after the folder listing works.
4. Press **Back up now** once, to make and upload the first copy.

Then pair the integration with the code on the panel
(**Settings → Devices & services → + Add integration → Proton Drive Backup**).

## Options

Saved in the app's configuration, read at start-up from `/data/options.json`.

| Option | Default | Range | What it does |
|---|---|---|---|
| `folder` | `HomeAssistant` | any name | the folder inside `/my-files` where copies are written; created on first use if Proton does not have it |
| `keep_automatic` | `7` | 1–90 | how many `Automatic…` copies to keep in Proton |
| `keep_other` | `3` | 0–90 | how many manual copies to keep in Proton |

Retention is applied in Proton only, when you press prune on the panel and after each backup the app
makes itself. Home Assistant's own retention is separate and untouched. Restart the app after
changing options; the `prune:` line in the log prints the counts actually in use.

## Where the session lives

`PROTON_DRIVE_CREDENTIALS_STORE=unsafe_file` and `PROTON_DRIVE_CACHE_DIR=/data`, so the Proton session
is a file under `/data` inside the app's own volume. The CLI's other stores are
`keychain` (needs an OS keyring, which a container has not) and `pass` (needs a GPG key generated at
first run).

A plaintext session in a private volume is the honest trade for a container: the boundary is the
volume, it is never served over HTTP, and it never leaves the box.

`/data/api_token` is a different thing, and not a Proton credential: it is a code this app generates
once and shows on the panel, and the integration must present it. It exists so another container on
the internal network cannot list or remove your copies through this app's HTTP routes. Delete the file
to replace the code; the integration entry then has to be re-added with the new one.

## What the app serves

| Route | What it does |
|---|---|
| `/` | the panel: sign-in state, copies in Proton, one button each |
| `/login` | starts Proton's CLI sign-in and shows the address Proton prints |
| `/status` | sign-in state and that address, as JSON, so the panel can update itself |
| `/backup` | asks Supervisor for a backup, downloads it, uploads it to Proton, then prunes |
| `/prune` | applies the retention counts now |
| `/verify[/<name>]` | downloads a copy from Proton, hashes it and parses it, as JSON |
| `/download/<name>`, `/delete/<name>` | hand one copy back, or trash it in Proton |
| `/v1/health`, `/v1/list`, `/v1/files/<name>` | the contract the integration uses, Bearer token required |

## What it does and does not do

- It asks Supervisor for a backup, downloads it, uploads it to Proton, and prunes older copies in
  Proton. It never deletes a Home Assistant backup; there is no route that can.
- Every removal is a `trash`. Proton's `delete` only accepts items already in the trash, so a trash is
  what works, and Proton's own trash window still applies.
- Retention counts are separate for automatic and manual copies, so a burst of manual copies cannot
  push out the scheduled ones.
- It has no scheduler of its own. Home Assistant's schedule is the schedule; this app adds a location
  to it and offers **Back up now** for a one-off.
- It cannot restore. Restores are Home Assistant's screen: **Settings → System → Backups**.
