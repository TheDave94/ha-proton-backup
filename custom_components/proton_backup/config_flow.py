"""Config flow: pair with the app, which is where the Proton session lives.

Why this shape: an integration cannot hold a Proton login unless it runs Proton's CLI, and on a container
install that binary could not be started for reasons the log never explained (`FileNotFoundError` on a path
that existed). The app already signs in correctly, through Proton's own page, in its own image. So the app
owns the session and this integration owns the backup location: Home Assistant lists it, writes to it, and
restores from it, while the Proton password never comes near Home Assistant.

The only thing asked here is the pairing code the app displays. It is not a Proton credential and it can be
replaced by deleting the app's /data/api_token.
"""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    CONF_FOLDER,
    CONF_SIDECAR_TOKEN,
    CONF_SIDECAR_URL,
    CONF_TRANSPORT,
    DOMAIN,
    TRANSPORT_SIDECAR,
)
from .sidecar import Sidecar, SidecarError

_LOGGER = logging.getLogger(__name__)

#: Container names Home Assistant gives the app, most likely first. The real slug on this install is
#: 46571ea0_proton_drive_backup, so that shape comes first; the others cover a different repository hash.
CANDIDATES = (
    "http://46571ea0-proton-drive-backup:8099",
    "http://local-proton-drive-backup:8099",
    "http://proton-drive-backup:8099",
    "http://proton_drive_backup:8099",
    "http://127.0.0.1:8099",
)

STEP_USER_SCHEMA = vol.Schema({vol.Required(CONF_SIDECAR_TOKEN): str})


async def _pair(hass: Any, token: str) -> tuple[str, dict[str, Any]]:
    """Find the app and prove the code is accepted."""
    session = async_get_clientsession(hass)
    last: Exception | None = None
    for base in CANDIDATES:
        sidecar = Sidecar(session, base, token)
        try:
            health = await sidecar.health()
        except (SidecarError, OSError) as ex:
            last = ex
            continue
        if health.get("name") != "proton_drive_backup":
            continue
        await sidecar.list_files()
        return base, health
    raise SidecarError(f"no Proton Drive Backup app answered ({last})")


class ProtonBackupConfigFlow(ConfigFlow, domain=DOMAIN):
    """One entry per paired app."""

    VERSION = 5

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        placeholders: dict[str, str] = {}

        if user_input is not None:
            token = user_input[CONF_SIDECAR_TOKEN].strip()
            try:
                base, health = await _pair(self.hass, token)
            except SidecarError as ex:
                _LOGGER.error("pairing failed: %s", ex)
                errors["base"] = "pairing"
                placeholders["detail"] = str(ex)[:300]
            else:
                await self.async_set_unique_id(base)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=f"Proton Drive ({health.get('folder', 'HomeAssistant')})",
                    data={
                        CONF_TRANSPORT: TRANSPORT_SIDECAR,
                        CONF_SIDECAR_URL: base,
                        CONF_SIDECAR_TOKEN: token,
                        CONF_FOLDER: str(health.get("folder", "HomeAssistant")),
                    },
                )

        return self.async_show_form(
            step_id="user",
            data_schema=STEP_USER_SCHEMA,
            errors=errors,
            description_placeholders=placeholders or None,
        )
