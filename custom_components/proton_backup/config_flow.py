"""Config flow: a Proton address and its password. Nothing else.

The form is deliberately two fields. Everything a user would otherwise have to bring - an rclone binary, a
hand-built token, a sidecar URL - is the integration's problem, not theirs:

* the rclone binary is fetched once from rclone's own release and verified against a pinned SHA-256
  (`binary.py`), and
* the Proton session is created here from the address and password through rclone's own login, and stored
  **obscured**, never in clear.

If Proton asks for a second factor or answers with its abuse challenge (HTTP 422, code 9001), the flow
shows the provider's own words instead of a generic failure, because that message is the difference between
"wrong password" and "Proton wants a CAPTCHA".
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .binary import BinaryError, async_ensure_binary
from .const import (
    CONF_FOLDER,
    CONF_PASSWORD,
    CONF_RCLONE_BIN,
    CONF_RCLONE_CONF,
    CONF_REMOTE,
    CONF_USERNAME,
    DEFAULT_FOLDER,
    DEFAULT_REMOTE,
    DOMAIN,
    RCLONE_BIN_NAME,
    RCLONE_CONF_NAME,
    STORAGE_SUBDIR,
)
from .rclone import Rclone, RcloneError, ensure_private_dir

_LOGGER = logging.getLogger(__name__)

STEP_USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_USERNAME): str,
        vol.Required(CONF_PASSWORD): str,
    }
)


async def _prepare(hass: HomeAssistant, username: str, password: str) -> dict[str, Any]:
    """Make the binary, write the remote with an obscured password, and prove the login works."""
    base = Path(hass.config.path(STORAGE_SUBDIR))
    ensure_private_dir(base)

    session = async_get_clientsession(hass)
    binary = await async_ensure_binary(session, hass, base / RCLONE_BIN_NAME)
    conf = base / RCLONE_CONF_NAME

    rclone = Rclone(binary, conf)
    # `config create` writes the remote non-interactively; `--obscure` means the password never lands on
    # disk in clear. The first command that touches the remote performs the Proton login.
    await rclone.run_config_create(DEFAULT_REMOTE, "protondrive", username, password)
    await rclone.check_remote(f"{DEFAULT_REMOTE}:")

    return {
        CONF_USERNAME: username,
        CONF_FOLDER: DEFAULT_FOLDER,
        CONF_REMOTE: DEFAULT_REMOTE,
        CONF_RCLONE_BIN: str(binary),
        CONF_RCLONE_CONF: str(conf),
    }


class ProtonBackupConfigFlow(ConfigFlow, domain=DOMAIN):
    """One entry per Proton account."""

    VERSION = 2

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        placeholders: dict[str, str] = {}

        if user_input is not None:
            username = user_input[CONF_USERNAME].strip()
            await self.async_set_unique_id(username.lower())
            self._abort_if_unique_id_configured()

            try:
                data = await _prepare(self.hass, username, user_input[CONF_PASSWORD])
            except BinaryError as ex:
                _LOGGER.error("rclone binary problem: %s", ex)
                errors["base"] = "binary"
                placeholders["detail"] = str(ex)
            except RcloneError as ex:
                detail = str(ex)
                _LOGGER.error("Proton login failed: %s", detail)
                # Proton's abuse challenge is a different problem from a bad password, and the user can
                # act on the difference.
                errors["base"] = "captcha" if "9001" in detail or "CAPTCHA" in detail else "auth"
                placeholders["detail"] = detail[:300]
            else:
                return self.async_create_entry(title=username, data=data)

        return self.async_show_form(
            step_id="user",
            data_schema=STEP_USER_SCHEMA,
            errors=errors,
            description_placeholders=placeholders or None,
        )
