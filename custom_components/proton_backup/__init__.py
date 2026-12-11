"""Proton Drive as a direct Home Assistant backup destination.

Setup is deliberately trivial: the backup platform does the work, and this module only makes sure
the token file and binary are usable and then tells Home Assistant's backup manager that the set of
agents changed.
"""

from __future__ import annotations

import logging
from pathlib import Path

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .backup import async_notify_agents_changed
from .const import (
    CONF_RCLONE_BIN,
    CONF_RCLONE_CONF,
    CONF_TRANSPORT,
    DEFAULT_TRANSPORT,
    DOMAIN,
    RCLONE_BIN_NAME,
    RCLONE_CONF_NAME,
    STORAGE_SUBDIR,
    TRANSPORT_SIDECAR,
)
from .rclone import ensure_private_dir

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Validate the token file and binary once, then let the backup agent take over."""
    # The paired-app transport keeps nothing on disk here: the session lives in the app. Validating rclone
    # files for it was why a freshly paired entry came up as setup_error.
    if entry.data.get(CONF_TRANSPORT, DEFAULT_TRANSPORT) == TRANSPORT_SIDECAR:
        _LOGGER.debug("%s paired with %s", DOMAIN, entry.data.get("sidecar_url"))
        async_notify_agents_changed(hass)
        return True

    base = Path(hass.config.path(STORAGE_SUBDIR))
    ensure_private_dir(base)

    conf = entry.data.get(CONF_RCLONE_CONF) or str(base / RCLONE_CONF_NAME)
    binary = entry.data.get(CONF_RCLONE_BIN) or str(base / RCLONE_BIN_NAME)

    for path, what in ((conf, "rclone token file"), (binary, "rclone binary")):
        exists = await hass.async_add_executor_job(Path(path).exists)
        if not exists:
            _LOGGER.error("%s missing at %s", what, path)
            return False

    _LOGGER.debug("%s ready (conf=%s bin=%s)", DOMAIN, conf, binary)
    async_notify_agents_changed(hass)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Forget the agent; nothing remote is touched, no backup is ever deleted on unload."""
    async_notify_agents_changed(hass)
    return True
