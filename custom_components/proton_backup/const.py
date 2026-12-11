"""Names shared by the integration's modules, in one place.

The agent's job is narrow on purpose: Home Assistant builds, encrypts and names the archive and owns
the schedule and retention. This integration only stores the bytes in the app's Proton Drive folder
and hands them back, so every decision that could corrupt a backup stays in core.
"""

from __future__ import annotations

from typing import Final

DOMAIN: Final = "proton_backup"

#: Written next to every archive. Home Assistant's backup list needs metadata the app cannot provide,
#: so each uploaded ``<name>.tar`` gets ``<name>.tar.metadata.json``.
METADATA_SUFFIX: Final = ".metadata.json"

DEFAULT_REMOTE: Final = "proton"
DEFAULT_FOLDER: Final = "HomeAssistant"

CONF_REMOTE: Final = "remote"
CONF_FOLDER: Final = "folder"

#: The app the integration is paired with. It holds the Proton session and runs Proton's own CLI;
#: Home Assistant holds only the bearer token and the base URL.
CONF_TRANSPORT: Final = "transport"
CONF_SIDECAR_URL: Final = "sidecar_url"
CONF_SIDECAR_TOKEN: Final = "sidecar_token"
TRANSPORT_SIDECAR: Final = "sidecar"
