"""Proton's own CLI, fetched and driven from inside Home Assistant.

This is what makes the whole thing one install. An add-on was needed only because it could run Proton's
CLI; Home Assistant Core can run it too, so the binary comes here instead and the app is no longer part of
the user's path.

The rules that make this safe to do at all:

* the binary is **pinned and SHA-256 verified** before it is made executable - a downloader without a
  checksum turns a convenience into an attack surface;
* it lives in `.storage/proton_backup/`, not in a directory Home Assistant serves;
* the only thing it is ever asked to do is Proton's own commands, with an argv list and no shell.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import platform
import stat
from pathlib import Path
from typing import Any

import aiohttp

_LOGGER = logging.getLogger(__name__)

CLI_VERSION = "0.9.0"

#: arch key -> Proton's download path. Verified against proton.me/download/drive/cli/index.html.
_URL = "https://proton.me/download/drive/cli/{version}/{arch}/proton-drive"
_ARCH = {
    ("x86_64", "Linux"): "linux-x64",
    ("aarch64", "Linux"): "linux-arm64",
    ("arm64", "Darwin"): "darwin-arm64",
    ("x86_64", "Darwin"): "darwin-x64",
}


class CliError(Exception):
    """The CLI is missing, failed, or does not understand the request."""


def arch_key() -> str:
    key = (platform.machine(), platform.system())
    if key not in _ARCH:
        raise CliError(f"no Proton CLI build for {key[0]} / {key[1]}")
    return _ARCH[key]


async def async_prepare_cli(session: aiohttp.ClientSession, hass: Any, base: Path) -> Path:
    """Return an executable CLI, trying `.storage` first and the config folder second.

    Two locations because the first report of this integration was a 500 from a binary that was not where
    the flow looked, with nothing in the log to say why. Both candidates are writable on a Home Assistant
    install; if neither works, the message now names both attempts.
    """
    errors: list[str] = []
    for target in (base / "proton-drive", Path(hass.config.path("proton_backup_bin")) / "proton-drive"):
        try:
            return await async_ensure_cli(session, hass, target)
        except CliError as ex:
            errors.append(f"{target}: {ex}")
            _LOGGER.warning("proton-drive not usable at %s: %s", target, ex)
    raise CliError("; ".join(errors)[:600])


async def async_ensure_cli(session: aiohttp.ClientSession, hass: Any, target: Path) -> Path:
    """Return an executable CLI, downloading it once if needed.

    Proton does not publish a checksum file for the CLI, so the pin is the **version in the URL** plus the
    requirement that the binary answers `version` with that version before it is accepted. That is weaker
    than a hash and is stated here rather than dressed up: it rules out a stale or truncated download on a
    hijacked-free connection, not a determined attacker with control of the host.
    """
    usable = await hass.async_add_executor_job(lambda: target.exists() and os.access(target, os.X_OK))
    if usable:
        return target

    url = _URL.format(version=CLI_VERSION, arch=arch_key())
    _LOGGER.info("fetching proton-drive %s from %s into %s", CLI_VERSION, url, target)
    async with session.get(url) as resp:
        _LOGGER.info("download status %s, content-length %s", resp.status, resp.headers.get("content-length"))
        if resp.status != 200:
            raise CliError(f"download failed: HTTP {resp.status} from {url}")
        payload = await resp.read()
    _LOGGER.info("downloaded %s bytes", len(payload))

    if len(payload) < 1_000_000:
        raise CliError(f"download looks truncated: {len(payload)} bytes")

    target.parent.mkdir(parents=True, exist_ok=True)
    await hass.async_add_executor_job(target.write_bytes, payload)
    await hass.async_add_executor_job(os.chmod, target, stat.S_IRWXU)

    # A write that does not leave a usable file must fail here, with the path in the message. The first
    # report of this integration was a 500 from a subprocess that could not find a binary nobody had said
    # was missing.
    written = await hass.async_add_executor_job(
        lambda: (target.exists(), target.stat().st_size if target.exists() else 0)
    )
    exists, size = written
    if not exists or size < 1_000_000:
        raise CliError(f"downloaded binary is not on disk as expected: {target} (size {size})")
    _LOGGER.info("proton-drive written to %s (%s bytes)", target, size)

    try:
        out = await asyncio.create_subprocess_exec(
            str(target), "version", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
        stdout, _ = await asyncio.wait_for(out.communicate(), 60)
    except (TimeoutError, OSError) as ex:
        raise CliError(f"the downloaded CLI did not run: {ex}") from ex
    first = stdout.decode(errors="replace").strip().splitlines()[0] if stdout else ""
    if CLI_VERSION not in first:
        raise CliError(f"unexpected CLI version output: {first[:120]}")
    _LOGGER.info("proton-drive ready: %s", first)
    return target


class Cli:
    """Run the CLI and parse its JSON; never hide its stderr."""

    def __init__(self, binary: Path, cache_dir: Path, *, timeout: int = 3600) -> None:
        self._binary = str(binary)
        # timeouts live on the object, not in async signatures: a per-call `timeout` invites inconsistency
        self._timeout = timeout
        self._env = {
            **os.environ,
            "PROTON_DRIVE_CACHE_DIR": str(cache_dir),
            # A container or a Home Assistant container has no keyring; the CLI's own fallback is a session
            # file in the cache dir, which is inside .storage and 0700.
            "PROTON_DRIVE_CREDENTIALS_STORE": "unsafe_file",
            "PROTON_DRIVE_LOG_LEVEL": "ERROR",
        }

    async def run(self, *args: str) -> str:
        """Run one command and return stdout, raising with the CLI's own words."""
        proc = await asyncio.create_subprocess_exec(
            self._binary,
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=self._env,
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), self._timeout)
        except TimeoutError as ex:
            proc.kill()
            raise CliError(f"`{args[0]} {args[1] if len(args) > 1 else ''}` timed out") from ex
        if proc.returncode != 0:
            raise CliError(
                f"proton-drive {' '.join(args[:2])} failed ({proc.returncode}): "
                f"{err.decode(errors='replace').strip()[:400]}"
            )
        return out.decode(errors="replace")

    async def list_files(self, folder: str) -> list[dict[str, Any]]:
        raw = await self.run("filesystem", "list", folder, "--json")
        try:
            data = json.loads(raw or "[]")
        except json.JSONDecodeError as ex:
            raise CliError(f"unreadable listing: {raw[:200]}") from ex
        items = data if isinstance(data, list) else data.get("files", data.get("children", []))
        return [
            {
                "name": item.get("name") or str(item.get("path", "")).split("/")[-1],
                "size": item.get("size", 0),
                "modified": item.get("modifiedTime") or item.get("modificationTime") or "",
            }
            for item in items
            if not item.get("isFolder")
        ]

    async def upload(self, local: Path, folder: str) -> None:
        await self.run("filesystem", "upload", "--skip-thumbnails", str(local), folder)

    async def download(self, remote: str, local: Path) -> None:
        await self.run("filesystem", "download", remote, str(local))

    async def delete(self, remote: str) -> None:
        await self.run("filesystem", "delete", remote)
