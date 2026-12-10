# Proton Drive sidecar

The sidecar owns the Proton session so Home Assistant never holds one, and exposes exactly the four
operations a backup location needs.

## Why this and not the SDK directly

Measured on 2026-12-10 from `@protontech/drive-sdk@0.25.0` (`dist/interface/index.d.ts`): the
constructor requires `httpClient`, `entitiesCache`, `cryptoCache`, `account`, `openPGPCryptoModule`,
`srpModule`, `featureFlagProvider`, `latestEventIdProvider`. That is a **client** library — the host
must implement Proton's SRP login, key unlock and crypto wiring itself, and Proton publishes no
package that does (`npm search @protontech` returns crypto, openpgp, telemetry, mutex… and no account
or auth package). Proton's own CLI does exactly that job, built on the same SDK, and ships as a
binary. So the sidecar drives the **first-party CLI**:

- not rclone's backend, which its own docs call Tier 4 / "currently in Beta", reverse-engineered by
  reading Proton's client and watching browser traffic;
- not a closed CLI inside the Home Assistant container, which is what the `LouisBrunner` integration
  does — here it is at least behind an HTTP boundary, in its own container and volume.

## Contract (consumed by `custom_components/proton_backup/sidecar.py`)

| Method | Path | Result |
|---|---|---|
| GET | `/health` | `{"ok": true, "folder": ..., "cli": "<version>"}` — no auth |
| GET | `/list` | `{"files": [{"name": "...", "size": 123, "uid": null}]}` |
| PUT | `/files/{name}` | archive bytes in, `{"name": ..., "size": ...}` out |
| GET | `/files/{name}` | archive bytes out |
| DELETE | `/files/{name}` | `{"ok": true}`; 404 when absent |

Bearer auth on everything except `/health`. Names are treated as file names, so traversal is refused.

## One-time login

The CLI authenticates interactively and stores the session in a credential store. A container has no
OS keyring, so use `pass` (the CLI's documented alternative) and keep it on a volume:

```sh
docker build -t proton-backup-sidecar .
docker run -it --rm -v proton-session:/data --entrypoint proton-drive \
  proton-backup-sidecar auth login
```

Then run it for real:

```sh
docker run -d --name proton-sidecar -p 8787:8787 \
  -e SIDECAR_TOKEN=$(openssl rand -hex 32) \
  -e PROTON_FOLDER=/my-files/HomeAssistant \
  -v proton-session:/data proton-backup-sidecar
```

`PROTON_FOLDER` is the remote path the CLI sees (`filesystem list /my-files` shows the tree; the
folder is created by the first upload).

## Verified vs unverified

Verified from Proton's CLI docs (`ProtonDriveApps/sdk`, `cli/README.md`): `auth login`,
`filesystem list|upload|download`, `--json`, `--skip-thumbnails`, `PROTON_DRIVE_CREDENTIALS_STORE`
= `keychain` or `pass`, `PROTON_DRIVE_CACHE_DIR`, `version`.

Unverified until the first real run: the JSON shape of `filesystem list` (normalised defensively
across `array`, `files`, `children`, `items`) and the delete subcommand (`filesystem delete`, falling
back to `filesystem trash`, with the CLI's own stderr surfaced on failure). Both are isolated in
`src/cli.mjs` so a correction is one function, not a rewrite.
