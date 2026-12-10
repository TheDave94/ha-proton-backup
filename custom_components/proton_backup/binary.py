"""Fetch a pinned rclone binary, so the only thing a user supplies is their Proton login.

Home Assistant runs in a container with no rclone, and asking a user to copy a static binary into
.config is the sort of step that makes an integration feel unfinished. So the binary is fetched once at
setup from rclone's own release, and **verified against a pinned SHA-256** before it is made executable: a
downloader without a checksum is worse than no downloader, because it turns a convenience into an attack
surface.

Pinned to one release on purpose. rclone's Proton backend is a beta implementation of a closed protocol;
moving it silently on every setup is the last thing a backup tool should do.
"""

from __future__ import annotations

import hashlib
import logging
import os
import platform
import stat
import zipfile
from pathlib import Path

import aiohttp

_LOGGER = logging.getLogger(__name__)

#: rclone release this integration is tested against (MEASURED from the project's SHA256SUMS asset).
RCLONE_VERSION = "v1.76.1"

_BASE = f"https://github.com/rclone/rclone/releases/download/{RCLONE_VERSION}"

#: (machine, system) -> (asset name, sha256). Every entry verified against rclone's SHA256SUMS.
ASSETS: dict[tuple[str, str], tuple[str, str]] = {
    ("x86_64", "Linux"): (
        f"rclone-{RCLONE_VERSION}-linux-amd64.zip",
        "76e009a1d5d9325eeec3f9e0f6140c48f7b06a8cc66cec4d8ce8f1024ffa6c31",
    ),
    ("aarch64", "Linux"): (
        f"rclone-{RCLONE_VERSION}-linux-arm64.zip",
        "3eef4b7ed3f71f9d8c37ab63939caafb35f61441819bb91c53b4ce5c1181c698",
    ),
    ("x86_64", "Darwin"): (
        f"rclone-{RCLONE_VERSION}-osx-amd64.zip",
        "e87e6578a46f1f4fc6c47f06cc998b738c6ef4499ead8409f1a85fef63386213",
    ),
    ("arm64", "Darwin"): (
        f"rclone-{RCLONE_VERSION}-osx-arm64.zip",
        "f8a11796fca19cf93e8f2ea9975c63ce976b48975af3f3ccf734441479eac292",
    ),
}


class BinaryError(Exception):
    """The rclone binary is missing and cannot be fetched."""


def _platform_key() -> tuple[str, str]:
    return platform.machine(), platform.system()


def asset_for_platform() -> tuple[str, str]:
    """Return (download URL, expected sha256) for this host."""
    key = _platform_key()
    if key not in ASSETS:
        raise BinaryError(
            f"no pinned rclone build for this platform ({key[0]} / {key[1]}); "
            "place an rclone binary at .storage/proton_backup/rclone and restart"
        )
    name, digest = ASSETS[key]
    return f"{_BASE}/{name}", digest


def _extract(archive: Path, target: Path) -> None:
    """Extract the rclone executable from rclone's zip and make it executable."""
    with zipfile.ZipFile(archive) as zf:
        member = next((n for n in zf.namelist() if n.endswith("/rclone") or n == "rclone"), None)
        if member is None:
            raise BinaryError("the downloaded archive does not contain an rclone executable")
        with zf.open(member) as src, open(target, "wb") as dst:
            dst.write(src.read())
    os.chmod(target, stat.S_IRWXU)


async def async_ensure_binary(session: aiohttp.ClientSession, hass, target: Path) -> Path:
    """Return a usable rclone path, downloading and verifying it once if needed."""
    usable = await hass.async_add_executor_job(
        lambda: target.exists() and os.access(target, os.X_OK)
    )
    if usable:
        return target

    url, expected = asset_for_platform()
    _LOGGER.info("fetching rclone %s from %s", RCLONE_VERSION, url)

    archive = os.fspath(target) + ".zip"   # plain string: no filesystem work in the loop
    async with session.get(url) as resp:
        if resp.status != 200:
            raise BinaryError(f"download failed: HTTP {resp.status}")
        payload = await resp.read()

    digest = hashlib.sha256(payload).hexdigest()
    if digest != expected:
        raise BinaryError(
            f"checksum mismatch for {url}: got {digest[:16]}... expected {expected[:16]}..."
        )

    target.parent.mkdir(parents=True, exist_ok=True)
    await hass.async_add_executor_job(Path(archive).write_bytes, payload)
    try:
        await hass.async_add_executor_job(_extract, Path(archive), target)
    finally:
        await hass.async_add_executor_job(lambda: archive.unlink(missing_ok=True))

    if not os.access(target, os.X_OK):
        raise BinaryError("the fetched rclone binary is not executable")
    return target
