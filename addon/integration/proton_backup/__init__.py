"""Load and unload one paired app, and keep the backup manager's agent list current.

Nothing Proton-related happens here: the app owns the session, and the backup platform owns the
work. This module only exists so that starting or removing an entry changes which locations Home
Assistant offers, immediately, instead of after a restart.
"""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .backup import async_notify_agents_changed
from .const import CONF_SIDECAR_TOKEN, CONF_SIDECAR_URL, DOMAIN

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Accept an entry the config flow paired, then let the backup agent take over."""
    missing = [key for key in (CONF_SIDECAR_URL, CONF_SIDECAR_TOKEN) if not entry.data.get(key)]
    if missing:
        # Loud, because a silent start here is a location that looks present and fails at 03:00.
        _LOGGER.error(
            "%s entry %s is missing %s; pair the app again from its panel",
            DOMAIN,
            entry.entry_id,
            ", ".join(missing),
        )
        return False

    _LOGGER.debug("%s paired with %s", DOMAIN, entry.data[CONF_SIDECAR_URL])
    async_notify_agents_changed(hass)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Forget the agent; nothing remote is touched, no backup is ever deleted on unload."""
    async_notify_agents_changed(hass)
    return True
