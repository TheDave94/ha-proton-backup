"""Home Assistant's backup platform, so Proton Drive is a backup location like any other.

Home Assistant discovers this module as the ``backup`` platform and asks it for agents. Each paired
app is one agent, so Proton appears in **Settings → System → Backups** next to ``hassio.local``;
Home Assistant itself writes to it on its own schedule, reports success or failure per location, and
restores from it. Nothing here reads another backup location, so a failure in a local location cannot
take the offsite copy with it.

Contract taken from `homeassistant/components/backup/agent.py` at tag 2026.12.1: five abstract
methods, ``domain``/``name``/``unique_id``, and ``agent_id`` derived as ``<domain>.<unique_id>``.
The metadata sidecar is required because the app stores bytes, not Home Assistant's backup metadata,
and ``async_list_backups`` must reconstruct :class:`AgentBackup` objects from it.
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator, Callable, Coroutine
from typing import Any

from homeassistant.components.backup import BackupAgentError, BackupNotFound
from homeassistant.components.backup.agent import BackupAgent
from homeassistant.components.backup.models import AgentBackup
from homeassistant.components.backup.util import suggested_filename
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    CONF_FOLDER,
    CONF_REMOTE,
    CONF_SIDECAR_TOKEN,
    CONF_SIDECAR_URL,
    DEFAULT_FOLDER,
    DEFAULT_REMOTE,
    DOMAIN,
    METADATA_SUFFIX,
)
from .sidecar import Sidecar, SidecarError

_LOGGER = logging.getLogger(__name__)

DATA_BACKUP_AGENT_LISTENERS = f"{DOMAIN}_backup_agent_listeners"


def _entry_name(entry: Any) -> str | None:
    """Return a listed file's name, whatever shape the app sent it in."""
    if isinstance(entry, dict):
        name = entry.get("name") or entry.get("Name")
        return name if isinstance(name, str) else None
    return entry if isinstance(entry, str) else None


class ProtonBackupAgent(BackupAgent):
    """One Proton Drive folder, as a Home Assistant backup location."""

    domain = DOMAIN

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        remote = entry.data.get(CONF_REMOTE, DEFAULT_REMOTE)
        folder = str(entry.data.get(CONF_FOLDER, DEFAULT_FOLDER)).strip("/")
        #: Proton has no "list my drives" concept worth exposing; the folder IS the location.
        self.name = f"Proton Drive ({remote}:{folder})"
        self.unique_id = entry.entry_id
        self._sidecar = Sidecar(
            async_get_clientsession(hass),
            entry.data[CONF_SIDECAR_URL],
            entry.data[CONF_SIDECAR_TOKEN],
        )

    # ---- helpers ---------------------------------------------------------------------------
    async def _read_metadata(self, filename: str) -> AgentBackup | None:
        try:
            raw = b"".join(
                [chunk async for chunk in self._sidecar.download(filename + METADATA_SUFFIX)]
            )
        except SidecarError as ex:
            _LOGGER.debug("no metadata for %s: %s", filename, ex)
            return None
        try:
            return AgentBackup.from_dict(json.loads(raw))
        except (KeyError, TypeError, ValueError) as ex:
            # A damaged sidecar must not hide the archive from the listing: report the file and
            # let Home Assistant show it as unreadable rather than silently dropping a backup.
            _LOGGER.warning("unreadable backup metadata for %s: %s", filename, ex)
            return None

    async def _write_metadata(self, filename: str, backup: AgentBackup) -> None:
        async def once() -> AsyncIterator[bytes]:
            yield json.dumps(backup.as_dict(), default=str, sort_keys=True).encode()

        await self._sidecar.upload(filename + METADATA_SUFFIX, once())

    async def _list(self) -> dict[str, AgentBackup]:
        """Return ``{filename: AgentBackup}`` for every archive that has readable metadata."""
        try:
            files = await self._sidecar.list_files()
        except SidecarError as ex:
            raise BackupAgentError(f"Proton Drive listing failed: {ex}") from ex
        names = {name for name in map(_entry_name, files) if name}
        _LOGGER.debug("listing returned %d names, e.g. %r", len(names), sorted(names)[:3])
        backups: dict[str, AgentBackup] = {}
        for name in sorted(names):
            if not name.endswith(METADATA_SUFFIX):
                continue
            filename = name[: -len(METADATA_SUFFIX)]
            if filename not in names:
                # Orphan sidecar: the archive was deleted out of band. Ignore it here; a sweep
                # belongs in a later version so this one never deletes anything by itself.
                _LOGGER.debug("orphan metadata without archive: %s", name)
                continue
            backup = await self._read_metadata(filename)
            if backup is not None:
                backups[filename] = backup
        return backups

    async def _lookup(self, backup_id: str) -> tuple[str, AgentBackup]:
        """Return the filename and metadata of one backup, by Home Assistant's id."""
        for filename, backup in (await self._list()).items():
            if backup.backup_id == backup_id:
                return filename, backup
        raise BackupNotFound(f"backup {backup_id} not found in Proton Drive")

    # ---- BackupAgent interface -------------------------------------------------------------
    async def async_upload_backup(
        self,
        *,
        open_stream: Callable[[], Coroutine[Any, Any, AsyncIterator[bytes]]],
        backup: AgentBackup,
        on_progress: Callable[..., None],
        **kwargs: Any,
    ) -> None:
        """Stream one archive to Proton, then write its metadata sidecar.

        Order matters: the sidecar is written *after* the bytes, so a listing can never advertise a
        backup whose archive is incomplete or missing. The name is Home Assistant's own, so a
        restore is recognisable in both places.
        """
        filename = suggested_filename(backup)
        try:
            await self._sidecar.upload(
                filename,
                await open_stream(),
                on_bytes=lambda n: on_progress(bytes_uploaded=n),
            )
            await self._write_metadata(filename, backup)
        except SidecarError as ex:
            raise BackupAgentError(f"upload to Proton Drive failed: {ex}") from ex

    async def async_download_backup(
        self, backup_id: str, **kwargs: Any
    ) -> AsyncIterator[bytes]:
        filename, _ = await self._lookup(backup_id)
        try:
            async for chunk in self._sidecar.download(filename):
                yield chunk
        except SidecarError as ex:
            raise BackupAgentError(f"download from Proton Drive failed: {ex}") from ex

    async def async_delete_backup(self, backup_id: str, **kwargs: Any) -> None:
        filename, _ = await self._lookup(backup_id)
        try:
            await self._sidecar.delete(filename)
            await self._sidecar.delete(filename + METADATA_SUFFIX)
        except SidecarError as ex:
            raise BackupAgentError(f"delete from Proton Drive failed: {ex}") from ex

    async def async_list_backups(self, **kwargs: Any) -> list[AgentBackup]:
        return list((await self._list()).values())

    async def async_get_backup(self, backup_id: str, **kwargs: Any) -> AgentBackup:
        return (await self._lookup(backup_id))[1]


# ---- platform entry points (discovered by the backup integration) --------------------------


async def async_get_backup_agents(
    hass: HomeAssistant, **kwargs: Any
) -> list[BackupAgent]:
    """Return one agent per paired app."""
    entries: list[ConfigEntry] = hass.config_entries.async_loaded_entries(DOMAIN)
    return [ProtonBackupAgent(hass, entry) for entry in entries]


@callback
def async_register_backup_agents_listener(
    hass: HomeAssistant,
    *,
    listener: Callable[[], None],
    **kwargs: Any,
) -> Callable[[], None]:
    """Be told when agents are added or removed, so the picker stays current."""
    hass.data.setdefault(DATA_BACKUP_AGENT_LISTENERS, []).append(listener)

    @callback
    def remove_listener() -> None:
        hass.data[DATA_BACKUP_AGENT_LISTENERS].remove(listener)
        if not hass.data[DATA_BACKUP_AGENT_LISTENERS]:
            del hass.data[DATA_BACKUP_AGENT_LISTENERS]

    return remove_listener


@callback
def async_notify_agents_changed(hass: HomeAssistant) -> None:
    """Call the listeners after an entry is set up or removed."""
    for listener in hass.data.get(DATA_BACKUP_AGENT_LISTENERS, []):
        listener()
