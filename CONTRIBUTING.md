# Contributing

## Ground rules

- The backup agent contract lives in Home Assistant core: `homeassistant/components/backup/agent.py`.
  When core changes, that file wins over anything written here.
- Never let this integration own retention, deletion sweeps or encryption. Home Assistant does all
  three; duplicating them is how a backup tool starts losing backups.
- A failure must be loud. Every rclone error is surfaced as a `BackupAgentError` carrying rclone's
  stderr, because a silently skipped upload is worse than a failed one.
- No password handling. The integration holds a session token produced by an interactive rclone
  login; nothing here may ask Proton for a password.

## Before a PR

```sh
python3 -m ruff check .
python3 -m pytest tests -q
```

`tests/test_rclone.py` runs without Home Assistant and without network, using a stub shell script as
the rclone binary. Keep new tests that cheap.

## Publish layout (maintainer)

The canonical copy lives on the maintainer's private forge; this public repository is a **one-way
mirror** of it, and it is the copy HACS installs. The private hostname is deliberately not written
anywhere in this tree — a public repo must not carry internal infrastructure names, and
`scripts/pre_publication_check.sh` fails the build if one appears.

For contributors nothing changes: open issues and pull requests here. The maintainer pushes from the
private copy through a remote named `public`, and the manifest's `documentation`/`issue_tracker` are
derived from that remote rather than typed by hand:

```sh
scripts/sync_manifest_urls.py --remote "$(git remote get-url public)"
scripts/sync_manifest_urls.py --check        # CI gate
```

Never embed a credential in a remote URL. Use a credential helper or per-push credentials; a token in
`.git/config` is a token in every backup of the checkout.

## Pre-publication gate

```sh
scripts/pre_publication_check.sh     # exit 1 on any finding; also runs in CI
```

It scans every tracked file for credentials, the estate domain, private IP ranges, operator names,
HA webhook ids and JWTs, and checks the manifest points at an https URL. It is the answer to "who
reviews this before it goes public": the script runs in CI on every push, and the operator runs it once
before flipping visibility.

## Releasing

1. Bump `version` in `custom_components/proton_backup/manifest.json` and `pyproject.toml`.
2. `scripts/sync_manifest_urls.py --check` and `scripts/pre_publication_check.sh` must both exit 0.
3. Tag `vX.Y.Z`.
4. HACS reads the tag; no zip artefacts are produced (`zip_release: false`).
