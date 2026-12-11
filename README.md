# Proton Drive Backup

Offsite copies of your Home Assistant backups, in Proton Drive.

[![Open your Home Assistant instance and add this repository.](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg?url=https%3A%2F%2Fgithub.com%2FTheDave94%2Fha-proton-backup)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?url=https%3A%2F%2Fgithub.com%2FTheDave94%2Fha-proton-backup)
[![Open your Home Assistant instance and start setting up this integration.](https://my.home-assistant.io/badges/config_flow_start.svg?domain=proton_backup)](https://my.home-assistant.io/redirect/config_flow_start/?domain=proton_backup)

Home Assistant already makes, encrypts and schedules its own backups. This project gives it one more
place to put them: a Proton Drive folder, listed in **Settings → System → Backups** next to your local
location, written on the schedule you already have, and restored from Home Assistant's own restore
screen.

```
  you (browser)
    |
    |  Settings > System > Backups
    v
 +------------------------------------------------------+
 | Home Assistant 2026.12.x                             |
 |                                                      |
 | backup engine                                        |
 |   ProtonBackupAgent                                  |
 |   (integration: one backup agent                     |
 |    per paired app)                                   |
 +------------------------------------------------------+
    |  HTTP :8099, Authorization: Bearer <pairing code>
    |    GET /v1/health    GET /v1/list
    |    PUT | GET | DELETE /v1/files/{name}
    v
 +------------------------------------------------------+
 | the app (Supervisor app, own volume)                 |
 |                                                      |
 | server.py                                            |
 | proton-drive CLI                                     |
 | /data/api_token         = the pairing code           |
 | /data/auth-session.json                              |
 |                           ^ the Proton session       |
 |                             lives here               |
 +------------------------------------------------------+
    |
    |  Proton's own protocol (the CLI holds the session)
    v
 +------------------------------------------------------+
 | Proton Drive   /my-files/HomeAssistant/              |
 |   Automatic_backup_<id>.tar                          |
 |   Automatic_backup_<id>.tar.metadata.json            |
 +------------------------------------------------------+
```

The Proton session lives in the app's data volume and nowhere else. Home Assistant holds a pairing
code, never a Proton password.

## Why two pieces

Proton publishes no Drive API and no app-password mechanism. The only supported sign-in is their own
CLI's browser flow, where you approve the sign-in on Proton's own page, 2FA and CAPTCHA included.

A Home Assistant integration cannot run that flow: it has no browser to drive Proton's page, and no
place to keep the session it would produce. So the work is split:

- **The app** runs Proton's CLI, performs the sign-in once, keeps the session in its own volume, and
  serves five small HTTP calls: health, list, upload, download, delete.
- **The integration** registers a `backup` platform agent, so Home Assistant itself writes to Proton
  through that HTTP contract. Home Assistant keeps owning the archive, the encryption, the schedule
  and the retention; the integration only moves bytes.

Neither piece reads your local backup location. Proton is written by Home Assistant's backup engine
directly, so losing or corrupting the local copy cannot take the offsite copy with it.

## Install

1. **Add this repository** — press the badge above, or **Settings → Apps → App Store → ⋮ →
   Repositories** and paste `https://github.com/TheDave94/ha-proton-backup`. The badge opens your own
   instance and asks for one confirmation, so there is nothing to type.
2. **Install the app** and sign in: **Settings → Apps → App Store → Proton Drive Backup → Install**,
   start it, open it, press **Sign in to Proton**, approve on the page Proton opens. The panel says
   **Connected** when the folder listing works, which is the only proof of a usable session.
3. **Restart once**: the app carries the integration and places it in `/config/custom_components` on its
   first start, so there is nothing to download separately. Home Assistant only loads it after a restart,
   and the app's page offers the button. **After that restart the app pairs the integration itself** — it
   fills in Home Assistant's own setup dialog with the code it already holds, so there is no code to copy
   and no integration to add by hand. If that has not happened a minute later, the code is on the panel
   with a *Pair now* button.
4. **Enable the location**: **Settings → System → Backups → ⋯ → Settings → Locations** → enable
   *Proton Drive*. Then let a backup run, scheduled or **Back up now** on the panel.

A working backup reports its agents without a failure, for example
`[hassio.local, synology_dsm, proton_backup.<entry>]`.

## What it does

- Adds Proton Drive as a backup location Home Assistant writes to itself, on its own schedule.
- Writes Home Assistant's naming, so a copy in Proton has the same name as the one in Home Assistant,
  with a `.metadata.json` sidecar beside it so the backup list can be rebuilt from Proton alone.
- Trashes rather than deletes. Proton's `delete` only accepts items already in the trash, so every
  removal is a `trash`, and Proton's own trash window still applies.
- Separates retention for automatic and manual copies (`keep_automatic`, `keep_other`), so a burst of
  manual copies cannot push out the scheduled ones.
- Reports failures where you look: a location that cannot be listed shows as unavailable in
  **Settings → System → Backups**, and the app's panel names the step that failed, in the CLI's own
  words.

## What it does not do

- **No restore screen of its own.** Restores are Home Assistant's: **Settings → System → Backups**,
  pick a copy, restore. The app can hand you a file, it cannot restore for you.
- **No encryption of its own.** Home Assistant encrypts the archive before the integration or the app
  ever sees it. The backup password is Home Assistant's.
- **No stored Proton password**, and no silent re-sign-in. When the session ends you sign in again in
  the app, one page, one approval.
- **No scheduler inside the app.** Home Assistant's backup schedule drives this, the app is one more
  location on it, not a second schedule.
- **Never deletes a Home Assistant backup.** The app can remove its own uploaded copies from Proton;
  it has no route that touches Home Assistant's backups. Removing the integration entry leaves the
  copies in Proton alone.
- **Nothing else to install.** The integration talks only to the app, on port 8099, and finds it by
  itself; there is no third component, no rclone, no external service.
- **No HACS requirement.** HACS cannot install an app, so it was never the shorter path: the app ships
  the integration and installs it. Adding this repository to HACS still works if you prefer updates that
  way, and it is not needed for a fresh install.

## Verify a copy

An archive nobody has read back is a copy, not a backup. The app can read one, from the bytes Proton
returns rather than the bytes it uploaded. Open the app's panel and add `verify` to the address
(`…/api/hassio_ingress/<token>/verify`); it downloads the newest `.tar` into the app's own volume,
reports the SHA-256 of what came back, and tries to parse it as a tar archive. The answer is JSON:
`name`, `size`, `sha256`, `format`, `readable`, `members`. A measured run reported a plain `tar` with
3 members. Name a specific copy with `/verify/<name>.tar`. If it cannot parse, it says so instead of
reporting success.

## Troubleshooting

Look at two things first: the app's panel (is the account **Connected**?) and the app's log
(**Settings → Apps → Proton Drive Backup → Log**). For a support thread, **Settings → Devices &
services → Proton Drive Backup → Download diagnostics** gives you the entry with the pairing code and
the address redacted.

| Symptom | What it means | What to do |
|---|---|---|
| The sign-in link no longer works, or Proton rejects it | Proton's sign-in links expire in minutes. The app discards a ticket older than 180 seconds and mints a fresh one when the panel is opened | Open the panel again and use the link it shows now. Do not reuse a link you copied earlier |
| The panel says **Not connected** after approving | Proton never confirmed. The app only reports success when the folder listing itself succeeds, not when the CLI prints "Authentication successful" | Press **Try signing in again**; the CLI's own output is shown under the state, and the app reports "sign-in reported success, but the folder did not open" when that is what happened |
| The location is listed as **Unavailable** with only a delete icon | Home Assistant could not list the copies: the app is unreachable, or `/v1/list` answered 401 because the stored pairing code no longer matches the app's | Check the panel says **Connected**; if not, sign in again. Then reload the entry: **Settings → Devices & services → Proton Drive Backup → ⋯ → Reload**. The delete icon removes the *entry*, not the copies in Proton; re-add it and paste the current code |
| Backups ignore Proton | The location is not enabled for the schedule you run | **Settings → System → Backups → ⋯ → Settings → Locations** → enable *Proton Drive*. The next backup's agent list should contain `proton_backup.<entry>` |
| The app log says the options were ignored, or retention never matches what you set | The app reads `/data/options.json`, written by Supervisor when you save options, and only at start-up. Older builds read environment variables instead and silently kept the defaults | Restart the app after changing options, then read its log: the `prune:` line prints `seen=… keep_auto=… keep_other=…` with the numbers actually in use |

## Repository layout

| Path | What it is |
|---|---|
| `addon/` | the Supervisor app: Proton's CLI, the session, the panel, the HTTP contract |
| `addon/integration/` | the integration as the app ships it; generated by `scripts/sync_integration_into_addon.py`, never hand-edited |
| `custom_components/proton_backup/` | the Home Assistant integration: a `backup` platform with one agent per paired app |
| `docs/ARCHITECTURE.md` | how the two pieces fit, what each owns, and where a failure surfaces |
| `bin/verify.sh` | this repository's own gate, run by the land path and by CI |
| `scripts/sync_integration_into_addon.py` | the only writer of `addon/integration/`; `--check` is what keeps the shipped copy honest |
| `scripts/pre_publication_check.sh` | scans the working tree and the pushed tree for secrets before anything goes public |

## Licence

MIT — see `LICENSE`.
