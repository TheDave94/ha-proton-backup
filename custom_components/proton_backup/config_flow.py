"""Config flow: one pairing code, no password.

The Proton login belongs to the app, not to Home Assistant: the app performs Proton's own browser sign-in
and keeps the session in its data volume. This integration is the *backup location* - the thing Home
Assistant's backup screen lists and writes to - and it reaches the app over the internal network.

So the only thing asked here is the code the app shows. It is not a Proton password, it can be regenerated
by deleting the app's token file, and it exists so that another container on the hassio network cannot read
or delete backup copies through the app's API.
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

#: Where the app answers on the internal hassio network. Tried in order; the first that identifies itself
#: as this app wins, so nobody has to know how Supervisor names a container.
CANDIDATES = (
    # The real slug on this install, read from Supervisor: 46571ea0_proton_drive_backup. The rest are the
    # shapes the same name takes when the repository hash or the naming differs, tried in order.
    "http://46571ea0-proton-drive-backup:8099",
    "http://local-proton-drive-backup:8099",
    "http://proton-drive-backup:8099",
    "http://proton_drive_backup:8099",
    "http://127.0.0.1:8099",
)

STEP_USER_SCHEMA = vol.Schema({vol.Required(CONF_SIDECAR_TOKEN): str})


async def _find_app(hass: Any, token: str) -> tuple[str, dict[str, Any]]:
    """Return the first candidate that answers as this app and accepts the code."""
    session = async_get_clientsession(hass)
    last: Exception | None = None
    for base in CANDIDATES:
        sidecar = Sidecar(session, base, token)
        try:
            health = await sidecar.health()
        except (SidecarError, OSError) as ex:  # unreachable is expected for most candidates
            last = ex
            continue
        if health.get("name") != "proton_drive_backup":
            continue
        await sidecar.list_files()  # proves the code is accepted, not just that the app is up
        return base, health
    raise SidecarError(f"no Proton Drive Backup app answered; last error: {last}")


class ProtonBackupConfigFlow(ConfigFlow, domain=DOMAIN):
    """One entry per Proton account, bound to the app that holds its session."""

    VERSION = 3

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        placeholders: dict[str, str] = {}

        if user_input is not None:
            token = user_input[CONF_SIDECAR_TOKEN].strip()
            try:
                base, health = await _find_app(self.hass, token)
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
