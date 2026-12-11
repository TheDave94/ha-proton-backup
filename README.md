# Proton Drive Backup for Home Assistant

A Home Assistant integration that makes **Proton Drive a real backup location** — not a copy
folder, not an add-on sidecar. Home Assistant writes its own backups to it on its own schedule,
encrypts them, applies retention, reports each location's result separately, and restores straight
from Proton.

Own implementation. Not a fork of `LouisBrunner/ha-proton-drive` or of any add-on.

Requires **Home Assistant 2026.4 or newer** (the release that let integrations register as backup
agents). Tested against the backup agent contract as it exists in core **2026.12.1**.

## Two ways to run this — the app is the recommended one

| | **Home Assistant app** (recommended) | HACS integration |
|---|---|---|
| Who it is for | Home Assistant OS / Supervised | Home Assistant Container / Core, where apps do not exist |
| Sign-in | Proton's own browser flow via their CLI — password never leaves Proton | Proton address + password, through rclone's login |
| What HA holds | nothing Proton-related; the session stays in the app's data volume | the account address and an obscured password |
| Where you see it | the app's own panel, plus Home Assistant's backup screen | Settings → System → Backups as a location |
| Install | add the repository below in **Settings → Apps → App Store → ⋮ → Repositories** | HACS custom repository |

The app is first because Proton publishes no Drive API and no app passwords: their own CLI browser sign-in
is the only login that does not replay a password into their abuse check. The integration exists for
installs that cannot run apps, and it says plainly what it stores.

## Install the app (recommended)

1. Settings → Apps → App Store → ⋮ → **Repositories** → add `https://github.com/TheDave94/ha-proton-backup`
2. Install **Proton Drive Backup**, start it, open it
3. **Sign in to Proton** → approve in Proton's own page (2FA included)
4. **Back up now** once, to create and upload the first copy

## Why a token instead of a password

Proton Drive is end-to-end encrypted and has no public API, so every integration talks to it through
Proton's CLI or rclone. The failure mode to design out is **authentication**, not upload:

- An integration that logs in with a stored password, unattended, on a schedule gets answered with
  Proton's abuse challenge — HTTP 422, `Code=9001`, "please complete CAPTCHA". A container cannot
  complete a CAPTCHA, so the integration can never authenticate and the backup location is dead.
- Therefore this integration **never asks Proton for a password**. You authenticate rclone once,
  interactively, on any machine with a browser. Home Assistant holds only the resulting session
  token, file mode 0600.

## What it does

- Registers as a `backup` platform, so one configured folder appears in **Settings → System →
  Backups** as its own location.
- Streams each archive to Proton with `rclone rcat` — no temp file on the HA host — and reports real
  progress to the backup card.
- Writes a `.metadata.json` sidecar **after** the archive bytes, so a listing can never advertise a
  backup whose archive is missing or incomplete.
- Downloads by streaming (`rclone cat`), deletes both objects, raises `BackupNotFound` for an id it
  does not hold.
- Owns **no** retention logic, no deletion sweeps and no encryption: Home Assistant already does all
  three, and an agent that deletes things on its own is how people lose backups.

## Where this lives

Canonical repository: the estate forge, `David/ha-proton-backup`. Public mirror (what HACS installs
from, and what the manifest points at): `github.com/TheDave94/ha-proton-backup`, pushed one-way from
the canonical repo through a remote named `public`.

## Install

### 1. Provision the token (once, on a machine with a browser)

```sh
brew install rclone            # or: curl https://rclone.org/install.sh | sudo bash
rclone config                  # n) new remote -> name: proton -> storage: protondrive
                               # complete Proton's prompts and the browser/2FA step
rclone config show proton      # this stanza is the token - treat it as a password
```

### 2. Put the integration and an rclone binary on the Home Assistant host

```
/config/custom_components/proton_backup/      # this integration
/config/.storage/proton_backup/rclone         # rclone binary for the host arch, chmod +x
```

A self-downloading binary is deliberately not implemented: an unverified binary fetched at setup is
worse than a manual copy.

### 3. Restart Home Assistant, then add the integration

Settings → Devices & services → **Add integration** → *Proton Drive Backup* → paste the stanza from
step 1. The form validates by listing the remote before the entry is created.

### 4. Add it as a backup location

Settings → System → **Backups** → add the Proton location to your existing backup setup. Do not
create a competing schedule.

### 5. Prove it

Run one backup, then download that archive **from Proton on a different machine** and restore it into
a scratch instance. A copy that has never been restored is not a backup.

## Configuration

| Field | Meaning |
|---|---|
| remote | the rclone remote name from step 1, default `proton` |
| folder | folder inside Proton Drive, default `HomeAssistant` |
| rclone config | the stanza text; stored at `.storage/proton_backup/rclone.conf`, mode 0600 |
| rclone binary | optional path, defaults to `.storage/proton_backup/rclone` |

## Two transports, one agent

| Transport | Status | What it is |
|---|---|---|
| `sidecar` | **default** | `sidecar/` in this repo: a small Node service that owns Proton's own CLI session and speaks HTTP. Proton's SDK is a client library, not a login library (its constructor needs `account`, `srpModule`, `openPGPCrypto` — and no auth package is published), so the CLI is the part we cannot write. HA holds no Proton credential at all. |
| `rclone` | interim, working | rclone's `protondrive` backend. No sidecar to run, but see the risk section below: it is a beta, reverse-engineered client. |

Both implement the same four primitives behind one interface, so choosing between them is a config
value, not a rewrite. `DEFAULT_TRANSPORT` stays `rclone` until the sidecar's session bootstrap is
verified and one restore has been proven through it.

## Transport risk, stated plainly

This integration's transport is **rclone's `protondrive` backend**, and rclone documents it as
**Tier 4, "currently in Beta"**, added in rclone v1.64.0. Proton publishes no API documentation, so
that backend is implemented by reading Proton's open-source client and observing browser traffic, and
rclone warns there may be accounts it is not compatible with.

That means two churn surfaces sit under this project:

1. Home Assistant's **backup agent API** (the new part: integrations as backup locations, 2026.4+).
2. rclone's **Proton backend** (beta third-party implementation of a closed protocol).

Neither is under our control. Practical guards, all of which this project assumes:

- keep the existing local/other-location backup — this integration must never be the only copy;
- **pin the rclone version** and bump it deliberately, never automatically;
- treat every `BackupAgentError` as an incident, not noise: it carries rclone's stderr;
- prove a restore after any rclone bump, before trusting the next upload.

A second transport (Proton's own `proton-drive` CLI, which is first-party but ships a closed binary)
is the planned fallback behind the same agent interface if the beta backend bites.

## Known limits (0.1.0)

- rclone's `protondrive` backend defines what is possible; if Proton changes something, the failure
  appears as a `BackupAgentError` carrying rclone's own stderr in the HA log.
- No deduplication of retried uploads — Home Assistant's timestamped filenames already disambiguate.
- No orphan sweep: a sidecar whose archive was deleted out of band is ignored, never removed.
- One location per config entry; add the integration again for a second Proton folder.

## Development

```sh
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements_test.txt
python3 -m pytest tests -q
python3 -m ruff check .
scripts/sync_manifest_urls.py --check   # manifest URLs match the git remote
```

The agent contract this implements lives in `homeassistant/components/backup/agent.py`; when core
changes it, that file is the reference — not this README.

## Licence

MIT — see `LICENSE`.
