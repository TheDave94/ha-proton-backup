"""Config flow: pair with the app, which is where the Proton session lives.

Why this shape: an integration cannot hold a Proton login unless it runs Proton's CLI, and on a container
install that binary could not be started for reasons the log never explained (`FileNotFoundError` on a path
that existed). The app already signs in correctly, through Proton's own page, in its own image. So the app
owns the session and this integration owns the backup location: Home Assistant lists it, writes to it, and
restores from it, while the Proton password never comes near Home Assistant.

What the user meets here is one field and one decision: the app is found before the form is drawn, so the
only thing typed is the code the app's panel shows. Every failure names the next action - install or start
the app, re-copy the code, read the app's log - rather than the exception that produced it.
"""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from aiohttp import ClientError, ClientTimeout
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

#: The pre-flight is a reachability check on one container name, so it is deliberately short: five refused
#: connections are instant, and a name that does not resolve must not hold the form for long.
PROBE_TIMEOUT = ClientTimeout(total=2, connect=1)

#: Pairing runs one real listing in the app, and a cold Proton CLI call in the app is allowed 120s there.
PAIR_TIMEOUT = ClientTimeout(total=150, connect=5)

STEP_USER_SCHEMA = vol.Schema({vol.Optional(CONF_SIDECAR_TOKEN, default=""): str})


class PairingError(Exception):
    """A pairing attempt that failed in a way the form can explain.

    ``key`` is the translation key to show; ``detail`` is only rendered when the string asks for it.
    """

    def __init__(self, key: str, detail: str = "") -> None:
        super().__init__(detail or key)
        self.key = key
        self.detail = detail


async def find_app(hass: Any) -> str | None:
    """Return the base URL of the app that answers, without needing a code.

    ``/v1/health`` is the one route the app serves unauthenticated (daemon/server.py), on purpose: it
    carries no Proton data and it lets this flow say "the app is running" before anything is typed.
    """
    session = async_get_clientsession(hass)
    for base in CANDIDATES:
        try:
            async with session.get(f"{base}/v1/health", timeout=PROBE_TIMEOUT) as resp:
                if resp.status != 200:
                    continue
                health = await resp.json(content_type=None)
        except (ClientError, OSError, TimeoutError, ValueError):
            continue
        if isinstance(health, dict) and health.get("name") == "proton_drive_backup":
            return base
    return None


async def _claim(hass: Any, base: str, token: str) -> dict[str, Any]:
    """Prove the code is accepted, then read the folder the app is configured with."""
    session = async_get_clientsession(hass)
    try:
        async with session.get(
            f"{base}/v1/list",
            headers={"Authorization": f"Bearer {token}"},
            timeout=PAIR_TIMEOUT,
        ) as resp:
            if resp.status in {401, 403}:
                raise PairingError("invalid_code")
            if resp.status >= 400:
                raise PairingError("app_error", f"HTTP {resp.status}")
            await resp.json(content_type=None)
    except (ClientError, OSError, TimeoutError) as ex:
        raise PairingError("app_error", type(ex).__name__) from ex
    except ValueError as ex:
        raise PairingError("app_error", "the answer was not JSON") from ex

    try:
        async with session.get(f"{base}/v1/health", timeout=PROBE_TIMEOUT) as resp:
            if resp.status == 200:
                health = await resp.json(content_type=None)
                if isinstance(health, dict):
                    return health
    except (ClientError, OSError, TimeoutError, ValueError):
        pass
    return {}


async def pair(hass: Any, token: str, base: str | None = None) -> tuple[str, dict[str, Any]]:
    """Find the app and prove the code is accepted."""
    base = base or await find_app(hass)
    if base is None:
        raise PairingError("no_app")
    return base, await _claim(hass, base, token)


class ProtonBackupConfigFlow(ConfigFlow, domain=DOMAIN):
    """One entry per paired app."""

    VERSION = 5

    def __init__(self) -> None:
        self._base: str | None = None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        placeholders: dict[str, str] = {}
        token = str((user_input or {}).get(CONF_SIDECAR_TOKEN) or "").strip()

        if user_input is None or not token:
            self._base = await find_app(self.hass)

        if user_input is not None:
            if not token:
                errors["base"] = "code_required"
            else:
                try:
                    base, health = await pair(self.hass, token, self._base)
                except PairingError as ex:
                    _LOGGER.error("pairing failed: %s", ex)
                    errors["base"] = ex.key
                    if ex.detail:
                        placeholders["detail"] = ex.detail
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

        placeholders["app_status"] = (
            "The Proton Drive Backup app is running beside Home Assistant, so only the code is needed."
            if self._base
            else "No Proton Drive Backup app answered. Install and start it in Settings \u2192 Apps, "
            "then reopen this dialog."
        )

        return self.async_show_form(
            step_id="user",
            data_schema=STEP_USER_SCHEMA,
            errors=errors,
            description_placeholders=placeholders,
        )
