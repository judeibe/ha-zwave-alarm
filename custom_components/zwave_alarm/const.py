"""Shared constants for the Z-Wave Alarm custom component (T035)."""

from __future__ import annotations

from typing import Any

DOMAIN = "zwave_alarm"

# Config-entry key for "use https/wss" (contracts/websocket-events.md serves the stream over wss).
CONF_SSL = "ssl"

# Config-entry key for the service's bearer token (a "Home Assistant link" token). Optional: absent means the
# service runs without authentication. The same key held the token in v1 entries.
CONF_ACCESS_TOKEN = "access_token"

# The service's default HTTP port (src/config/index.ts's HTTP_PORT); used only
# to pre-fill the config flow form, not enforced.
DEFAULT_PORT = 3000

# Keypad contract v1.1 capability that gates the chime service.
CAPABILITY_CHIME = "chime"

# Options-flow key: show the configuration panel in the sidebar (it stays reachable by URL either way).
CONF_SHOW_IN_SIDEBAR = "show_in_sidebar"


def entry_token(entry: Any) -> str | None:
    """The bearer token stored on a config entry, or `None` when the service needs none (empty counts as none)."""
    return entry.data.get(CONF_ACCESS_TOKEN) or None
