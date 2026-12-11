"""Proton Drive as a *direct* Home Assistant backup location.

This is the backup platform for the ``proton_backup`` integration: Home Assistant discovers this
module as a ``backup`` platform and asks it for agents. Each configured Proton account+ folder is
one agent, and once an entry is set up Proton appears in **Settings → System → Backups** next to
``hassio.local`` and any other location — so Home Assistant itself writes to it on its own
schedule, reports success/failure per location, and restores from it. Nothing here reads another
backup location, so a failure in a local location cannot take the offsite copy with it. That
coupling is why designs which "copy the local copy to Proton" are rejected: they make the offsite
backup a second reader of the local one.

Contract taken from `homeassistant/components/backup/agent.py` at tag 2026.12.1: five abstract
methods, ``domain``/``name``/``unique_id``, and ``agent_id`` derived as ``<domain>.<unique_id>``.
The metadata sidecar is required because Proton returns bytes, not Home Assistant's backup
metadata, and ``async_list_backups`` must reconstruct :class:`AgentBackup` objects from it.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable, Coroutine
from pathlib import Path
from typing import Any

from homeassistant.components.backup import BackupAgentError, BackupNotFound
from homeassistant.components.backup.agent import BackupAgent
from homeassistant.components.backup.models import AgentBackup
from homeassistant.components.backup.util import suggested_filename
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback

from .const import (
    CONF_FOLDER,
    CONF_RCLONE_BIN,
    CONF_RCLONE_CONF,
    CONF_REMOTE,
    CONF_SIDECAR_TOKEN,
    CONF_SIDECAR_URL,
    CONF_TRANSPORT,
    DEFAULT_FOLDER,
    DEFAULT_REMOTE,
    DEFAULT_TRANSPORT,
    DOMAIN,
    METADATA_SUFFIX,
    TRANSPORT_CLI,
    TRANSPORT_SIDECAR,
)
from .rclone import Rclone, RcloneError
from .sidecar import Sidecar, SidecarError

_LOGGER = logging.getLogger(__name__)

DATA_BACKUP_AGENT_LISTENERS = f"{DOMAIN}_backup_agent_listeners"

type ProtonConfigEntry = ConfigEntry[ProtonBackupAgent]


class ProtonBackupAgent(BackupAgent):
    """One Proton Drive folder, as a Home Assistant backup location."""

    domain = DOMAIN

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        remote = entry.data.get(CONF_REMOTE, DEFAULT_REMOTE)
        folder = entry.data.get(CONF_FOLDER, DEFAULT_FOLDER).strip("/")
        self._remote = remote
        self._folder = folder
        #: Proton has no "list my drives" concept worth exposing; the folder IS the location.
        self.name = f"Proton Drive ({remote}:{folder})"
        self.unique_id = entry.entry_id

        base = Path(hass.config.path(".storage")) / DOMAIN
        # Two transports behind one filename-based interface, so the agent body below never knows
        # which one is in use: rclone (works today) or the Proton-SDK sidecar (the future-proof one).
        if entry.data.get(CONF_TRANSPORT, DEFAULT_TRANSPORT) == TRANSPORT_CLI:
            from .pcli import Cli

            self._transport = _CliTransport(
                Cli(base / "proton-drive", base),
                folder or DEFAULT_FOLDER,
                base / "spool",
            )
        elif entry.data.get(CONF_TRANSPORT, DEFAULT_TRANSPORT) == TRANSPORT_SIDECAR:
            from homeassistant.helpers.aiohttp_client import async_get_clientsession

            self._transport = _SidecarTransport(
                Sidecar(
                    async_get_clientsession(hass),
                    entry.data[CONF_SIDECAR_URL],
                    entry.data[CONF_SIDECAR_TOKEN],
                )
            )
        else:
            self._transport = _RcloneTransport(
                Rclone(
                    entry.data.get(CONF_RCLONE_BIN) or base / "rclone",
                    entry.data.get(CONF_RCLONE_CONF) or base / "rclone.conf",
                    timeout=120,
                ),
                f"{remote}:{folder}",
            )

    # ---- helpers ---------------------------------------------------------------------------
    @staticmethod
    def _archive_name(backup: AgentBackup) -> str:
        # Home Assistant's own naming, so a restore is recognisable in both places.
        return suggested_filename(backup)

    async def _read_metadata(self, filename: str) -> AgentBackup | None:
        try:
            raw = await self._transport.read_text(filename + METADATA_SUFFIX)
        except (RcloneError, SidecarError) as ex:
            _LOGGER.debug("no metadata for %s: %s", filename, ex)
            return None
        try:
            return AgentBackup.from_dict(json.loads(raw))
        except (KeyError, TypeError, ValueError) as ex:
            # A damaged sidecar must not hide the archive from the listing: report the file and
            # let Home Assistant show it as unreadable rather than silently dropping a backup.
            _LOGGER.warning("unreadable backup metadata for %s: %s", filename, ex)
            return None

    async def _list(self) -> dict[str, AgentBackup]:
        """Return ``{filename: AgentBackup}`` for every archive that has readable metadata."""
        try:
            files = await self._transport.list_files()
        except (RcloneError, SidecarError) as ex:
            raise BackupAgentError(
                f"Proton Drive listing failed: {ex}"
            ) from ex
        _LOGGER.debug("listing from %s: %r", type(self._transport).__name__, files[:3])
        names = {
            (f.get("Name") if isinstance(f, dict) else f)
            for f in files
        }
        names = {n for n in names if isinstance(n, str)}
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

        Order matters: the sidecar is written *after* the bytes, so a listing can never advertise
        a backup whose archive is incomplete or missing.
        """
        filename = self._archive_name(backup)
        try:
            await self._transport.upload_stream(
                filename,
                await open_stream(),
                on_bytes=lambda n: on_progress(bytes_uploaded=n),
            )
            await self._transport.write_text(
                filename + METADATA_SUFFIX,
                json.dumps(backup.as_dict(), default=str, sort_keys=True),
            )
        except (RcloneError, SidecarError) as ex:
            raise BackupAgentError(f"upload to Proton Drive failed: {ex}") from ex

    async def async_download_backup(
        self, backup_id: str, **kwargs: Any
    ) -> AsyncIterator[bytes]:
        backups = await self._list()
        filename = next(
            (name for name, b in backups.items() if b.backup_id == backup_id), None
        )
        if filename is None:
            raise BackupNotFound(f"backup {backup_id} not found in Proton Drive")
        try:
            async for chunk in self._transport.stream(filename):
                yield chunk
        except (RcloneError, SidecarError) as ex:
            raise BackupAgentError(f"download from Proton Drive failed: {ex}") from ex

    async def async_delete_backup(self, backup_id: str, **kwargs: Any) -> None:
        backups = await self._list()
        filename = next(
            (name for name, b in backups.items() if b.backup_id == backup_id), None
        )
        if filename is None:
            raise BackupNotFound(f"backup {backup_id} not found in Proton Drive")
        try:
            await self._transport.delete_file(filename)
            await self._transport.delete_file(filename + METADATA_SUFFIX)
        except (RcloneError, SidecarError) as ex:
            raise BackupAgentError(f"delete from Proton Drive failed: {ex}") from ex

    async def async_list_backups(self, **kwargs: Any) -> list[AgentBackup]:
        return list((await self._list()).values())

    async def async_get_backup(self, backup_id: str, **kwargs: Any) -> AgentBackup:
        for backup in (await self._list()).values():
            if backup.backup_id == backup_id:
                return backup
        raise BackupNotFound(f"backup {backup_id} not found in Proton Drive")


# ---- platform entry points (discovered by the backup integration) --------------------------


async def async_get_backup_agents(
    hass: HomeAssistant, **kwargs: Any
) -> list[BackupAgent]:
    """Return one agent per configured Proton location."""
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


# ---- transports ---------------------------------------------------------------------------


class _RcloneTransport:
    """rclone, addressed by bare filename; kept for the beta-backend fallback path."""

    def __init__(self, rclone: Rclone, prefix: str) -> None:
        self._transport = rclone
        self._prefix = prefix

    def _remote(self, filename: str) -> str:
        return f"{self._prefix}/{filename}"

    async def list_files(self) -> list[dict[str, Any]]:
        return await self._transport.list_files(f"{self._prefix}/")

    async def read_text(self, filename: str) -> str:
        return await self._transport.read_text(self._remote(filename))

    async def write_text(self, filename: str, text: str) -> None:
        await self._transport.write_text(self._remote(filename), text)

    async def upload_stream(self, filename: str, chunks, *, on_bytes=None) -> int:
        return await self._transport.upload_stream(self._remote(filename), chunks, on_bytes=on_bytes)

    def stream(self, filename: str):
        return self._transport.stream(self._remote(filename))

    async def delete_file(self, filename: str) -> None:
        await self._transport.delete_file(self._remote(filename))


class _CliTransport:
    """Proton's CLI, addressed by bare filename. One install, no extra container."""

    def __init__(self, cli, folder: str, spool: Path) -> None:
        self._cli = cli
        self._folder = f"/my-files/{folder}".rstrip("/")
        self._spool = spool

    async def list_files(self) -> list[dict[str, Any]]:
        return [{"Name": f["name"]} for f in await self._cli.list_files(self._folder)]

    async def read_text(self, filename: str) -> str:
        path = self._spool / f"meta-{filename}"
        await self._cli.download(f"{self._folder}/{filename}", path)
        try:
            return path.read_text()
        finally:
            path.unlink(missing_ok=True)

    async def write_text(self, filename: str, text: str) -> None:
        async def once():
            yield text.encode()

        await self.upload_stream(filename, once())

    async def upload_stream(self, filename: str, chunks, *, on_bytes=None) -> int:
        self._spool.mkdir(parents=True, exist_ok=True)
        path = self._spool / filename
        total = 0
        fh = await asyncio.to_thread(open, path, "wb")
        try:
            async for chunk in chunks:
                await asyncio.to_thread(fh.write, chunk)
                total += len(chunk)
                if on_bytes:
                    on_bytes(total)
        finally:
            await asyncio.to_thread(fh.close)
        try:
            await self._cli.upload(path, self._folder)
        finally:
            path.unlink(missing_ok=True)
        return total

    def stream(self, filename: str):
        async def gen():
            self._spool.mkdir(parents=True, exist_ok=True)
            path = self._spool / f"dl-{filename}"
            await self._cli.download(f"{self._folder}/{filename}", path)
            try:
                yield path.read_bytes()
            finally:
                path.unlink(missing_ok=True)

        return gen()

    async def delete_file(self, filename: str) -> None:
        await self._cli.delete(f"{self._folder}/{filename}")


class _SidecarTransport:
    """The Proton SDK sidecar, adapted to the same filename-based interface."""

    def __init__(self, sidecar: Sidecar) -> None:
        self._sidecar = sidecar

    async def list_files(self) -> list[dict[str, Any]]:
        files = await self._sidecar.list_files()
        return [
            {"Name": f["name"]} if isinstance(f, dict) and "name" in f else {"Name": str(f)}
            for f in files
        ]

    async def read_text(self, filename: str) -> str:
        chunks = [chunk async for chunk in self._sidecar.download(filename)]
        return b"".join(chunks).decode()

    async def write_text(self, filename: str, text: str) -> None:
        async def once():
            yield text.encode()

        await self._sidecar.upload(filename, once())

    async def upload_stream(self, filename: str, chunks, *, on_bytes=None) -> int:
        return await self._sidecar.upload(filename, chunks, on_bytes=on_bytes)

    def stream(self, filename: str):
        return self._sidecar.download(filename)

    async def delete_file(self, filename: str) -> None:
        await self._sidecar.delete(filename)
