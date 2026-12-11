# Architecture

Proton Drive Backup is one product in two pieces with one boundary between them: an HTTP contract
over the internal Supervisor network. This document says what each piece owns, what crosses that
boundary, and where a failure surfaces.

## The two pieces

| | The app (`addon/`) | The integration (`custom_components/proton_backup/`) |
|---|---|---|
| Runs as | a Supervisor app, its own container and volume | Python inside Home Assistant |
| Owns | the Proton session, Proton's CLI, retention in Proton | the `backup` platform agent Home Assistant uses as a location |
| Holds a Proton credential | yes, the CLI session in `/data` | no |
| Holds a pairing code | yes, generated once in `/data/api_token` | yes, pasted in from the panel |
| Deletes a Home Assistant backup | never; it has no route for it | only when you delete one in Home Assistant |

Neither piece reads another backup location. Home Assistant's backup engine writes to the Proton
agent directly, which is why a broken local location cannot take the offsite copy with it.

```
  you ──────────────────────────────────────────────────────────────┐
        │                                                          │
        │ Settings > System > Backups            app panel (ingress)│
        ▼                                                          ▼
 +------------------------------------------------------+   +----------------------+
 | Home Assistant backup engine                         |   | app: server.py       |
 |   ProtonBackupAgent  (backup.py)                     |   |  /data/auth-session  |
 |     _SidecarTransport ─────────┐                     |   |  /data/api_token     |
 +--------------------------------┼─────────────────────+   |  proton-drive CLI ───┼──▶ Proton
                                  │ HTTP, Bearer token      +----------------------+
                                  └───────────────▶ :8099 /v1/health  /v1/list
                                                          PUT /v1/files/{name}
                                                          GET /v1/files/{name}
                                                          DELETE /v1/files/{name}
```

The Proton session is at `/data/auth-session.json` inside the app's volume. `PROTON_DRIVE_CACHE_DIR`
and `PROTON_DRIVE_CREDENTIALS_STORE=unsafe_file` are set in the app's image; a container has no OS
keyring, so the CLI's own file store is the only working option. Home Assistant's side of the boundary
is one bearer token, not a Proton credential.

## Why not one piece

Proton has no published Drive API and no app passwords. The only supported sign-in is Proton's CLI
browser flow. An integration cannot run it, and a container has no keyring for the session it
produces. An earlier attempt downloaded Proton's CLI into Home Assistant itself (`pcli.py` is that
path); it failed with a `FileNotFoundError` on a path that existed, which is exactly the class of
failure that costs days. The app exists so the sign-in happens once, in the one place Proton supports.

The cost of the split is a second container and a token to pair. The benefit is that no Proton
password, and no Proton session, is ever in Home Assistant's configuration, its `.storage` or its
backups.

## What crosses the boundary

| Method | Path | Body | Answer |
|---|---|---|---|
| GET | `/v1/health` | — | `{"ok": true, "name": "proton_drive_backup", "api": 1, "folder": …}`; no token, used for pairing |
| GET | `/v1/list` | — | `{"files": [{name, size, modified}]}` |
| PUT | `/v1/files/{name}` | the archive bytes | `{"name": …, "size": …}`; trashes an existing copy of that name first |
| GET | `/v1/files/{name}` | — | the archive bytes |
| DELETE | `/v1/files/{name}` | — | `{"ok": true}`; a trash |

Names are treated as file names: anything containing `/` or starting with `.` is refused, so the
contract cannot be walked out of the backup folder. Everything but `/v1/health` requires
`Authorization: Bearer <pairing code>`, which is also why a second container on the internal network
cannot read or remove your copies.

Pairing itself is discovery plus proof: the config flow tries the container names Home Assistant gives
the app on port 8099, requires `name == "proton_drive_backup"` from health, then performs a listing
with your code before it will create an entry. A wrong code fails at that listing, not at the next
backup.

## A backup, end to end

1. Home Assistant's backup engine calls `ProtonBackupAgent.async_upload_backup` with an open stream.
2. `_SidecarTransport.upload_stream` spools the stream to a temporary file, so the PUT carries a
   `Content-Length`. Streaming it straight through produced a truncated response ("Not enough data to
   satisfy content length header") and aborted the backup.
3. `PUT /v1/files/{name}`: the app spools the body to `/data/upload/<name>`, trashes any existing copy
   of the same name, then runs `proton-drive filesystem upload --skip-thumbnails`.
4. Only after the bytes are stored does the integration write `<name>.tar.metadata.json` beside them.
   The order is the invariant: a listing must never advertise a backup whose archive is missing or
   partial. `tests/test_backup_agent.py` asserts the ordering.
5. The app does not prune on this path. Retention in Proton is applied when you press prune on the
   panel, or when the app makes its own copy with **Back up now**; both log the counts they used.

The `.metadata.json` sidecar exists because Proton returns bytes, not Home Assistant's backup metadata.
`async_list_backups` rebuilds `AgentBackup` objects from those sidecars; an unreadable one hides only
its own archive, with a warning, rather than dropping the whole listing.

A listing walks the same path in reverse (`GET /v1/list`, then a metadata read per archive), and a
restore is a download: `GET /v1/files/{name}`, where the app downloads into a fresh staging directory
and streams whatever lands there. Downloading straight to a path that could already exist truncated
the response and aborted Home Assistant's restore.

## Retention, and what is not in this project

There are two retentions, and they do not overlap:

- **Home Assistant's**, applied to its own copies, including the ones on the Proton location. The
  integration implements `async_delete_backup` because core calls it; it removes the archive and its
  sidecar from Proton, and nothing else.
- **The app's**, applied to its folder by name (`Automatic…` vs everything else), using
  `keep_automatic` and `keep_other`. Every removal is a `trash`: Proton's `delete` only accepts items
  already in the trash, so `trash` is the operation that works, and Proton's trash window still holds
  the copy for a while afterwards.

Encryption is Home Assistant's, before the bytes reach either piece. There is no scheduler in the app
(Home Assistant's schedule is the schedule), no restore screen of its own (that is Home Assistant's),
and no sweep that deletes orphans: an orphaned sidecar is logged and ignored, because a backup tool
that deletes on its own is how people lose backups.

`custom_components/proton_backup/backup.py` also keeps an rclone transport and an in-process CLI
transport. Both are reachable only from entries created by older versions; the config flow today
creates `transport: sidecar` entries exclusively, which is the app's HTTP contract. `sidecar/` in this
repository is an earlier Node service around the same CLI: it listens on 8787 with different paths,
is not probed by the pairing flow, and is not part of an install.

## Where a failure surfaces

| Failure | Where you see it |
|---|---|
| wrong pairing code | the add-integration dialog: "Could not reach the app with that code", with the reason |
| not signed in, or session expired | the app panel says **Not connected**; `/v1/list` answers 401, so the location shows as unavailable in Settings → System → Backups |
| app stopped or unreachable | the location is unavailable, and a backup reports a failed agent while other locations still succeed |
| upload rejected by Proton | the agent raises `BackupAgentError` carrying the CLI's stderr; the backup reports that location as failed |
| options changed but not applied | the app reads `/data/options.json` at start-up only; its `prune:` log line prints the counts in use |
| a copy that will not parse | `/verify` answers `readable: false`, and names what failed |

The app never hides the CLI's words: every route that can fail returns its stderr, which is the only
instrument available for a protocol Proton does not document.

## Verifying the pieces

- `bin/verify.sh` is the repository gate: publication scan over the working and pushed trees, manifest
  URL check, `py_compile`, the agent invariants, and `node --check` on the old sidecar.
- `tests/test_backup_agent.py` runs without Home Assistant and without a network, and pins the four
  invariants: archive before sidecar, download matched by `backup_id`, delete removes both objects and
  a missing backup raises, and an unreadable sidecar hides nothing else.
- `/verify` on the app reads back what Proton actually stored: size, SHA-256, tar format and member
  count, from the bytes Proton returned.
