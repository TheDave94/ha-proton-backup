"""Diagnostics for a Proton Drive backup location.

The rule for this file: a diagnostics dump is pasted into public issues, so it carries **no credential
and no address that identifies a home**. The sidecar token is removed outright, and any URL is reduced to
scheme+host so a LAN address or a port cannot leak through a support thread.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import CONF_SIDECAR_TOKEN, CONF_SIDECAR_URL


def _redact_url(value: str) -> str:
    """Keep the scheme, drop everything that could identify a network."""
    parts = urlsplit(value)
    if not parts.scheme:
        return "<not a url>"
    return f"{parts.scheme}://<redacted-host>"


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    data: dict[str, Any] = dict(entry.data)
    if CONF_SIDECAR_TOKEN in data:
        data[CONF_SIDECAR_TOKEN] = f"<redacted, {len(str(entry.data[CONF_SIDECAR_TOKEN]))} chars>"
    if CONF_SIDECAR_URL in data:
        data[CONF_SIDECAR_URL] = _redact_url(str(entry.data[CONF_SIDECAR_URL]))

    return {
        "entry": {
            "title": entry.title,
            "domain": entry.domain,
            "state": str(entry.state),
            "version": entry.version,
            "data": data,
        },
        "notes": [
            "The sidecar owns the Proton session; nothing Proton-related is held here.",
            "Backup archives are encrypted by Home Assistant before this integration sees them.",
        ],
    }
