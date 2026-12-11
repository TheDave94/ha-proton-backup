"""Constants for the Proton Drive backup agent.

The agent's job is narrow on purpose: Home Assistant already builds, encrypts and names the
archive and already owns the schedule and retention. This integration only stores the bytes in
Proton Drive and hands them back. Every decision that could corrupt a backup stays in core.
"""

from __future__ import annotations

from typing import Final

DOMAIN: Final = "proton_backup"

#: Written next to every archive. Home Assistant's backup list needs metadata that Proton (and
#: rclone's listing) cannot provide, so each uploaded ``<name>.tar`` gets ``<name>.tar.metadata.json``.
METADATA_SUFFIX: Final = ".metadata.json"

#: Defaults for the config flow.
DEFAULT_REMOTE: Final = "proton"
DEFAULT_FOLDER: Final = "HomeAssistant"

#: Where the token file and (optionally) the rclone binary are kept. Inside ``.storage`` so it is
#: never backed up itself and never served over HTTP.
STORAGE_SUBDIR: Final = f".storage/{DOMAIN}"
RCLONE_CONF_NAME: Final = "rclone.conf"
RCLONE_BIN_NAME: Final = "rclone"

#: rclone talks to Proton over its protondrive backend; every operation goes through the CLI so the
#: Proton session is one long-lived token, never a password replayed on every backup.
DEFAULT_TIMEOUT: Final = 120
UPLOAD_TIMEOUT: Final = 3600

CONF_RCLONE_CONF: Final = "rclone_conf"
CONF_REMOTE: Final = "remote"
CONF_FOLDER: Final = "folder"
CONF_RCLONE_BIN: Final = "rclone_bin"

#: Transport selection. ``sidecar`` is the future-proof one (Proton's own open SDK behind a small
#: HTTP service); ``rclone`` stays as the fallback because the SDK's session bootstrap is the one
#: piece not yet verified. Flip DEFAULT_TRANSPORT once the sidecar runs.
CONF_USERNAME: Final = "username"
CONF_PASSWORD: Final = "password"

CONF_TRANSPORT: Final = "transport"
CONF_SIDECAR_URL: Final = "sidecar_url"
CONF_SIDECAR_TOKEN: Final = "sidecar_token"
TRANSPORT_CLI: Final = "cli"
TRANSPORT_SIDECAR: Final = "sidecar"
TRANSPORT_RCLONE: Final = "rclone"
DEFAULT_TRANSPORT: Final = TRANSPORT_SIDECAR
