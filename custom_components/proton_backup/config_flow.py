"""Config flow: point Home Assistant at one Proton Drive folder.

The login itself does **not** happen here on purpose. Proton's abuse check answers an unattended
password login with a CAPTCHA (HTTP 422, code 9001), which no container can complete. Instead you
authenticate rclone once, interactively, somewhere else, and paste the resulting token block below. Home Assistant then only
holds a session token, never the Proton password.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.core import HomeAssistant

from .const import (
    CONF_FOLDER,
    CONF_RCLONE_BIN,
    CONF_RCLONE_CONF,
    CONF_REMOTE,
    DEFAULT_FOLDER,
    DEFAULT_REMOTE,
    DOMAIN,
    RCLONE_CONF_NAME,
    STORAGE_SUBDIR,
    CONF_SIDECAR_TOKEN,
    CONF_SIDECAR_URL,
    CONF_TRANSPORT,
    DEFAULT_TRANSPORT,
    TRANSPORT_RCLONE,
    TRANSPORT_SIDECAR,
)
from .rclone import Rclone, RcloneError, ensure_private_dir

_LOGGER = logging.getLogger(__name__)

STEP_USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_TRANSPORT, default=DEFAULT_TRANSPORT): vol.In(
            [TRANSPORT_RCLONE, TRANSPORT_SIDECAR]
        ),
        vol.Required(CONF_FOLDER, default=DEFAULT_FOLDER): str,
        # rclone transport
        vol.Optional(CONF_REMOTE, default=DEFAULT_REMOTE): str,
        vol.Optional(CONF_RCLONE_CONF, default=""): str,   # the token stanza, pasted
        vol.Optional(CONF_RCLONE_BIN): str,                # path to rclone, if already on disk
        # sidecar transport (Proton's own open SDK behind a small HTTP service)
        vol.Optional(CONF_SIDECAR_URL, default="http://localhost:8787"): str,
        vol.Optional(CONF_SIDECAR_TOKEN, default=""): str,
    }
)


async def _validate(hass: HomeAssistant, data: dict[str, Any]) -> None:
    """Prove the chosen transport answers before an entry is created."""
    if data.get(CONF_TRANSPORT) == TRANSPORT_SIDECAR:
        from homeassistant.helpers.aiohttp_client import async_get_clientsession

        from .sidecar import Sidecar, SidecarError

        sidecar = Sidecar(
            async_get_clientsession(hass),
            data[CONF_SIDECAR_URL],
            data[CONF_SIDECAR_TOKEN],
        )
        try:
            await sidecar.health()
        except SidecarError as ex:
            from .rclone import RcloneError as _RcloneError

            raise _RcloneError(str(ex)) from ex
        return
    await _validate_rclone(hass, data)


async def _validate_rclone(hass: HomeAssistant, data: dict[str, Any]) -> None:
    """Write the token file (once, 0600) and prove the rclone remote answers."""
    base = Path(hass.config.path(STORAGE_SUBDIR))
    ensure_private_dir(base)
    conf_path = base / RCLONE_CONF_NAME
    conf_path.write_text(data[CONF_RCLONE_CONF], encoding="utf-8")
    os.chmod(conf_path, 0o600)

    rclone = Rclone(data.get(CONF_RCLONE_BIN) or base / "rclone", conf_path)
    await rclone.check_remote(data[CONF_REMOTE])


class ProtonBackupConfigFlow(ConfigFlow, domain=DOMAIN):
    """One entry per Proton folder."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}

        if user_input is not None:
            remote = user_input[CONF_REMOTE].strip()
            folder = user_input[CONF_FOLDER].strip().strip("/")
            await self.async_set_unique_id(f"{user_input.get(CONF_TRANSPORT, DEFAULT_TRANSPORT)}:{remote}:{folder}")
            self._abort_if_unique_id_configured()

            transport = user_input.get(CONF_TRANSPORT, DEFAULT_TRANSPORT)
            data = {
                CONF_TRANSPORT: transport,
                CONF_REMOTE: remote,
                CONF_FOLDER: folder,
                CONF_RCLONE_CONF: str(
                    Path(self.hass.config.path(STORAGE_SUBDIR)) / RCLONE_CONF_NAME
                ),
            }
            if transport == TRANSPORT_SIDECAR:
                data[CONF_SIDECAR_URL] = user_input.get(CONF_SIDECAR_URL, "").rstrip("/")
                data[CONF_SIDECAR_TOKEN] = user_input.get(CONF_SIDECAR_TOKEN, "")
            if user_input.get(CONF_RCLONE_BIN):
                data[CONF_RCLONE_BIN] = user_input[CONF_RCLONE_BIN]

            try:
                await _validate(self.hass, data)
            except RcloneError as ex:
                _LOGGER.error("Proton remote check failed: %s", ex)
                errors["base"] = "cannot_connect"
            except OSError:
                errors["base"] = "cannot_write_token"
            else:
                return self.async_create_entry(
                    title=f"Proton Drive ({remote}:{folder})", data=data
                )

        return self.async_show_form(
            step_id="user", data_schema=STEP_USER_SCHEMA, errors=errors
        )
