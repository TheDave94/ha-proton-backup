"""Config flow: one click, then Proton's own sign-in page.

There is nothing to paste and nothing to install besides this integration. The flow fetches Proton's CLI,
starts `auth login`, and hands the operator Proton's real sign-in URL - the same browser flow the app used,
because that is the only login Proton supports for Drive. No password is ever entered into Home Assistant,
so there is nothing to replay and no abuse check to trip.

One subtlety worth writing down: the CLI does **not** exit when sign-in succeeds; it keeps event
subscriptions running. Measured, not assumed. So success is detected from its own line, and the process is
ended afterwards.
"""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    CONF_FOLDER,
    CONF_RCLONE_BIN,
    CONF_RCLONE_CONF,
    CONF_TRANSPORT,
    DEFAULT_FOLDER,
    DOMAIN,
    STORAGE_SUBDIR,
    TRANSPORT_CLI,
)
from .pcli import Cli, CliError, async_ensure_cli
from .rclone import ensure_private_dir

_LOGGER = logging.getLogger(__name__)

LOGIN_TIMEOUT = 180


async def _prepare(hass: HomeAssistant) -> tuple[Cli, Path]:
    base = Path(hass.config.path(STORAGE_SUBDIR))
    ensure_private_dir(base)
    session = async_get_clientsession(hass)
    binary = await async_ensure_cli(session, hass, base / "proton-drive")
    return Cli(binary, base), binary


class ProtonBackupConfigFlow(ConfigFlow, domain=DOMAIN):
    """Sign in once; afterwards Home Assistant owns the backups and Proton owns the bytes."""

    VERSION = 4

    def __init__(self) -> None:
        self._proc: asyncio.subprocess.Process | None = None
        self._url: str | None = None
        self._log: list[str] = []
        self._cli: Cli | None = None
        self._binary: Path | None = None

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Start Proton's sign-in, then wait for it on the same form."""
        if user_input is not None and self._url is not None:
            return await self.async_step_approve()
        errors: dict[str, str] = {}
        try:
            self._cli, self._binary = await _prepare(self.hass)
        except CliError as ex:
            _LOGGER.error("cannot prepare the Proton CLI: %s", ex)
            return self.async_show_form(
                step_id="user",
                data_schema=vol.Schema({}),
                errors={"base": "cli"},
                description_placeholders={"detail": str(ex)[:300]},
            )

        assert self._cli is not None
        if self._proc is not None and self._proc.returncode is None:
            # already started: re-show the address rather than open a second sign-in
            return self.async_show_form(
                step_id="user",
                data_schema=vol.Schema({}),
                description_placeholders={"url": self._url or "", "log": "\n".join(self._log[-6:])},
            )
        proc = await asyncio.create_subprocess_exec(
            str(self._binary),
            "auth",
            "login",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=self._cli._env,
        )
        self._proc = proc
        assert proc.stdout is not None
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and self._url is None:
            line = await proc.stdout.readline()
            if not line:
                break
            text = line.decode(errors="replace").rstrip()
            self._log.append(text)
            for token in text.split():
                if token.startswith("https://"):
                    self._url = token
                    break

        if self._url is None:
            errors["base"] = "no_url"
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema({}),
            errors=errors,
            description_placeholders={
                "url": self._url or "(Proton did not print an address)",
                "log": "\n".join(self._log[-6:]),
            },
        )

    async def async_step_approve(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Wait for Proton to confirm, then create the entry."""
        assert self._proc is not None and self._cli is not None
        assert self._proc.stdout is not None

        done = False
        deadline = time.monotonic() + LOGIN_TIMEOUT
        while time.monotonic() < deadline and not done:
            try:
                line = await asyncio.wait_for(self._proc.stdout.readline(), 5)
            except TimeoutError:
                continue
            if not line:
                break
            text = line.decode(errors="replace").rstrip()
            self._log.append(text)
            if "Authentication successful" in text:
                done = True
                break

        if not done:
            return self.async_show_form(
                step_id="user",
                data_schema=vol.Schema({}),
                errors={"base": "login"},
                description_placeholders={
                    "url": self._url or "",
                    "log": "\n".join(self._log[-6:]),
                },
            )

        # The CLI keeps running after success; end it, then prove the session works.
        try:
            self._proc.terminate()
            await asyncio.wait_for(self._proc.wait(), 10)
        except (TimeoutError, ProcessLookupError):
            pass

        try:
            await self._cli.list_files(f"/my-files/{DEFAULT_FOLDER}")
        except CliError as ex:
            # Reported as a failure rather than a warning: an entry created on an unproved session is a
            # backup location that silently fails at 03:00.
            _LOGGER.error("sign-in was reported successful but the folder could not be read: %s", ex)
            return self.async_show_form(
                step_id="user",
                data_schema=vol.Schema({}),
                errors={"base": "not_verified"},
                description_placeholders={"url": self._url or "", "log": f"{ex}"[:300]},
            )

        assert self._binary is not None
        await self.async_set_unique_id(str(self._binary.parent))
        self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title=f"Proton Drive ({DEFAULT_FOLDER})",
            data={
                CONF_TRANSPORT: TRANSPORT_CLI,
                CONF_FOLDER: DEFAULT_FOLDER,
                CONF_RCLONE_BIN: str(self._binary),
                CONF_RCLONE_CONF: str(self._binary.parent),
            },
        )

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        """Proton sessions expire; start the same sign-in again rather than fail at 03:00."""
        return await self.async_step_user()
